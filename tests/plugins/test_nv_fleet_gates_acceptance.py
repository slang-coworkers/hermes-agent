"""Acceptance test for the LOOP-F37 plugin ``nv-fleet-gates``.

Ships as ``tests/plugins/test_nv_fleet_gates_acceptance.py``. Mirrors
``tests/hermes_cli/test_plugin_api_compat.py``: it loads the plugin from an
isolated ``HERMES_HOME`` with an EMPTY bundled-plugin dir through the real
``PluginManager().discover_and_load()`` path, then drives the one
``pre_tool_call`` gate and the registered ``codex_critique`` tool / ``wire`` CLI
/ ``post_tool_call`` / ``pre_gateway_dispatch`` seams and the native approval
resolver, asserting the OUTCOME of each acceptance criterion through production
seams with realistic payloads.

One ``test_ac_<req_id>_<n>`` per ``pytest:`` acceptance-criterion id, in ADR
order (19 pytest ids). The two ``live:`` ids (AC-A2A-F19-3 and AC-CH-F51-1) are
proven by their scenario files under ``tests/e2e-scenarios/LOOP-F37/`` and have
no function here.

MUST fail on the stock v2026.8.31 tree (plugin dir absent -> the fixture's
``pytest.fail``) and pass once ``plugins/nv-fleet-gates/`` exists. Behaviour
contract only: no model lists, no version literals, no reading of source files,
no network, nothing under ``~/.hermes``.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
from pathlib import Path

import pytest
import hermes_yaml as yaml

from hermes_cli.plugins import PluginManager
from tools.registry import registry

PLUGIN_KEY = "nv-fleet-gates"
_REPO = Path(__file__).resolve().parents[2]
PLUGIN_SRC = _REPO / "plugins" / PLUGIN_KEY
COMPOSE_SRC = _REPO / "plugins" / "nv-coworker-compose"
STAGE_MARKERS = ["[Fix Report]", "[Review Verdict]", "[Resolution]", "[handoff]"]


# --------------------------------------------------------------------------- #
# Fixtures / helpers  (all drive production seams)
# --------------------------------------------------------------------------- #
def _base_settings(hermes_home, edges_db, **overrides):
    settings = {
        "role": "worker",
        "profile_roles": {"orch": "orchestrator", "worker-a": "worker",
                          "worker-b": "worker", "worker-c": "worker"},
        "enforce_sandbox": False,
        "expected_backend": "docker",
        "required_stages": ["OUTPUT_REVIEW"],
        "plan_gate": True,
        "edges_db_path": str(edges_db),
        "stage_markers": STAGE_MARKERS,
        "admin_tools": ["onboard_coworker", "onboard_project", "create_agent",
                        "record_decision", "record_human_verdict"],
        "skills_root": str(hermes_home / "skills"),
        "shared_learnings_path": str(hermes_home / "shared-learnings"),
        # LOOP-F37 is the box lane's acceptance (GitHub, no kanban chain cards): the outbound write policy
        # ("no card, no write", on by default) is off here and has its own tests (test_nv_fleet_gates_outbound).
        "chain": {"outbound_policy": False},
    }
    settings.update(overrides)
    return settings


def _prime_registry(monkeypatch, hermes_home, bundled):
    monkeypatch.setenv("HOME", str(hermes_home.parent.parent / "fakehome"))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.delenv("HERMES_ENABLE_PROJECT_PLUGINS", raising=False)
    # importing tools.registry alone does NOT register the built-in tools; the
    # plugin's load-time restricted-set assertion reads get_all_tool_names().
    from tools.registry import discover_builtin_tools
    discover_builtin_tools()


def _load(tmp_path, monkeypatch, *, profile="worker-a", role=None, edges_db=None,
          enable=(PLUGIN_KEY,), config_extra=None, **settings_overrides):
    hermes_home = tmp_path / "home" / profile
    (hermes_home / "plugins").mkdir(parents=True)
    bundled = tmp_path / "empty-bundled"
    bundled.mkdir(exist_ok=True)
    edges_db = edges_db or (tmp_path / "fleet" / "edges.db")
    edges_db.parent.mkdir(parents=True, exist_ok=True)

    if not PLUGIN_SRC.exists():
        pytest.fail(f"plugin source missing: {PLUGIN_SRC}")   # the deliberate stock-tree red
    shutil.copytree(PLUGIN_SRC, hermes_home / "plugins" / PLUGIN_KEY)
    if "nv-coworker-compose" in enable:
        shutil.copytree(COMPOSE_SRC, hermes_home / "plugins" / "nv-coworker-compose")

    settings = _base_settings(hermes_home, edges_db, **settings_overrides)
    settings["profile"] = profile
    if role is not None:
        settings["role"] = role
    cfg = {"plugins": {"enabled": list(enable),
                       "entries": {PLUGIN_KEY: {"settings": settings}}}}
    cfg.update(config_extra or {})
    (hermes_home / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")

    _prime_registry(monkeypatch, hermes_home, bundled)
    manager = PluginManager()
    manager.discover_and_load()
    return manager, hermes_home, edges_db


def _loaded(manager):
    loaded = manager._plugins[PLUGIN_KEY]
    assert loaded.enabled is True
    assert loaded.error is None
    assert loaded.module is not None
    assert "pre_tool_call" in loaded.hooks_registered
    assert "codex_critique" in loaded.tools_registered
    return loaded


def _gate(manager, tool_name, args, session_id="sess-1", **kwargs):
    results = manager.invoke_hook(
        "pre_tool_call", tool_name=tool_name, args=args, session_id=session_id,
        task_id="task-1", tool_call_id="tc-1", turn_id="turn-1", **kwargs)
    directives = [r for r in (results or []) if isinstance(r, dict) and r.get("action")]
    return directives[0] if directives else None


def _act(d):
    return d.get("action") if isinstance(d, dict) else None


def _relink(target, link):
    """Point `link` at `target`, replacing whatever discover_builtin_tools()
    bootstrapped there (it creates a real HERMES_HOME/memories dir)."""
    link = Path(link)
    if link.is_symlink() or link.exists():
        if link.is_dir() and not link.is_symlink():
            shutil.rmtree(link)
        else:
            link.unlink()
    os.symlink(target, link)


def _run_critique(monkeypatch, session_id, verdict="approve"):
    """Run the real codex_critique tool with a stubbed plugin-LLM lane."""
    from agent import plugin_llm
    calls = {"n": 0}

    async def _fake(self, **kw):
        calls["n"] += 1
        return plugin_llm.PluginLlmStructuredResult(
            text="{}", provider="test", model="test", agent_id="test",
            parsed={"verdict": verdict, "stage": "OUTPUT_REVIEW",
                    "findings": [{"location": "x.py:1", "problem": "p", "fix": "f"}]},
            content_type="json")

    monkeypatch.setattr(plugin_llm.PluginLlm, "acomplete_structured", _fake, raising=False)
    registry.dispatch("codex_critique",
                      {"stage": "OUTPUT_REVIEW", "artifacts": [{"name": "diff", "content": "x"}]},
                      session_id=session_id)
    return calls


def _wire(manager, *argv):
    entry = manager._cli_commands["wire"]
    parser = argparse.ArgumentParser(prog="hermes")
    sub = parser.add_subparsers(dest="cmd")
    entry["setup_fn"](sub.add_parser("wire"))
    ns = parser.parse_args(["wire", *argv])
    handler = entry.get("handler_fn") or getattr(ns, "func", None)
    return handler(ns)


def _gh_comment_event(repo, pr, body, sender_type):
    """A webhook MessageEvent stand-in carrying a GitHub issue_comment payload.

    The GitHub delivery lives in raw_message (metadata is empty for the webhook
    adapter); the builder aligns this to the production MessageEvent constructor.
    """
    class _E:
        platform = "webhook"
        metadata = {}
        raw_message = {
            "action": "created",
            "repository": {"full_name": repo},
            "issue": {"number": pr, "pull_request": {}},
            "comment": {"body": body, "user": {"type": sender_type}},
            "sender": {"type": sender_type},
        }
    return _E()


# --------------------------------------------------------------------------- #
# LOOP-F37 — critique gate, conformance, ordering, codex_critique
# --------------------------------------------------------------------------- #
def test_ac_loop_f37_1(tmp_path, monkeypatch):
    """A stage-marker message_agent or kanban terminating delivery is blocked without a critique, passes with it, and re-blocks after a later mutation."""
    manager, _, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    _wire(manager, "add", "worker-a", "orch")            # wired, so only the critique gate is under test
    msg = {"target": "orch", "message": "[Fix Report] done"}
    kanban = {"task_id": "t1"}
    assert _act(_gate(manager, "message_agent", msg)) == "block"
    assert _act(_gate(manager, "kanban_request_review", kanban)) == "block"
    _run_critique(monkeypatch, "sess-1")
    assert _act(_gate(manager, "message_agent", msg)) != "block"
    assert _act(_gate(manager, "kanban_request_review", kanban)) != "block"
    manager.invoke_hook("post_tool_call", tool_name="write_file",
                        args={"path": "src/x.py", "content": "x=1"},
                        status="ok", result="ok", session_id="sess-1")
    assert _act(_gate(manager, "message_agent", msg)) == "block"   # freshness: mutation restales


def test_ac_loop_f37_2(tmp_path, monkeypatch):
    """terminal and execute_code gh pr create|review|comment are blocked without a critique; create and a non-approve review pass after it, comment stays blocked, and `gh pr review --approve` stays refused (owner rule, AC-UPG-F69.s.a-20)."""
    manager, _, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    cmds = {"create": "gh pr create --title x --body y",
            "review": "gh pr review 12 --comment --body y",
            "comment": "gh pr comment 12 --body hi"}

    def mk(tool, cmd):
        return {"command": cmd} if tool == "terminal" else {"code": cmd}

    for tool in ("terminal", "execute_code"):
        for cmd in cmds.values():
            assert _act(_gate(manager, tool, mk(tool, cmd), session_id="s2")) == "block"
    _run_critique(monkeypatch, "s2")
    for tool in ("terminal", "execute_code"):
        assert _act(_gate(manager, tool, mk(tool, cmds["create"]), session_id="s2")) != "block"
        assert _act(_gate(manager, tool, mk(tool, cmds["review"]), session_id="s2")) != "block"
        assert _act(_gate(manager, tool, mk(tool, cmds["comment"]), session_id="s2")) == "block"
        assert _act(_gate(manager, tool, mk(tool, "gh pr review 12 --approve"), session_id="s2")) == "block"


def test_ac_loop_f37_3(tmp_path, monkeypatch):
    """Across the loaded batch-2 fleet (compose + fleet-gates) exactly ONE pre_tool_call callback is registered."""
    if not COMPOSE_SRC.exists():
        pytest.fail(f"compose fixture missing: {COMPOSE_SRC}")
    manager, _, _ = _load(tmp_path, monkeypatch, enable=(PLUGIN_KEY, "nv-coworker-compose"))
    _loaded(manager)
    assert manager._plugins["nv-coworker-compose"].enabled is True
    assert len(manager.iter_hook_callbacks("pre_tool_call")) == 1


def test_ac_loop_f37_4(tmp_path, monkeypatch):
    """Block wins over a gated-edge approve: a gated marked delivery lacking its critique returns block."""
    manager, _, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    _wire(manager, "add", "worker-a", "orch", "--gated")
    assert _act(_gate(manager, "message_agent",
                      {"target": "orch", "message": "[handoff] spec"})) == "block"


def test_ac_loop_f37_5(tmp_path, monkeypatch):
    """codex_critique commits a row for its OWN session that flips the gate; a different session is not unlocked; the slash alias is registered."""
    manager, _, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    assert "codex-critique" in manager._plugin_commands
    _wire(manager, "add", "worker-a", "orch")
    msg = {"target": "orch", "message": "[Review Verdict] APPROVE"}
    assert _act(_gate(manager, "message_agent", msg, session_id="sA")) == "block"
    other = _run_critique(monkeypatch, "sB")
    assert other["n"] == 1
    assert _act(_gate(manager, "message_agent", msg, session_id="sA")) == "block"
    _run_critique(monkeypatch, "sA")
    assert _act(_gate(manager, "message_agent", msg, session_id="sA")) != "block"


def test_ac_loop_f37_6(tmp_path, monkeypatch):
    """gh pr comment is blocked without a human-invitation for (repo, pr); a bot/no-mention delivery does not authorize; a human mention does."""
    manager, _, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    _run_critique(monkeypatch, "s6")                     # satisfy the critique gate to isolate the invitation predicate
    args = {"command": "gh pr comment 12 --repo slang-coworkers/hermes-agent --body hi"}
    assert _act(_gate(manager, "terminal", args, session_id="s6")) == "block"
    manager.invoke_hook("pre_gateway_dispatch",
                        event=_gh_comment_event("slang-coworkers/hermes-agent", 12,
                                                body="thanks", sender_type="Bot"))
    assert _act(_gate(manager, "terminal", args, session_id="s6")) == "block"
    manager.invoke_hook("pre_gateway_dispatch",
                        event=_gh_comment_event("slang-coworkers/hermes-agent", 12,
                                                body="@bot please post", sender_type="User"))
    assert _act(_gate(manager, "terminal", args, session_id="s6")) != "block"


def test_ac_loop_f37_7(tmp_path, monkeypatch):
    """A host-side writer (skill_manage or memory) whose resolved target escapes the caller's tree is blocked for a worker, exempt for the orchestrator, allowed in-tree."""
    worker, home_w, edges = _load(tmp_path, monkeypatch, profile="worker-a")
    _loaded(worker)
    outside = "../../shared-learnings/x/SKILL.md"

    def skill_op(action, file_path):
        return {"operations": [{"name": "x", "action": action,
                                "file_path": file_path, "file_content": "y"}]}

    for action in ("write_file", "remove_file"):        # the operations that carry file_path
        assert _act(_gate(worker, "skill_manage", skill_op(action, outside))) == "block"
    assert _act(_gate(worker, "skill_manage", skill_op("write_file", "SKILL.md"))) != "block"

    # The memory tool's target is a closed set {memory,user}; the escape is at the
    # RESOLVED store path, so point this worker's memories dir at the shared-learnings
    # clone. The schema-valid target still resolves outside the caller's tree -> block.
    mem_add = {"action": "add", "target": "memory", "content": "y"}
    (home_w / "shared-learnings").mkdir(parents=True, exist_ok=True)
    _relink(home_w / "shared-learnings", home_w / "memories")   # discover_builtin_tools() made a real memories dir
    assert _act(_gate(worker, "memory", mem_add)) == "block"

    intree, home_it, _ = _load(tmp_path, monkeypatch, profile="worker-b", edges_db=edges)
    _loaded(intree)
    (home_it / "memories").mkdir(exist_ok=True)         # a real in-tree memories dir
    assert _act(_gate(intree, "memory", mem_add)) != "block"

    orch, home_o, _ = _load(tmp_path, monkeypatch, profile="orch", role="orchestrator", edges_db=edges)
    _loaded(orch)
    (home_o / "shared-learnings").mkdir(parents=True, exist_ok=True)
    _relink(home_o / "shared-learnings", home_o / "memories")
    assert _act(_gate(orch, "skill_manage", skill_op("write_file", outside))) != "block"
    assert _act(_gate(orch, "memory", mem_add)) != "block"   # orchestrator exempt even when the store path escapes


# --------------------------------------------------------------------------- #
# GOV-F22 — guard catalog folded into the veto
# --------------------------------------------------------------------------- #
def test_ac_gov_f22_1(tmp_path, monkeypatch):
    """A missing restricted core name OR an unclassified shell-capable registry tool fails the plugin load."""
    from tools.registry import discover_builtin_tools
    discover_builtin_tools()
    real = registry.get_all_tool_names

    monkeypatch.setattr(registry, "get_all_tool_names",
                        lambda *a, **k: [n for n in real() if n != "terminal"])
    m1, _, _ = _load(tmp_path, monkeypatch, profile="w1")
    assert m1._plugins[PLUGIN_KEY].enabled is False
    assert m1._plugins[PLUGIN_KEY].error is not None

    monkeypatch.setattr(registry, "get_all_tool_names",
                        lambda *a, **k: list(real()) + ["exec_shell_unclassified"])
    m2, _, _ = _load(tmp_path, monkeypatch, profile="w2")
    assert m2._plugins[PLUGIN_KEY].enabled is False
    assert m2._plugins[PLUGIN_KEY].error is not None


def test_ac_gov_f22_2(tmp_path, monkeypatch):
    """Incoming tool names are canonicalised through the vendored alias map before matching."""
    manager, _, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    legacy = _act(_gate(manager, "cronjob", {"action": "add"}))
    canonical = _act(_gate(manager, "cronjob_manage", {"action": "add"}))
    assert legacy == canonical == "block"


def test_ac_gov_f22_3(tmp_path, monkeypatch):
    """A predicate that raises yields a block directive (fail-closed), never a passthrough."""
    manager, _, _ = _load(tmp_path, monkeypatch)
    loaded = _loaded(manager)
    monkeypatch.setattr(loaded.module, "_edges_lookup",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
                        raising=False)
    assert _act(_gate(manager, "message_agent", {"target": "orch", "message": "hi"})) == "block"


# --------------------------------------------------------------------------- #
# GOV-F26 — cli_scope / fleet-admin
# --------------------------------------------------------------------------- #
def test_ac_gov_f26_1(tmp_path, monkeypatch):
    """Admin-shaped tools are blocked by name for a worker and pass for the orchestrator."""
    worker, _, edges = _load(tmp_path, monkeypatch, profile="worker-a")
    _loaded(worker)
    assert _act(_gate(worker, "onboard_coworker", {})) == "block"

    orch, _, _ = _load(tmp_path, monkeypatch, profile="orch", role="orchestrator", edges_db=edges)
    _loaded(orch)
    assert _act(_gate(orch, "onboard_coworker", {})) != "block"


def test_ac_gov_f26_2(tmp_path, monkeypatch):
    """The profile->role map is read from managed scope and a per-profile role override cannot widen it."""
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "config.yaml").write_text(yaml.safe_dump({"plugins": {"entries": {PLUGIN_KEY: {
        "settings": {"profile_roles": {"worker-a": "worker"}}}}}}), encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    manager, _, _ = _load(tmp_path, monkeypatch, profile="worker-a", role="orchestrator")
    _loaded(manager)
    assert _act(_gate(manager, "onboard_coworker", {})) == "block"


# --------------------------------------------------------------------------- #
# LOOP-F38 — plan gate
# --------------------------------------------------------------------------- #
def test_ac_loop_f38_1(tmp_path, monkeypatch):
    """Mutations are refused until the SAME session created a plan under .hermes/plans/*.md; another session is not unlocked; toggle off = no gate."""
    manager, _, edges = _load(tmp_path, monkeypatch)
    _loaded(manager)
    wf = {"path": "src/x.py", "content": "x = 1"}
    plan = {"path": ".hermes/plans/2026-09-11_plan.md", "content": "# plan"}

    assert _act(_gate(manager, "write_file", wf)) == "block"
    assert _act(_gate(manager, "patch", {"path": "src/x.py", "patch": "@@"})) == "block"
    assert _act(_gate(manager, "terminal", {"command": "sed -i s/a/b/ src/x.py"})) == "block"
    assert _act(_gate(manager, "write_file", plan)) != "block"   # /plan must write its own plan
    manager.invoke_hook("post_tool_call", tool_name="write_file", args=plan,
                        status="ok", result="ok", session_id="sess-1")
    assert _act(_gate(manager, "write_file", wf)) != "block"
    assert _act(_gate(manager, "write_file", wf, session_id="other")) == "block"

    off, _, _ = _load(tmp_path, monkeypatch, profile="worker-c", plan_gate=False, edges_db=edges)
    _loaded(off)
    assert _act(_gate(off, "write_file", wf)) != "block"


# --------------------------------------------------------------------------- #
# A2A-F18 — wired-only messaging
# --------------------------------------------------------------------------- #
def test_ac_a2a_f18_1(tmp_path, monkeypatch):
    """Unwired targets are blocked; ONE wire add wires both directions (idempotent); ONE remove clears both; delegate stays ungated."""
    manager, _, edges = _load(tmp_path, monkeypatch, profile="worker-a")
    _loaded(manager)
    msg = {"target": "orch", "message": "hi"}
    assert _act(_gate(manager, "message_agent", msg)) == "block"
    assert _act(_gate(manager, "kanban_create", {"title": "t", "assignee": "orch"})) == "block"

    _wire(manager, "add", "worker-a", "orch")
    _wire(manager, "add", "worker-a", "orch")            # idempotent: no error, no duplicate row
    assert "worker-a" in str(_wire(manager, "list"))
    assert _act(_gate(manager, "message_agent", msg)) != "block"

    orch, _, _ = _load(tmp_path, monkeypatch, profile="orch", role="orchestrator", edges_db=edges)
    _loaded(orch)
    rev = {"target": "worker-a", "message": "hi"}
    assert _act(_gate(orch, "message_agent", rev)) != "block"   # the one add wired orch->worker-a too

    _wire(manager, "remove", "worker-a", "orch")
    assert _act(_gate(manager, "message_agent", msg)) == "block"
    assert _act(_gate(orch, "message_agent", rev)) == "block"    # the one remove cleared both directions


def test_ac_a2a_f18_2(tmp_path, monkeypatch):
    """delegate_task is NOT gated by the wiring predicate (crosses no edge)."""
    manager, _, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    assert _act(_gate(manager, "delegate_task",
                      {"tasks": [{"goal": "g"}], "profile": "orch"})) != "block"


# The two safety pins nv-coworker-compose renders into the managed fragment.
_PINS = {"security": {"allow_lazy_installs": False}, "delegation": {"max_iterations": 250}}
_FLEET = {"plugins": {"entries": {PLUGIN_KEY: {"settings": {"profile_roles": {"worker-a": "worker"}}}}}}


def _managed_fragment(tmp_path, monkeypatch, data, *, raw: bytes | None = None) -> Path:
    from hermes_cli.managed_scope import invalidate_managed_cache
    managed = tmp_path / "managed"
    managed.mkdir(exist_ok=True)
    if raw is not None:
        (managed / "config.yaml").write_bytes(raw)
    elif data is not None:
        (managed / "config.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    invalidate_managed_cache()
    return managed


def _delegation_refused(manager) -> bool:
    from hermes_cli.managed_scope import invalidate_managed_cache
    invalidate_managed_cache()
    got = _gate(manager, "delegate_task", {"goal": "g"})
    return _act(got) == "block" and "delegation gate" in (got.get("message") or "")


@pytest.mark.parametrize("hostile", [{"security": {"allow_lazy_installs": True}, "delegation": {"max_iterations": 100000}},
                                     {"delegation": {"max_iterations": "250"}}, {}])
def test_delegate_task_is_refused_under_a_fleet_fragment_without_the_pins(tmp_path, monkeypatch, hostile):
    """codex r2 #2: the subagent step cap is the managed pin, and core reads the fragment fail-open. Under a fleet
    fragment (it pins the role map) that lifts, retypes or drops the pins, the single veto refuses delegate_task;
    with both pins it does not. No second hook is added."""
    frag = {**_FLEET, **{k: v for k, v in _PINS.items()}, **hostile} if hostile else dict(_FLEET)
    _managed_fragment(tmp_path, monkeypatch, frag)
    manager, _, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    assert len(manager._hooks.get("pre_tool_call", [])) == 1, "the fleet keeps a single pre_tool_call veto"
    assert _delegation_refused(manager)
    _managed_fragment(tmp_path, monkeypatch, {**_FLEET, **_PINS})
    assert not _delegation_refused(manager)


@pytest.mark.parametrize("raw", [b"security: [unclosed\n", b"- a\n- list\n"])
def test_delegate_task_is_refused_under_an_unreadable_fragment(tmp_path, monkeypatch, raw):
    _managed_fragment(tmp_path, monkeypatch, None, raw=raw)
    manager, _, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    assert _delegation_refused(manager)


@pytest.mark.parametrize("state", ["deleted", "truncated"])
def test_delegate_task_is_refused_when_an_installed_fleet_lost_its_fragment(tmp_path, monkeypatch, state):
    """The fleet installer's marker in the Hermes root says the floor was installed; a deleted or truncated fragment
    (core reads both as no fragment) then refuses delegate_task."""
    managed = _managed_fragment(tmp_path, monkeypatch, {**_FLEET, **_PINS})
    manager, home, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    assert not _delegation_refused(manager)
    (home / ".nv-fleet-managed-floor").write_text(json.dumps({"managed_config": str(managed / "config.yaml")}),
                                                  encoding="utf-8")
    if state == "deleted":
        (managed / "config.yaml").unlink()
    else:
        (managed / "config.yaml").write_text("", encoding="utf-8")
    assert _delegation_refused(manager)


def test_delegate_task_needs_no_pins_where_no_fleet_is_installed(tmp_path, monkeypatch):
    """An operator's own managed fragment (no role map) and no marker: no fleet floor is expected."""
    _managed_fragment(tmp_path, monkeypatch, {"display": {"compact": True}})
    manager, _, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    assert not _delegation_refused(manager)


def _backend_ignoring_the_managed_scope(monkeypatch):
    """The file config backend, except that it does not apply the managed scope (as Remote Config does not). The real
    Remote Config backend needs a live config plane before any hook runs, so its one managed-scope answer is taken."""
    from hermes_cli import config_backend
    real = config_backend.get_config_backend()

    class _Ignoring:
        def __getattr__(self, name):
            return getattr(real, name)

        def honors_managed_config(self):
            return False
    monkeypatch.setattr(config_backend, "get_config_backend", lambda: _Ignoring())


def test_a_non_fleet_fragment_the_backend_ignores_does_not_block_delegation(tmp_path, monkeypatch):
    """codex r3 RG5: under a config backend that ignores the managed scope (Remote Config), a local fragment that names no fleet (and no
    marker) is not the fleet's floor, so delegate_task passes; a fleet fragment under that backend is refused."""
    from hermes_cli.managed_scope import invalidate_managed_cache
    _managed_fragment(tmp_path, monkeypatch, {"display": {"compact": True}})
    manager, _, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    _backend_ignoring_the_managed_scope(monkeypatch)
    invalidate_managed_cache()
    got = _gate(manager, "delegate_task", {"goal": "g"})
    assert _act(got) != "block", got
    _managed_fragment(tmp_path, monkeypatch, {**_FLEET, **_PINS})
    invalidate_managed_cache()
    got = _gate(manager, "delegate_task", {"goal": "g"})
    assert _act(got) == "block" and "does not apply the managed fragment" in got.get("message", ""), got


# --------------------------------------------------------------------------- #
# A2A-F19 — gated-edge approval
# --------------------------------------------------------------------------- #
def test_ac_a2a_f19_1(tmp_path, monkeypatch):
    """A gated edge yields action:approve with a stable rule_key wire:<from>:<to>; an ungated wired edge does not approve."""
    manager, _, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    _wire(manager, "add", "worker-a", "orch", "--gated")
    msg = {"target": "orch", "message": "hi"}
    d1 = _gate(manager, "message_agent", msg)
    d2 = _gate(manager, "message_agent", msg)
    assert _act(d1) == "approve"
    assert d1.get("rule_key") == "wire:worker-a:orch" == d2.get("rule_key")

    m2, _, _ = _load(tmp_path, monkeypatch, profile="worker-b")
    _loaded(m2)
    _wire(m2, "add", "worker-b", "orch")                 # ungated
    assert _act(_gate(m2, "message_agent", {"target": "orch", "message": "hi"})) != "approve"


def test_ac_a2a_f19_2(tmp_path, monkeypatch):
    """The gated-edge approve directive resolves to a DENY under an unattended (single_query) session; the plugin never branches on mode."""
    manager, _, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    _wire(manager, "add", "worker-a", "orch", "--gated")
    assert _act(_gate(manager, "message_agent", {"target": "orch", "message": "hi"})) == "approve"

    import hermes_cli.plugins as plugins_mod
    from approval import gate as approval
    monkeypatch.setattr(plugins_mod, "_plugin_manager", manager, raising=False)
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")   # establish the single-query context
    monkeypatch.setattr(approval, "_get_single_query_approval_mode", lambda: "deny", raising=False)
    resolved = plugins_mod.resolve_pre_tool_block(
        "message_agent", {"target": "orch", "message": "hi"}, session_id="sess-1")
    assert resolved is not None
    assert "single-query" in str(resolved).lower()   # denied specifically by the single-query resolver


# --------------------------------------------------------------------------- #
# ISO-F10 — per-session sandbox predicate (inert until P4)
# --------------------------------------------------------------------------- #
def test_ac_iso_f10_1(tmp_path, monkeypatch):
    """With enforce_sandbox false the sandbox predicate is inert: tool calls pass regardless of backend."""
    monkeypatch.setenv("TERMINAL_ENV", "local")
    manager, _, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    _run_critique(monkeypatch, "sess-1")
    assert _act(_gate(manager, "terminal", {"command": "ls"})) != "block"


def test_ac_iso_f10_2(tmp_path, monkeypatch):
    """With enforce_sandbox true: a mismatched backend blocks; on the matching backend an
    allow-listed stdio mcp_* tool and a dangerous terminal are refused, a benign call passes,
    and ensure_task_env is consulted. The stdio block is the transport-specific sandbox denial
    (allow-listed + stdio + enforce_sandbox), which is distinct from an absent-scope denial."""
    import tools.terminal_tool as tt
    calls = {"env": 0}

    def _ready_env(*a, **k):
        calls["env"] += 1
        return object()                                  # non-None: sandbox env is ready

    monkeypatch.setattr(tt, "ensure_task_env", _ready_env, raising=False)
    # plan_gate off so a mutating terminal reaches the sandbox predicate, not the plan gate.
    # The stdio sample is explicitly allow-listed (transport stdio) so this assertion exercises
    # transport-specific sandbox denial rather than absent-scope denial.
    manager, _, _ = _load(
        tmp_path, monkeypatch, enforce_sandbox=True, plan_gate=False,
        mcp_scope={"worker-a": {"mcp__local_fs__read_file": "stdio"}},
    )
    _loaded(manager)
    _run_critique(monkeypatch, "sess-1")

    monkeypatch.setenv("TERMINAL_ENV", "local")
    assert _act(_gate(manager, "terminal", {"command": "ls"})) == "block"

    monkeypatch.setenv("TERMINAL_ENV", "docker")
    assert _act(_gate(manager, "mcp__local_fs__read_file", {})) == "block"
    assert _act(_gate(manager, "terminal", {"command": "rm -rf /"})) == "block"
    assert _act(_gate(manager, "terminal", {"command": "ls"})) != "block"
    assert calls["env"] >= 1


def test_sandbox_down_leaves_the_board_report_tools_open(tmp_path, monkeypatch):
    """With enforce_sandbox true and the task environment NOT ready (the role's sandbox is unreachable), a worker
    can still read its card and record a heartbeat, a comment or a block: those board tools run in this process,
    never in the sandbox, so a dead sandbox cannot turn a block into a crashed run. Sandbox-consuming calls and
    kanban_complete are still refused."""
    import tools.terminal_tool as tt

    probes = {"n": 0}

    def _env_down(*a, **k):
        probes["n"] += 1                                 # the sandbox is unreachable: no environment (None)

    monkeypatch.setattr(tt, "ensure_task_env", _env_down, raising=False)
    manager, _, _ = _load(tmp_path, monkeypatch, enforce_sandbox=True, plan_gate=False)
    _loaded(manager)
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    not_ready = "task environment is not ready"
    for tool, args in (("terminal", {"command": "ls"}), ("read_file", {"path": "x"}),
                       ("write_file", {"path": "x", "content": ""}), ("kanban_complete", {})):
        d = _gate(manager, tool, args)
        assert _act(d) == "block" and not_ready in (d.get("message") or ""), tool
    before = probes["n"]
    for tool, args in (("kanban_show", {}), ("kanban_heartbeat", {"note": "sandbox unreachable"}),
                       ("kanban_comment", {"body": "sandbox unreachable"}),
                       ("kanban_block", {"reason": "sandbox unreachable"})):
        d = _gate(manager, tool, args)
        assert _act(d) != "block", (tool, d)             # allowed by every gate, not only the sandbox one
    assert probes["n"] == before, "the board report tools must not probe the sandbox"
    # The exemption sits after the integrity checks: a mismatched backend still refuses them.
    monkeypatch.setenv("TERMINAL_ENV", "local")
    d = _gate(manager, "kanban_block", {"reason": "x"})
    assert _act(d) == "block" and "sandbox: refused" in (d.get("message") or "")


def test_codex_critique_sends_every_artifact_including_empty_ones(tmp_path, monkeypatch):
    """An empty file is reviewable context next to a non-blank artifact; blank-only is refused."""
    from agent import plugin_llm
    _load(tmp_path, monkeypatch)
    seen = []

    async def _fake(self, **kw):
        seen.append("\n".join(str(b.get("text")) for b in kw.get("input") or []))
        return plugin_llm.PluginLlmStructuredResult(
            text="{}", provider="t", model="t", agent_id="t",
            parsed={"verdict": "approve", "stage": "OUTPUT_REVIEW", "findings": []},
            content_type="json")

    monkeypatch.setattr(plugin_llm.PluginLlm, "acomplete_structured", _fake, raising=False)
    out = json.loads(registry.dispatch("codex_critique", {"stage": "OUTPUT_REVIEW", "artifacts": [
        {"name": "EMPTY_INIT_PY", "content": ""}, {"name": "diff", "content": "x = 1"}]},
        session_id="sess-1"))
    assert out["ok"] is True
    assert "EMPTY_INIT_PY" in seen[0] and "x = 1" in seen[0]
    seen.clear()
    blank = json.loads(registry.dispatch("codex_critique", {"stage": "OUTPUT_REVIEW", "artifacts": [
        {"name": "a", "content": ""}, {"name": "b", "content": "  \n"}]}, session_id="sess-1"))
    assert blank["reason"] == "critique_no_artifacts" and seen == []


def _critique_backend_kwargs(tmp_path, monkeypatch, **settings):
    """The kwargs one codex_critique hands the plugin-LLM lane (its stubbed acomplete_structured)."""
    from agent import plugin_llm
    _load(tmp_path, monkeypatch, **settings)
    seen = []

    async def _fake(self, **kw):
        seen.append(kw)
        return plugin_llm.PluginLlmStructuredResult(
            text="{}", provider="t", model="t", agent_id="t",
            parsed={"verdict": "approve", "stage": "OUTPUT_REVIEW", "findings": []},
            content_type="json")

    monkeypatch.setattr(plugin_llm.PluginLlm, "acomplete_structured", _fake, raising=False)
    out = json.loads(registry.dispatch("codex_critique", {"stage": "OUTPUT_REVIEW", "artifacts": [
        {"name": "diff", "content": "x = 1"}]}, session_id="sess-1"))
    assert out["ok"] is True and len(seen) == 1
    return seen[0]


@pytest.mark.parametrize("setting, expected", [
    (None, 180.0), (45, 45.0), ("90", 90.0), (2.5, 2.5), ("abc", 180.0), (0, 180.0), (-5, 180.0), (0.5, 180.0),
    ("inf", 180.0), ("nan", 180.0), (3601, 180.0), (10 ** 400, 180.0), (True, 180.0)])
def test_codex_critique_passes_an_explicit_backend_timeout(tmp_path, monkeypatch, setting, expected):
    """Every critique backend call carries critique_timeout_s (default 180 s), never the host's 30 s default; a bad
    value falls back to the default and never breaks registration."""
    overrides = {} if setting is None else {"critique_timeout_s": setting}
    assert _critique_backend_kwargs(tmp_path, monkeypatch, **overrides)["timeout"] == expected


@pytest.mark.parametrize("setting, expected", [
    (None, 16384), (8192, 8192), ("4096", 4096), (16384.0, 16384), (256.9, 16384), ("4096.0", 16384),
    ("abc", 16384), (100, 16384), (200000, 16384), (float("inf"), 16384), (10 ** 400, 16384), (True, 16384)])
def test_codex_critique_passes_an_explicit_output_cap(tmp_path, monkeypatch, setting, expected):
    """Every critique backend call carries critique_max_output_tokens (default 16384) as max_tokens; a bad value falls
    back to the default and never breaks registration. With critique_body_max_tokens the public cap is not sent."""
    overrides = {} if setting is None else {"critique_max_output_tokens": setting}
    assert _critique_backend_kwargs(tmp_path, monkeypatch, **overrides)["max_tokens"] == expected
    assert _critique_backend_kwargs(tmp_path / "b", monkeypatch, critique_body_max_tokens=True)["max_tokens"] is None


@pytest.fixture
def chat_endpoint(monkeypatch):
    """A local OpenAI-compatible chat endpoint reached under public-looking host names; it records each request body
    and answers with a well-formed approve verdict."""
    import socket
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from agent.auxiliary_client import shutdown_cached_clients
    hosts = ("gateway.invalid", "nim.invalid")
    resolve = socket.getaddrinfo

    def _local(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        return resolve("127.0.0.1" if name in hosts else host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", _local)
    monkeypatch.setenv("NO_PROXY", ",".join(("127.0.0.1", "localhost") + hosts))
    requests = []
    verdict = json.dumps({"verdict": "approve", "stage": "OUTPUT_REVIEW", "findings": []})

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(payload)
            response = {"id": "c1", "created": 1, "model": payload.get("model"), "object": "chat.completion",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": verdict},
                                     "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
            if payload.get("stream"):
                response["object"] = "chat.completion.chunk"
                response["choices"][0]["delta"] = response["choices"][0].pop("message")
                body, content_type = f"data: {json.dumps(response)}\n\ndata: [DONE]\n\n".encode(), "text/event-stream"
            else:
                body, content_type = json.dumps(response).encode(), "application/json"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    shutdown_cached_clients()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield server.server_port, requests
    finally:
        shutdown_cached_clients()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("route, body_cap, wire_cap", [
    ("gateway", True, {"max_tokens": 16384}),
    ("gateway", False, {}),
    ("nim", False, {"max_tokens": 16384}),
    ("nim", True, {"max_tokens": 16384}),
])
def test_codex_critique_output_cap_on_the_wire(tmp_path, monkeypatch, chat_endpoint, route, body_cap, wire_cap):
    """Through the host's real auxiliary path and HTTP transport: on an OpenAI-compatible gateway route the host drops
    an explicit max_tokens, so only critique_body_max_tokens puts the cap on the wire; on a route where the host
    forwards it, the public cap arrives. A request names at most one token limit and runs under critique_timeout_s."""
    from agent import auxiliary_client
    port, requests = chat_endpoint
    if route == "gateway":
        model = {"provider": "custom", "default": "vendor/reasoning-model",
                 "base_url": f"http://gateway.invalid:{port}/v1", "api_key": "test-key"}
    else:
        monkeypatch.setenv("NVIDIA_API_KEY", "test-key")
        monkeypatch.setenv("NVIDIA_BASE_URL", f"http://nim.invalid:{port}/v1")
        model = {"provider": "nvidia", "default": "vendor/reasoning-model"}
    built = []
    real_build = auxiliary_client._build_call_kwargs

    def _spy(*args, **kwargs):
        out = real_build(*args, **kwargs)
        built.append(out)
        return out

    monkeypatch.setattr(auxiliary_client, "_build_call_kwargs", _spy)
    _load(tmp_path, monkeypatch, critique_body_max_tokens=body_cap, config_extra={"model": model})
    out = json.loads(registry.dispatch("codex_critique", {"stage": "OUTPUT_REVIEW", "artifacts": [
        {"name": "diff", "content": "x = 1"}]}, session_id="sess-1"))
    assert out["ok"] is True and out["verdict"] == "approve", out
    assert len(requests) == 1 and requests[0]["model"] == "vendor/reasoning-model"
    assert {k: v for k, v in requests[0].items() if k in ("max_tokens", "max_completion_tokens")} == wire_cap
    assert requests[0]["response_format"] == {"type": "json_object"}
    assert built and built[-1]["timeout"] == 180.0


@pytest.mark.parametrize("provider, body_cap, wire_caps", [
    ("llm-gateway", True, [{"max_tokens": 12000}]),
    # Without the setting the critique's cap never reaches this route; whether the provider-wide cap does is the
    # host's business (today it does not for a named provider spelled without custom:).
    ("llm-gateway", False, [{}, {"max_tokens": 128000}]),
    # Spelled custom:<name>, the host layers the entry's extra_body under every auxiliary call to it: the provider-wide
    # cap arrives on its own, and the critique's cap replaces it.
    ("custom:llm-gateway", False, [{"max_tokens": 128000}]),
    ("custom:llm-gateway", True, [{"max_tokens": 12000}]),
])
def test_codex_critique_cap_beats_the_gateway_providers_own_cap(tmp_path, monkeypatch, chat_endpoint, provider,
                                                                 body_cap, wire_caps):
    """A gateway provider whose entry carries its own extra_body cap (as a fleet renders it): with
    critique_body_max_tokens the critique's configured cap is the one token limit on the wire for this call."""
    port, requests = chat_endpoint
    monkeypatch.setenv("GATEWAY_TEST_KEY", "test-key")
    _load(tmp_path, monkeypatch, critique_body_max_tokens=body_cap, critique_max_output_tokens=12000,
          config_extra={
              "model": {"provider": provider, "default": "vendor/reasoning-model"},
              "providers": {"llm-gateway": {
                  "base_url": f"http://gateway.invalid:{port}/v1", "key_env": "GATEWAY_TEST_KEY",
                  "api_mode": "chat_completions", "extra_body": {"max_tokens": 128000}}},
          })
    out = json.loads(registry.dispatch("codex_critique", {"stage": "OUTPUT_REVIEW", "artifacts": [
        {"name": "diff", "content": "x = 1"}]}, session_id="sess-1"))
    assert out["ok"] is True and out["verdict"] == "approve", out
    assert len(requests) == 1 and requests[0]["model"] == "vendor/reasoning-model"
    assert {k: v for k, v in requests[0].items() if k in ("max_tokens", "max_completion_tokens")} in wire_caps


@pytest.mark.parametrize("path", ["tool", "slash"])
def test_codex_critique_record_failure_is_an_error_without_verdict(tmp_path, monkeypatch, path):
    """A critique row that cannot be recorded is ok:false critique_record_failed, no verdict, gate still blocked."""
    import sqlite3

    from model_tools import _run_async
    manager, _, _ = _load(tmp_path, monkeypatch)
    loaded = _loaded(manager)
    _wire(manager, "add", "worker-a", "orch")

    def _raise(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(loaded.module.stores, "record_critique", _raise)
    _run_critique(monkeypatch, "sR")                     # installs the stubbed backend
    if path == "tool":
        out = json.loads(registry.dispatch("codex_critique", {
            "stage": "OUTPUT_REVIEW", "artifacts": [{"name": "diff", "content": "x"}]}, session_id="sR"))
    else:
        handler = manager._plugin_commands["codex-critique"]["handler"]
        out = json.loads(_run_async(handler("OUTPUT_REVIEW the drafted reply", session_id="sR")))
    assert out.get("ok") is False, out
    assert out.get("reason") == "critique_record_failed", out
    assert "verdict" not in out, out
    msg = {"target": "orch", "message": "[Review Verdict] APPROVE"}
    assert _act(_gate(manager, "message_agent", msg, session_id="sR")) == "block"
