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
import logging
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
        # ("no card, no write") is off here; the chain setting has its own tests at the end of this file.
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


def _run_critique(monkeypatch, session_id, verdict="approve", stage="OUTPUT_REVIEW", expect_ok=True):
    """Run the real codex_critique tool with a stubbed plugin-LLM lane (and check that it answered ok with the
    stubbed verdict, unless ``expect_ok`` is False)."""
    from agent import plugin_llm
    calls = {"n": 0}

    async def _fake(self, **kw):
        calls["n"] += 1
        return plugin_llm.PluginLlmStructuredResult(
            text="{}", provider="test", model="test", agent_id="test",
            parsed={"verdict": verdict, "stage": stage,
                    "findings": [{"location": "x.py:1", "problem": "p", "fix": "f"}]},
            content_type="json")

    monkeypatch.setattr(plugin_llm.PluginLlm, "acomplete_structured", _fake, raising=False)
    out = json.loads(registry.dispatch("codex_critique",
                                       {"stage": stage, "artifacts": [{"name": "diff", "content": "x"}]},
                                       session_id=session_id))
    if expect_ok:
        assert out.get("ok") is True and out.get("verdict") == verdict, out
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
    _wire(manager, "add", "default", "orch")             # a review hand-off is checked as this root home: default
    msg = {"target": "orch", "message": "[Fix Report] done"}
    kanban = {"task_id": "t1", "reviewer": "orch"}       # an unclaimed review names its reviewer (A2A-F18)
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


def test_ac_loop_f37_8(tmp_path, monkeypatch):
    """A must-fix OUTPUT_REVIEW keeps every critique-gated delivery shut; the NEWEST critique of the stage decides:
    a later approve opens it and a must-fix after that shuts it again (NanoClaw gate-critique-on-deliver.sh:376-387)."""
    manager, _, _ = _load(tmp_path, monkeypatch)
    _loaded(manager)
    _wire(manager, "add", "worker-a", "orch")
    deliveries = [("message_agent", {"target": "orch", "message": "[Fix Report] done"}),
                  ("kanban_complete", {"task_id": "t1", "summary": "done"}),
                  ("terminal", {"command": "gh pr create --title x --body y"})]
    _run_critique(monkeypatch, "sess-1", verdict="must-fix")
    for tool, args in deliveries:
        d = _gate(manager, tool, args)
        assert _act(d) == "block" and "must-fix" in d.get("message", "") and "OUTPUT_REVIEW" in d["message"], tool
    _run_critique(monkeypatch, "sess-1", verdict="approve")
    for tool, args in deliveries:
        assert _act(_gate(manager, tool, args)) != "block", tool
    _run_critique(monkeypatch, "sess-1", verdict="must-fix")
    for tool, args in deliveries:
        assert _act(_gate(manager, tool, args)) == "block", tool


def test_ac_loop_f37_9(tmp_path, monkeypatch):
    """With PLAN_REVIEW, CODE_REVIEW and OUTPUT_REVIEW required: a must-fix PLAN_REVIEW blocks, a must-fix
    CODE_REVIEW does not (presence only, as in NanoClaw), a critique row with no verdict fails closed, and another
    session's approve never clears this one."""
    stages = ["PLAN_REVIEW", "CODE_REVIEW", "OUTPUT_REVIEW"]
    manager, _, _ = _load(tmp_path, monkeypatch, required_stages=stages)
    loaded = _loaded(manager)
    done = ("kanban_complete", {"task_id": "t1", "summary": "done"})
    for stage in stages:
        _run_critique(monkeypatch, "s-ok", stage=stage)
    assert _act(_gate(manager, *done, session_id="s-ok")) != "block"           # control: all approve
    _run_critique(monkeypatch, "s-ok", stage="CODE_REVIEW", verdict="must-fix")
    assert _act(_gate(manager, *done, session_id="s-ok")) != "block"           # CODE_REVIEW: presence only
    _run_critique(monkeypatch, "s-ok", stage="PLAN_REVIEW", verdict="must-fix")
    d = _gate(manager, *done, session_id="s-ok")
    assert _act(d) == "block" and "PLAN_REVIEW" in d["message"] and "must-fix" in d["message"]
    for stage in stages:                                                    # another session approves everything
        _run_critique(monkeypatch, "s-other", stage=stage)
    assert _act(_gate(manager, *done, session_id="s-ok")) == "block"
    for stage in ("PLAN_REVIEW", "CODE_REVIEW"):
        _run_critique(monkeypatch, "s-none", stage=stage)
    loaded.module.stores.record_critique("s-none", "OUTPUT_REVIEW")           # a row with no verdict recorded
    d = _gate(manager, *done, session_id="s-none")
    assert _act(d) == "block" and "no verdict" in d["message"] and "OUTPUT_REVIEW" in d["message"]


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


# A2A-F18 — a review hand-off reassigns the card, so it needs a wiring edge like kanban_create(assignee=) does.
# These drive the real tool call (core pre_tool_call dispatch through the active profile's plugin manager, then the
# kanban handler on a real board) and read the card back from the board.
_REVIEW_FLEET = {}
_AS_TOKENS = []


def _review_fleet(tmp_path, monkeypatch, *profiles, root_name="root", serve_root=False, outside=()):
    """A gateway root with one home per profile under <root>/profiles (and the root home itself, profile
    ``default``, with ``serve_root``), each running nv-fleet-gates over the same wiring store, and an empty board.
    ``_as`` switches the active profile the way a gateway serving several profiles does (a per-turn home override,
    a plugin manager per home). Every named profile here is installed, so core itself accepts each one as a
    reviewer. Each name in ``outside`` gets a home folder of that name under <tmp>/outside, outside the gateway
    root (``_as`` it as ``outside/<name>``)."""
    import importlib

    from hermes_cli import kanban_db as kb
    from hermes_cli.profiles import profile_exists

    importlib.import_module("tools.kanban_tools")  # registers the real kanban handlers
    root = tmp_path / root_name
    root.mkdir()
    edges_db = tmp_path / "fleet" / "edges.db"
    edges_db.parent.mkdir(parents=True)
    bundled = tmp_path / "empty-bundled"
    bundled.mkdir()
    homes = ([root] if serve_root else []) + [root / "profiles" / p for p in profiles]
    homes += [tmp_path / "outside" / name for name in outside]
    for home in homes:
        (home / "plugins").mkdir(parents=True)
        shutil.copytree(PLUGIN_SRC, home / "plugins" / PLUGIN_KEY)
        settings = _base_settings(home, edges_db)
        cfg = {"plugins": {"enabled": [PLUGIN_KEY], "entries": {PLUGIN_KEY: {"settings": settings}}}}
        (home / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    if not serve_root:
        (root / "config.yaml").write_text("{}\n", encoding="utf-8")
    _prime_registry(monkeypatch, homes[0], bundled)
    _REVIEW_FLEET["root"] = root
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "board"))
    for key in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID",
                "HERMES_KANBAN_CLAIM_LOCK"):
        monkeypatch.delenv(key, raising=False)
    for profile in profiles:
        assert profile_exists(profile), profile
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()


def _leave_profile():
    """Undo ``_as``'s home override (one at a time, newest first)."""
    from hermes_constants import reset_hermes_home_override

    while _AS_TOKENS:
        reset_hermes_home_override(_AS_TOKENS.pop())


def _as(monkeypatch, profile, tid=None, claim=None):
    """Run the next calls as ``profile`` (``default``: the root home); as the dispatcher's worker for ``tid`` holding
    ``claim`` (run id, claim lock) when given. A fresh critique in that profile's store makes the critique gate pass,
    so only the wiring edge decides. Returns that profile's plugin manager."""
    from hermes_cli import plugins as plugins_mod
    from hermes_constants import set_hermes_home_override

    _leave_profile()
    if profile == "default":
        home = _REVIEW_FLEET["root"]
    elif profile.startswith("outside/"):
        home = _REVIEW_FLEET["root"].parent / profile
    else:
        home = _REVIEW_FLEET["root"] / "profiles" / profile
    _AS_TOKENS.append(set_hermes_home_override(home))
    run_id, lock = claim if claim else (None, None)
    for key, value in (("HERMES_KANBAN_TASK", tid), ("HERMES_KANBAN_RUN_ID", run_id),
                       ("HERMES_KANBAN_CLAIM_LOCK", lock)):
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, str(value))
    plugins_mod.discover_plugins()
    manager = plugins_mod.get_plugin_manager()
    _loaded(manager)
    _run_critique(monkeypatch, "sess-1")
    return manager


@pytest.fixture
def _home_override():
    yield
    _leave_profile()
    _REVIEW_FLEET.clear()


def _new_card(assignee, board=None):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    with kbc.connect_closing(board=board) as conn:
        return kb.create_task(conn, title="feature", assignee=assignee)


def _claim(tid, review=False, board=None):
    """The dispatcher's claim: (run id, claim lock)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    with kbc.connect_closing(board=board) as conn:
        task = kb.claim_review_task(conn, tid) if review else kb.claim_task(conn, tid)
    assert task is not None
    return task.current_run_id, task.claim_lock


def _card(tid, board=None):
    """(assignee, status, event kinds) as the board holds them."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    with kbc.connect_closing(board=board) as conn:
        task = kb.get_task(conn, tid)
        return task.assignee, task.status, [e.kind for e in kb.list_events(conn, tid)]


def _call(tool, **args):
    """The real tool call: the active profile's pre_tool_call vetoes, then the handler."""
    import model_tools

    return json.loads(model_tools.handle_function_call(tool, args, task_id="task-1", session_id="sess-1"))


def test_a2a_f18_review_handoff_to_an_unwired_reviewer_is_refused_and_the_card_stays(
        tmp_path, monkeypatch, _home_override):
    """kanban_request_review(reviewer=X) reassigns the card to X. With no edge to X the call is refused, and the card
    keeps its assignee, its status and its events. The wired control shows the same call does reassign."""
    _review_fleet(tmp_path, monkeypatch, "worker-a", "worker-b", "worker-c")
    tid = _new_card("worker-a")
    manager = _as(monkeypatch, "worker-a", tid, _claim(tid))
    _wire(manager, "add", "worker-a", "worker-c")
    before = _card(tid)
    assert before[:2] == ("worker-a", "running")

    out = _call("kanban_request_review", summary="implemented and tested", reviewer="worker-b")
    assert "wired-only: worker-a is not wired to worker-b" in out.get("error", ""), out
    assert "worker-c" in out["error"]                     # names the wired teammates
    assert _card(tid) == before                           # not reassigned, still running, no new event

    out = _call("kanban_request_review", summary="implemented and tested", reviewer="worker-c")
    assert out.get("ok"), out
    assert _card(tid)[:2] == ("worker-c", "review")


def test_a2a_f18_review_handoff_checks_the_profile_core_assigns(tmp_path, monkeypatch, _home_override):
    """The gate checks the reviewer core will assign: stripped and lowercased, and any spelling of "default" (which
    core always treats as installed) is the root profile, not a wired teammate."""
    _review_fleet(tmp_path, monkeypatch, "worker-a", "worker-c")
    tid = _new_card("worker-a")
    manager = _as(monkeypatch, "worker-a", tid, _claim(tid))
    _wire(manager, "add", "worker-a", "worker-c")
    before = _card(tid)

    for spelling in ("Default", " DEFAULT ", "default"):
        out = _call("kanban_request_review", summary="done", reviewer=spelling)
        assert "wired-only: worker-a is not wired to default" in out.get("error", ""), (spelling, out)
        assert _card(tid) == before, spelling
    for bad in ("   ", "\t"):
        directive = _gate(manager, "kanban_request_review", {"summary": "done", "reviewer": bad})
        assert _act(directive) == "block" and "wired-only" in directive["message"], (bad, directive)

    out = _call("kanban_request_review", summary="done", reviewer=" Worker-C ")
    assert out.get("ok"), out
    assert _card(tid)[:2] == ("worker-c", "review")


def test_a2a_f18_review_handoff_on_a_gated_edge_waits_for_a_human(tmp_path, monkeypatch, _home_override):
    """A gated edge escalates the review hand-off to the human gate; unattended, the gate denies it and the card
    stays. The escalation carries the edge's rule key."""
    try:
        from approval import gate as approval        # newer cores
    except ImportError:
        from tools import approval

    _review_fleet(tmp_path, monkeypatch, "worker-a", "worker-c")
    tid = _new_card("worker-a")
    manager = _as(monkeypatch, "worker-a", tid, _claim(tid))
    _wire(manager, "add", "worker-a", "worker-c", "--gated")
    before = _card(tid)

    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    monkeypatch.setattr(approval, "_get_single_query_approval_mode", lambda: "deny", raising=False)
    out = _call("kanban_request_review", summary="done", reviewer="worker-c")
    assert "single-query" in out.get("error", "").lower(), out     # denied by the human gate, not refused outright
    assert _card(tid) == before

    directive = _gate(manager, "kanban_request_review", {"summary": "done", "reviewer": "worker-c"})
    assert _act(directive) == "approve" and directive.get("rule_key") == "wire:worker-a:worker-c", directive


def test_a2a_f18_re_review_with_no_reviewer_follows_the_edge(tmp_path, monkeypatch, _home_override):
    """A re-review with no reviewer reassigns from the card's history: core gives the card back to the reviewer of
    the last changes_requested run. That hand-off needs the edge when it is called: once the edge is removed, it is
    refused and the card stays."""
    _review_fleet(tmp_path, monkeypatch, "worker-a", "worker-c")
    tid = _new_card("worker-a")

    # One cycle while wired: worker-a -> worker-c (review) -> worker-a (changes) -> worker-c (re-review, no reviewer).
    manager = _as(monkeypatch, "worker-a", tid, _claim(tid))
    _wire(manager, "add", "worker-a", "worker-c")
    assert _call("kanban_request_review", summary="done", reviewer="worker-c").get("ok")
    _as(monkeypatch, "worker-c", tid, _claim(tid, review=True))
    assert _call("kanban_request_changes", reason="fix the tests").get("ok")
    assert _card(tid)[:2] == ("worker-a", "ready")
    _as(monkeypatch, "worker-a", tid, _claim(tid))
    assert _call("kanban_request_review", summary="fixed").get("ok")
    assert _card(tid)[:2] == ("worker-c", "review")
    _as(monkeypatch, "worker-c", tid, _claim(tid, review=True))
    assert _call("kanban_request_changes", reason="one more").get("ok")

    _wire(manager, "remove", "worker-a", "worker-c")
    _as(monkeypatch, "worker-a", tid, _claim(tid))
    before = _card(tid)
    out = _call("kanban_request_review", summary="fixed again")
    assert "wired-only: worker-a is not wired to worker-c" in out.get("error", ""), out
    assert _card(tid) == before


def test_a2a_f18_re_review_with_no_reviewer_needs_the_cards_claim(tmp_path, monkeypatch, _home_override):
    """The history-based re-review target is read again by core when it writes. A caller that does not hold the
    card's running claim (a chat turn naming the card) could see the history change in between, so it must name the
    reviewer; the card stays. Naming it goes through."""
    _review_fleet(tmp_path, monkeypatch, "worker-a", "worker-c")
    tid = _new_card("worker-a")
    manager = _as(monkeypatch, "worker-a", tid, _claim(tid))
    _wire(manager, "add", "worker-a", "worker-c")
    assert _call("kanban_request_review", summary="done", reviewer="worker-c").get("ok")
    _as(monkeypatch, "worker-c", tid, _claim(tid, review=True))
    assert _call("kanban_request_changes", reason="fix the tests").get("ok")

    _as(monkeypatch, "worker-a")                          # not the dispatcher's worker for the card
    before = _card(tid)
    assert before[:2] == ("worker-a", "ready")
    out = _call("kanban_request_review", task_id=tid, summary="fixed")
    assert "pass reviewer=<profile> explicitly" in out.get("error", ""), out
    assert _card(tid) == before
    assert _call("kanban_request_review", task_id=tid, summary="fixed", reviewer="worker-c").get("ok")
    assert _card(tid)[:2] == ("worker-c", "review")


def test_a2a_f18_request_changes_follows_the_edge(tmp_path, monkeypatch, _home_override):
    """kanban_request_changes gives the card back to the implementer of the last review_requested event. That
    hand-off needs the edge when it is called: once the edge is removed, it is refused and the card stays."""
    _review_fleet(tmp_path, monkeypatch, "worker-a", "worker-c")
    tid = _new_card("worker-a")
    manager = _as(monkeypatch, "worker-a", tid, _claim(tid))
    _wire(manager, "add", "worker-a", "worker-c")
    assert _call("kanban_request_review", summary="done", reviewer="worker-c").get("ok")
    _as(monkeypatch, "worker-c", tid, _claim(tid, review=True))

    _wire(manager, "remove", "worker-a", "worker-c")
    before = _card(tid)
    assert before[:2] == ("worker-c", "running")
    out = _call("kanban_request_changes", reason="still failing")
    assert "wired-only: worker-c is not wired to worker-a" in out.get("error", ""), out
    assert _card(tid) == before

    _wire(manager, "add", "worker-a", "worker-c")
    assert _call("kanban_request_changes", reason="still failing").get("ok")
    assert _card(tid)[:2] == ("worker-a", "ready")


def test_a2a_f18_review_handoff_reads_the_board_the_call_names(tmp_path, monkeypatch, _home_override):
    """The card's history and claim are read on the board the call names (``board=``), the board core writes."""
    from hermes_cli.kanban_db_boards import create_board

    _review_fleet(tmp_path, monkeypatch, "worker-a", "worker-c")
    create_board("side")
    tid = _new_card("worker-a", board="side")
    manager = _as(monkeypatch, "worker-a")
    _wire(manager, "add", "worker-a", "worker-c")
    _claim(tid, board="side")
    assert _call("kanban_request_review", task_id=tid, board="side", summary="done", reviewer="worker-c").get("ok")
    _as(monkeypatch, "worker-c", tid, _claim(tid, review=True, board="side"))
    _wire(manager, "remove", "worker-a", "worker-c")
    before = _card(tid, board="side")
    out = _call("kanban_request_changes", task_id=tid, board="side", reason="still failing")
    assert "wired-only: worker-c is not wired to worker-a" in out.get("error", ""), out
    assert _card(tid, board="side") == before


def test_a2a_f18_review_self_is_the_profile_served_here(tmp_path, monkeypatch, _home_override):
    """Only the profile served from this home is "self". A root home whose folder name equals a named profile is
    still the ``default`` profile: its hand-off to that named profile needs an edge from ``default``, and naming
    ``default`` keeps the card."""
    _review_fleet(tmp_path, monkeypatch, "worker-b", root_name="worker-b", serve_root=True)
    tid, own = _new_card("default"), _new_card("default")
    _as(monkeypatch, "default", tid, _claim(tid))
    before = _card(tid)
    out = _call("kanban_request_review", summary="done", reviewer="worker-b")
    assert "wired-only: default is not wired to worker-b" in out.get("error", ""), out
    assert _card(tid) == before

    _as(monkeypatch, "default", own, _claim(own))
    assert _call("kanban_request_review", summary="done", reviewer="default").get("ok")
    assert _card(own)[:2] == ("default", "review")


def test_a2a_f18_review_without_a_hand_off_needs_no_edge(tmp_path, monkeypatch, _home_override):
    """No edge is needed when the card stays with the caller: a first review with no reviewer, or the caller naming
    itself in any spelling."""
    _review_fleet(tmp_path, monkeypatch, "worker-a")
    first, own = _new_card("worker-a"), _new_card("worker-a")

    manager = _as(monkeypatch, "worker-a", first, _claim(first))
    for args in ({"summary": "done"}, {"summary": "done", "reviewer": ""}, {"summary": "done", "reviewer": None}):
        assert "wired-only" not in str((_gate(manager, "kanban_request_review", args) or {}).get("message")), args
    assert _call("kanban_request_review", summary="done").get("ok")
    assert _card(first)[:2] == ("worker-a", "review")

    _as(monkeypatch, "worker-a", own, _claim(own))
    assert _call("kanban_request_review", summary="done", reviewer=" Worker-A ").get("ok")
    assert _card(own)[:2] == ("worker-a", "review")


def test_a2a_f18_unclaimed_review_needs_a_named_reviewer(tmp_path, monkeypatch, _home_override):
    """A review with no reviewer takes its target from the card's history, which core reads again when it writes. So
    it is checked only under the card's running claim, before the history is read: a first review, or a re-review
    whose last reviewer is the caller, could find another history by the time core writes. Without the claim the
    call names its reviewer; the card stays."""
    _review_fleet(tmp_path, monkeypatch, "worker-a", "worker-c")
    first = _new_card("worker-a")
    manager = _as(monkeypatch, "worker-a")                # a chat turn naming the card: no claim
    _wire(manager, "add", "worker-a", "worker-c")
    before = _card(first)
    out = _call("kanban_request_review", task_id=first, summary="done")
    assert "this call does not hold the card's running claim" in out.get("error", ""), out
    assert _card(first) == before

    own = _new_card("worker-a")                           # last reviewed by worker-a itself
    _as(monkeypatch, "worker-a", own, _claim(own))
    assert _call("kanban_request_review", summary="done", reviewer="worker-a").get("ok")
    _as(monkeypatch, "worker-a", own, _claim(own, review=True))
    assert _call("kanban_request_changes", reason="again").get("ok")
    _as(monkeypatch, "worker-a")
    before = _card(own)
    assert before[:2] == ("worker-a", "ready")
    out = _call("kanban_request_review", task_id=own, summary="fixed")
    assert "pass reviewer=<profile> explicitly" in out.get("error", ""), out
    assert _card(own) == before


def test_a2a_f18_review_claim_is_the_claim_on_the_board_the_call_names(tmp_path, monkeypatch, _home_override):
    """The claim that lets a review tool take its target from history is the claim on the board the call names (the
    board core writes), not a claim on a card with the same id on another board."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_boards import create_board

    _review_fleet(tmp_path, monkeypatch, "worker-a", "worker-c")
    create_board("side")
    monkeypatch.setattr(kb, "_new_task_id", lambda: "t_0a0a0a0a")
    tid = _new_card("worker-a")
    assert _new_card("worker-a", board="side") == tid
    manager = _as(monkeypatch, "worker-a", tid, _claim(tid))    # the claim on the default board
    _wire(manager, "add", "worker-a", "worker-c")
    for tool, args in (("kanban_request_review", {"summary": "done"}),
                       ("kanban_request_changes", {"reason": "again"})):
        assert _act(_gate(manager, tool, args)) != "block", tool
        directive = _gate(manager, tool, {**args, "board": "side"})
        assert _act(directive) == "block" and "does not hold the card's running claim" in directive["message"], (
            tool, directive)


def test_a2a_f18_request_changes_needs_the_cards_claim(tmp_path, monkeypatch, _home_override):
    """kanban_request_changes takes its target (the implementer) from the card's history, which core reads again when
    it writes, and core holds the write to the caller's run only for the card's claimed worker. So the call needs
    the card's running claim, also when the card goes back to the caller itself; without it the card stays."""
    _review_fleet(tmp_path, monkeypatch, "worker-a", "worker-c")
    tid = _new_card("worker-a")
    manager = _as(monkeypatch, "worker-a", tid, _claim(tid))
    _wire(manager, "add", "worker-a", "worker-c")
    assert _call("kanban_request_review", summary="done", reviewer="worker-c").get("ok")
    review_run = _claim(tid, review=True)

    _as(monkeypatch, "worker-c")                          # a chat turn naming the card: not the reviewer's run
    before = _card(tid)
    assert before[:2] == ("worker-c", "running")
    out = _call("kanban_request_changes", task_id=tid, reason="still failing")
    assert "this call does not hold the card's running claim" in out.get("error", ""), out
    assert _card(tid) == before
    _as(monkeypatch, "worker-c", tid, review_run)
    assert _call("kanban_request_changes", reason="still failing").get("ok")
    assert _card(tid)[:2] == ("worker-a", "ready")

    own = _new_card("worker-a")                           # implemented and reviewed by worker-a
    _as(monkeypatch, "worker-a", own, _claim(own))
    assert _call("kanban_request_review", summary="done", reviewer="worker-a").get("ok")
    review_run = _claim(own, review=True)
    _as(monkeypatch, "worker-a")
    before = _card(own)
    out = _call("kanban_request_changes", task_id=own, reason="again")
    assert "this call does not hold the card's running claim" in out.get("error", ""), out
    assert _card(own) == before
    _as(monkeypatch, "worker-a", own, review_run)
    assert _call("kanban_request_changes", reason="again").get("ok")
    assert _card(own)[:2] == ("worker-a", "ready")


def test_a2a_f18_review_caller_is_the_profile_id_of_this_home(tmp_path, monkeypatch, _home_override):
    """A review hand-off is checked as the profile id served from this home (``default`` for the root home): its
    edge, its approval key and the card's claim. Never the home's folder name: a root home in a folder named like a
    named profile does not use that profile's edges, and an edge stored for ``default`` serves it. A home outside the
    profile layout has no profile id, so its review hand-offs are refused, whatever edge its folder name has."""
    _review_fleet(tmp_path, monkeypatch, "worker-b", "worker-c", root_name="worker-b", serve_root=True,
                  outside=("worker-a",))
    tid = _new_card("default")
    manager = _as(monkeypatch, "default", tid, _claim(tid))
    _wire(manager, "add", "worker-b", "worker-c")         # the named profile's edge, not the root's
    before = _card(tid)
    out = _call("kanban_request_review", summary="done", reviewer="worker-c")
    assert "wired-only: default is not wired to worker-c" in out.get("error", ""), out
    assert _card(tid) == before

    _wire(manager, "add", "default", "worker-c", "--gated")
    directive = _gate(manager, "kanban_request_review", {"summary": "done", "reviewer": "worker-c"})
    assert _act(directive) == "approve" and directive.get("rule_key") == "wire:default:worker-c", directive
    _wire(manager, "remove", "default", "worker-c")
    _wire(manager, "add", "default", "worker-c")
    assert _call("kanban_request_review", summary="done", reviewer="worker-c").get("ok")
    assert _card(tid)[:2] == ("worker-c", "review")

    _as(monkeypatch, "worker-c", tid, _claim(tid, review=True))
    assert _call("kanban_request_changes", reason="fix it").get("ok")
    assert _card(tid)[:2] == ("default", "ready")
    _as(monkeypatch, "default", tid, _claim(tid))         # the root's claim on its card: a re-review goes through
    assert _call("kanban_request_review", summary="fixed").get("ok")
    assert _card(tid)[:2] == ("worker-c", "review")

    other = _new_card("worker-a")
    outside = _as(monkeypatch, "outside/worker-a", other, _claim(other))
    _wire(outside, "add", "worker-a", "worker-c")
    before = _card(other)
    out = _call("kanban_request_review", summary="done", reviewer="worker-c")
    assert "this home is not the home of a live profile of this fleet" in out.get("error", ""), out
    assert _card(other) == before


def test_a2a_f18_review_caller_is_a_live_profile_home_of_this_fleet(tmp_path, monkeypatch, _home_override):
    """Core names any <dir>/profiles/<name> home <name>, also one outside the gateway root. A review hand-off counts
    that id only when it is a live profile of this fleet and its home is the active home. So a foreign
    <dir>/profiles/worker-a home cannot use worker-a's edges, and a home still served after its profile was deleted
    cannot use its own; the call is refused and the card stays. The fleet's own worker-a home is the control."""
    from hermes_cli.profiles import profile_exists, profile_matches_home
    from hermes_constants import mark_named_profile_deleted

    _review_fleet(tmp_path, monkeypatch, "worker-a", "worker-b", "worker-c", outside=("profiles/worker-a",))
    root = _REVIEW_FLEET["root"]
    assert not profile_matches_home("worker-a", tmp_path / "outside" / "profiles" / "worker-a")   # core agrees
    assert profile_matches_home("worker-a", root / "profiles" / "worker-a")
    manager = _as(monkeypatch, "worker-a")
    _wire(manager, "add", "worker-a", "worker-c")
    _wire(manager, "add", "worker-b", "worker-c")
    tid = _new_card("worker-a")

    for home in ("outside/profiles/worker-a", "worker-b"):
        _as(monkeypatch, home)
        if home == "worker-b":                            # deleted while its home is still served
            mark_named_profile_deleted(root / "profiles" / "worker-b")
            assert not profile_exists("worker-b")         # core agrees
        before = _card(tid)
        for tool, args in (("kanban_request_review", {"summary": "done", "reviewer": "worker-c"}),
                           ("kanban_request_changes", {"reason": "again"})):
            out = _call(tool, task_id=tid, **args)
            refusals = ["this home is not the home of a live profile of this fleet"]
            if home == "worker-b":                        # newer core refuses to serve a deleted home itself
                refusals.append("refusing the call (fail-closed)")
            assert any(r in out.get("error", "") for r in refusals), (home, out)
            assert _card(tid) == before, home

    _as(monkeypatch, "worker-a")
    assert _call("kanban_request_review", task_id=tid, summary="done", reviewer="worker-c").get("ok")
    assert _card(tid)[:2] == ("worker-c", "review")


def test_a2a_f18_claim_holds_for_an_assignee_stored_as_written(tmp_path, monkeypatch, _home_override):
    """Core can store a card's assignee as written (``kanban.default_assignee`` = "Worker-A"), keep it when it claims
    the card, and run the worker as worker-a. That worker holds the card's claim: its first review with no reviewer
    keeps the card and goes through."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    try:                                                  # core's kanban.default_assignee write
        from hermes_cli.kanban_db_default_assignee import apply_default_assignee
    except ImportError:
        from hermes_cli.kanban_db_dispatch import _apply_default_assignee as apply_default_assignee
    _review_fleet(tmp_path, monkeypatch, "worker-a", "worker-c")
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="feature")
        assert apply_default_assignee(conn, tid, "Worker-A", dry_run=False)
    claim = _claim(tid)
    assert _card(tid)[:2] == ("Worker-A", "running")
    _as(monkeypatch, "worker-a", tid, claim)
    out = _call("kanban_request_review", summary="done")
    assert out.get("ok"), out
    assert _card(tid)[1] == "review"


# The two safety pins nv-coworker-compose renders into the managed fragment.
_PINS = {"security": {"allow_lazy_installs": False}, "delegation": {"max_iterations": 250},
         "dashboard": {"sessions": "legacy"}}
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
    _run_critique(monkeypatch, "sR", expect_ok=False)    # installs the stubbed backend (its record fails here)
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


# --------------------------------------------------------------------------- #
# The chain setting (OUTBOUND, "no card, no outbound write")
# --------------------------------------------------------------------------- #
NO_CARD = "work happens on chain cards: ask the orchestrator to open one"
PUSH = "git push origin HEAD:topic/fix-1"


def _push_refusal(tmp_path, monkeypatch, chain):
    """The gate's answer to a card-less worker's push with ``chain`` as the nv-fleet-gates chain setting."""
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    manager, _, _ = _load(tmp_path, monkeypatch, chain=chain)
    _loaded(manager)                       # a bad chain value never fails registration
    return _gate(manager, "terminal", {"command": PUSH})


@pytest.mark.parametrize("chain", [None, False, 0, {}, {"outbound_policy": None}, {"outbound_policy": False},
                                   {"outbound_policy": 0}], ids=repr)
def test_no_chain_or_a_chain_that_turns_it_off_leaves_outbound_off(tmp_path, monkeypatch, chain):
    assert _push_refusal(tmp_path, monkeypatch, chain) is None


@pytest.mark.parametrize("chain", [{"outbound_policy": True}, {"outbound_policy": "false"},
                                   {"outbound_policy": "off"}], ids=repr)
def test_a_chain_outbound_policy_other_than_null_or_false_turns_outbound_on(tmp_path, monkeypatch, chain):
    directive = _push_refusal(tmp_path, monkeypatch, chain)
    assert _act(directive) == "block" and NO_CARD in directive["message"]


@pytest.mark.parametrize("chain", ["yes", "", True, 1, [], ["outbound_policy"]], ids=repr)
def test_a_malformed_chain_setting_keeps_outbound_on(tmp_path, monkeypatch, caplog, chain):
    """A chain value that is not a mapping (and not null or false) fails closed, as a malformed outbound_policy
    does: OUTBOUND stays on, so a card-less push is refused, and the bad value is logged."""
    with caplog.at_level(logging.WARNING):
        directive = _push_refusal(tmp_path, monkeypatch, chain)
    assert _act(directive) == "block" and NO_CARD in directive["message"]
    assert any("chain is not a mapping" in r.getMessage() for r in caplog.records)


# --------------------------------------------------------------------------- #
# Critique rounds: a concrete fix per must-fix, at most 3 must-fix rounds per draft
# --------------------------------------------------------------------------- #
# The real codex_critique tool; only the reviewer model's reply is stubbed. A must-fix finding carries a concrete
# fix (a direction such as "clarify" is asked again and, if it repeats, refused: the stage stays unfresh); a later
# round shows the reviewer its previous must-fix findings; at most 3 must-fix rounds per draft (a session's stage
# since its newest approve, and each draft's own since its own newest approve), then the tool runs no further round
# and the session may post to Slack only in a top-level DM. A refused or capped critique records no approving row.
CR_CHANNEL = {"target": "C0123456789", "text": "the post"}
CR_THREAD = {"target": "C0123456789", "thread_ts": "1765400000.000100", "text": "the reply"}
CR_DM = {"target": "U0123456789", "text": "draft + open findings"}     # a person's id: their DM
CR_DM_ID = {"target": "D0123456789", "text": "draft + open findings"}
CR_GOOD = [{"location": "post:2", "problem": "the run id is wrong", "fix": "replace 1234 with 5678"}]
CR_VAGUE = [{"location": "post:2", "problem": "the run id is wrong", "fix": "clarify the run status"}]
CR_DONE = ("kanban_complete", {"task_id": "t1", "summary": "done"})


class _Reviewer:
    """The stubbed reviewer: replies in order (the last one repeats); records every call's instructions and input."""

    def __init__(self, monkeypatch, *replies):
        from agent import plugin_llm

        self.replies, self.calls = list(replies), []
        me = self

        async def _reply(_self, **kw):
            me.calls.append(kw)
            parsed = me.replies[min(len(me.calls), len(me.replies)) - 1]
            return plugin_llm.PluginLlmStructuredResult(text="{}", provider="test", model="test", agent_id="test",
                                                        content_type="json", parsed=parsed)

        monkeypatch.setattr(plugin_llm.PluginLlm, "acomplete_structured", _reply, raising=False)


def _cr_must_fix(findings=CR_GOOD, stage="OUTPUT_REVIEW"):
    return {"verdict": "must-fix", "stage": stage, "findings": findings}


def _cr_approve(stage="OUTPUT_REVIEW"):
    return {"verdict": "approve", "stage": stage, "findings": []}


def _cr(session_id="sess-1", stage="OUTPUT_REVIEW", text="the post"):
    return json.loads(registry.dispatch("codex_critique", {"stage": stage, "task": "card",
                                                           "artifacts": [{"name": "post", "content": text}]},
                                        session_id=session_id))


def _cr_load(tmp_path, monkeypatch, **settings):
    manager, _, _ = _load(tmp_path, monkeypatch, **settings)
    return manager, _loaded(manager).module.stores


def _msg(d):
    return (d or {}).get("message", "") if isinstance(d, dict) else ""


def test_critique_instructions_ask_for_every_finding_and_a_concrete_fix(tmp_path, monkeypatch):
    _cr_load(tmp_path, monkeypatch)
    rv = _Reviewer(monkeypatch, _cr_approve())
    assert _cr()["ok"] is True
    ins = rv.calls[0]["instructions"]
    assert "List EVERY must-fix problem" in ins and "at most 3 rounds for one draft" in ins
    assert "exact replacement text" in ins and "never a direction such as 'clarify'" in ins
    assert "do not send" in ins                     # a refusal stays a must-fix: its fix says not to send


@pytest.mark.parametrize("fix", ["clarify", "Fix it.", "n/a", "see above", "clarify the run status",
                                 "Improve the summary", "make it shorter",
                                 "Please clarify the run status", "Clarify the status of run 123"])
def test_critique_a_direction_is_not_a_concrete_fix(tmp_path, monkeypatch, fix):
    """An unrepaired must-fix counts as a round but is no critique: the stage stays unfresh."""
    manager, _ = _cr_load(tmp_path, monkeypatch)
    finding = [{"location": "post", "problem": "p", "fix": fix}]
    rv = _Reviewer(monkeypatch, _cr_must_fix(finding))
    out = _cr()
    assert out["ok"] is False and out["reason"] == "critique_unusable_fix", out
    assert out["verdict"] == "must-fix" and out["open_findings"] == finding and out["round"] == 1
    assert len(rv.calls) == 2 and "not usable" in rv.calls[1]["instructions"]
    done = _gate(manager, *CR_DONE)
    assert _act(done) == "block" and "critique" in _msg(done)


@pytest.mark.parametrize("fix", ["replace 1234 with 5678", "Update the title to `nightly 12-10`",
                                 "Remove the second paragraph", "do not send: it names a private channel"])
def test_critique_a_concrete_fix_is_accepted_at_once(tmp_path, monkeypatch, fix):
    _cr_load(tmp_path, monkeypatch)
    rv = _Reviewer(monkeypatch, _cr_must_fix([{"location": "post", "problem": "p", "fix": fix}]))
    out = _cr()
    assert out["ok"] is True and out["verdict"] == "must-fix" and len(rv.calls) == 1, out


def test_critique_a_retry_may_repair_the_fixes_of_a_vague_must_fix(tmp_path, monkeypatch):
    _cr_load(tmp_path, monkeypatch)
    repaired = [dict(CR_VAGUE[0], fix="replace 1234 with 5678")]
    rv = _Reviewer(monkeypatch, _cr_must_fix(CR_VAGUE), _cr_must_fix(repaired))
    out = _cr()
    assert out["ok"] is True and out["verdict"] == "must-fix" and out["findings"] == repaired, out
    assert "Keep the verdict must-fix" in rv.calls[1]["instructions"]
    data = [b["text"] for b in rv.calls[1]["input"] if b["text"].startswith("### your previous must-fix findings")]
    assert len(data) == 1 and "the run id is wrong" in data[0]


@pytest.mark.parametrize("retry", [                                    # turns the verdict / drops the finding
    _cr_approve(), _cr_must_fix([{"location": "post:9", "problem": "another problem", "fix": "replace 1 with 2"}])])
def test_critique_a_retry_never_turns_a_must_fix_or_drops_a_finding(tmp_path, monkeypatch, retry):
    """A vague must-fix followed by an approve must not record the approve."""
    _cr_load(tmp_path, monkeypatch)
    _Reviewer(monkeypatch, _cr_must_fix(CR_VAGUE), retry)
    out = _cr()
    assert out["ok"] is False and out["reason"] == "critique_unusable_fix", out
    assert out["verdict"] == "must-fix" and out["open_findings"] == CR_VAGUE and out["round"] == 1
    from plugins.plugin_storage import plugin_db
    conn = plugin_db(PLUGIN_KEY)
    try:
        verdicts = [r[0] for r in conn.execute("SELECT verdict FROM critique_texts")]
    finally:
        conn.close()
    assert verdicts == []                                                  # no digest at all, no approve
    _Reviewer(monkeypatch, _cr_must_fix())
    assert _cr(text="v2")["round"] == 2                                    # the must-fix counted as a round


def test_critique_an_unusable_reply_twice_records_nothing(tmp_path, monkeypatch):
    manager, _ = _cr_load(tmp_path, monkeypatch)
    bad = {"verdict": "must-fix", "stage": "OUTPUT_REVIEW", "findings": []}
    _Reviewer(monkeypatch, bad, bad)
    out = _cr()
    assert out["ok"] is False and out["reason"] == "critique_invalid_reply", out
    done = _gate(manager, *CR_DONE)
    assert _act(done) == "block" and "critique" in _msg(done)


def test_critique_a_second_overlapping_critique_waits_for_the_first(tmp_path, monkeypatch):
    """One critique per session and stage at a time; an abandoned claim expires."""
    _, st = _cr_load(tmp_path, monkeypatch)
    rv = _Reviewer(monkeypatch, _cr_must_fix())
    old = st.claim_critique("sess-1", "OUTPUT_REVIEW", 600)                # another call holds it
    assert old
    out = _cr()
    assert out["ok"] is False and out["reason"] == "critique_in_progress" and not rv.calls, out
    assert _cr(session_id="sess-2")["round"] == 1                          # other sessions are free
    import time as _time
    later = _time.time() + 3600
    monkeypatch.setattr(st.time, "time", lambda: later)
    assert _cr()["round"] == 1                                             # the stale claim was taken over
    assert st.claim_critique("sess-1", "OUTPUT_REVIEW", 600)               # and released after the answer


def test_critique_an_expired_holder_can_neither_record_nor_release_its_successor(tmp_path, monkeypatch):
    """The claim is a token; a holder whose claim was taken over cannot write or release."""
    _, st = _cr_load(tmp_path, monkeypatch)
    _Reviewer(monkeypatch, _cr_approve())
    _cr()                                                                  # creates the store tables
    import time as _time
    old = st.claim_critique("sess-1", "OUTPUT_REVIEW", 600)
    later = _time.time() + 3600
    monkeypatch.setattr(st.time, "time", lambda: later)
    new = st.claim_critique("sess-1", "OUTPUT_REVIEW", 600)                # takes over the stale claim
    assert old and new and old != new
    with pytest.raises(st.ClaimLost):
        st.record_critique("sess-1", "OUTPUT_REVIEW", "approve", ["the post"], findings=[], claim=old)
    st.release_critique("sess-1", "OUTPUT_REVIEW", old)                    # a no-op for the new claim
    assert st.claim_critique("sess-1", "OUTPUT_REVIEW", 600) is None       # the successor still holds it
    st.record_critique("sess-1", "OUTPUT_REVIEW", "approve", ["the post"], findings=[], claim=new)


def test_critique_a_later_round_sees_its_previous_findings_as_data(tmp_path, monkeypatch):
    _cr_load(tmp_path, monkeypatch)
    rv = _Reviewer(monkeypatch, _cr_must_fix(), _cr_approve())
    assert _cr()["round"] == 1
    assert _cr(text="the fixed post")["verdict"] == "approve"
    second = rv.calls[1]
    assert "Round 2 of at most 3" in second["instructions"]
    data = [b["text"] for b in second["input"] if b["text"].startswith("### previous must-fix findings (data)")]
    assert len(data) == 1 and "5678" in data[0]
    assert not any("previous must-fix" in b["text"] for b in rv.calls[0]["input"])


def test_critique_the_fourth_round_is_refused_with_the_open_findings(tmp_path, monkeypatch):
    _cr_load(tmp_path, monkeypatch)
    rv = _Reviewer(monkeypatch, _cr_must_fix())
    first, second, third = _cr(), _cr(text="v2"), _cr(text="v3")
    assert [r["round"] for r in (first, second, third)] == [1, 2, 3]
    assert "round_cap_reached" not in second and third["round_cap_reached"] is True
    assert "owner's DM" in third["next"] and "Do not post this draft to a channel or a thread" in third["next"]
    fourth = _cr(text="v4")
    assert fourth["ok"] is False and fourth["reason"] == "critique_round_cap", fourth
    assert fourth["open_findings"] == CR_GOOD
    assert len(rv.calls) == 3                       # the capped round never reached the reviewer


def test_critique_an_approve_ends_the_draft_so_the_next_draft_has_its_own_rounds(tmp_path, monkeypatch):
    _cr_load(tmp_path, monkeypatch)
    _Reviewer(monkeypatch, _cr_must_fix(), _cr_must_fix(), _cr_approve(), _cr_must_fix())
    assert [_cr(text=f"v{i}").get("verdict") for i in range(3)] == ["must-fix", "must-fix", "approve"]
    assert [_cr(text=f"w{i}")["round"] for i in range(3)] == [1, 2, 3]
    assert _cr(text="w4")["reason"] == "critique_round_cap"


def test_critique_rounds_count_per_session_and_stage(tmp_path, monkeypatch):
    _cr_load(tmp_path, monkeypatch)
    _Reviewer(monkeypatch, _cr_must_fix())
    for i in range(3):
        _cr(text=f"v{i}")
    assert _cr(session_id="sess-2")["round"] == 1                         # another session: its own rounds
    _Reviewer(monkeypatch, _cr_must_fix(stage="PLAN_REVIEW"))
    assert _cr(stage="PLAN_REVIEW")["round"] == 1                          # another stage: its own rounds


def test_critique_a_capped_session_posts_only_to_a_dm(tmp_path, monkeypatch):
    manager, _ = _cr_load(tmp_path, monkeypatch)
    _Reviewer(monkeypatch, _cr_must_fix())
    for i in range(2):
        _cr(text=f"v{i}")
    for args in (CR_CHANNEL, CR_THREAD, CR_DM):                            # 2 rounds: not capped yet
        assert "critique round cap" not in _msg(_gate(manager, "fleet_slack_post", args))
    _cr(text="v2")
    for args in (CR_CHANNEL, CR_THREAD):
        refused = _gate(manager, "fleet_slack_post", args)
        assert _act(refused) == "block" and "critique round cap" in _msg(refused), args
    for args in (CR_DM, CR_DM_ID):
        assert "critique round cap" not in _msg(_gate(manager, "fleet_slack_post", args)), args
    dm_thread = _gate(manager, "fleet_slack_post", {**CR_DM_ID, "thread_ts": "1765400000.000100"})
    assert _act(dm_thread) == "block" and "critique round cap" in _msg(dm_thread)
    blank = _gate(manager, "fleet_slack_post", {"text": "no target"})        # unreadable target: not a DM
    assert _act(blank) == "block" and "critique round cap" in _msg(blank)
    sent = _gate(manager, "send_message", {"action": "send", "target": "slack:C0123456789", "message": "x"})
    assert _act(sent) == "block" and "critique round cap" in _msg(sent)
    # another session is not capped
    assert "critique round cap" not in _msg(_gate(manager, "fleet_slack_post", CR_CHANNEL, session_id="sess-9"))


def test_critique_old_rounds_fall_out_of_the_window(tmp_path, monkeypatch):
    _, st = _cr_load(tmp_path, monkeypatch)
    _Reviewer(monkeypatch, _cr_must_fix())
    for i in range(3):
        _cr(text=f"v{i}")
    assert _cr(text="v3")["reason"] == "critique_round_cap"
    import time as _time
    later = _time.time() + 25 * 3600
    monkeypatch.setattr(st.time, "time", lambda: later)
    assert _cr(text="v4")["round"] == 1


def test_critique_the_round_cap_is_a_setting(tmp_path, monkeypatch):
    _cr_load(tmp_path, monkeypatch, critique_max_rounds=2)
    _Reviewer(monkeypatch, _cr_must_fix())
    assert _cr()["round"] == 1
    assert _cr(text="v2")["round_cap_reached"] is True
    assert _cr(text="v3")["reason"] == "critique_round_cap"


# CRITIQUE DRAFTS: one session may critique several drafts in one stage (a triage's top post, its thread replies, its
# DM text). Each draft is known by its artifacts' names; its own must-fix rounds count on their own and an approve of
# ANOTHER draft does not end them. The stage count of before stays, so nothing here lets a draft through that the
# stage count stopped.
CR_A = [{"location": "top:1", "problem": "the date is wrong", "fix": "replace 12-15 with 12-16"}]
CR_B = [{"location": "reply:3", "problem": "the pipeline id is wrong", "fix": "replace 4401 with 4402"}]


def _crd(name, text, session_id="sess-1", stage="OUTPUT_REVIEW"):
    return json.loads(registry.dispatch("codex_critique", {"stage": stage, "task": "card",
                                                           "artifacts": [{"name": name, "content": text}]},
                                        session_id=session_id))


def _previous(call):
    return [b["text"] for b in call["input"] if b["text"].startswith("### previous must-fix findings (data)")]


def _stage_latest(call):
    return [b["text"] for b in call["input"] if b["text"].startswith("### latest stage must-fix findings (data)")]


def test_critique_an_approve_of_another_draft_does_not_end_a_drafts_rounds(tmp_path, monkeypatch):
    """A run that critiqued three drafts: the nightly reply got 3 must-fix rounds, approves of the two other drafts
    came in between, and a 4th critique of the reply could still run (and its approve opened the channel). The 4th is
    refused now."""
    manager, _ = _cr_load(tmp_path, monkeypatch)
    rv = _Reviewer(monkeypatch, _cr_must_fix(CR_A), _cr_must_fix(CR_B), _cr_approve(), _cr_approve(),
                   _cr_must_fix(CR_B), _cr_must_fix(CR_B), _cr_approve())
    assert _crd("channel-top-post.md", "top v1")["verdict"] == "must-fix"
    assert _crd("thread-reply-nightly.md", "nightly v1")["verdict"] == "must-fix"
    assert _crd("thread-reply-showstoppers.md", "stoppers v1")["verdict"] == "approve"
    assert _crd("channel-top-post.md", "top v2")["verdict"] == "approve"
    assert _crd("thread-reply-nightly.md", "nightly v2")["verdict"] == "must-fix"
    third = _crd("thread-reply-nightly.md", "nightly v3")
    assert third["verdict"] == "must-fix" and third["round"] == 3 and third["round_cap_reached"] is True, third
    fourth = _crd("thread-reply-nightly.md", "nightly v4")
    assert fourth["ok"] is False and fourth["reason"] == "critique_round_cap", fourth
    assert fourth["open_findings"] == CR_B                       # the draft's own findings, not another draft's
    assert len(rv.calls) == 6                                    # the capped round never reached the reviewer
    for args in (CR_CHANNEL, CR_THREAD):                         # the session posts only to a DM now
        refused = _gate(manager, "fleet_slack_post", args)
        assert _act(refused) == "block" and "critique round cap" in _msg(refused), args
    for args in (CR_DM, CR_DM_ID):
        assert "critique round cap" not in _msg(_gate(manager, "fleet_slack_post", args)), args


def test_critique_a_capped_draft_keeps_the_session_out_of_channels_after_another_approve(tmp_path, monkeypatch):
    manager, _ = _cr_load(tmp_path, monkeypatch)
    rv = _Reviewer(monkeypatch, _cr_must_fix(CR_B), _cr_must_fix(CR_B), _cr_approve(), _cr_must_fix(CR_B),
                   _cr_approve(), _cr_approve())
    _crd("reply.md", "reply v1")
    _crd("reply.md", "reply v2")
    assert _crd("other.md", "other v1")["verdict"] == "approve"             # ends the stage count, as before
    assert _crd("reply.md", "reply v3")["round_cap_reached"] is True        # the reply's own third round
    assert _crd("last.md", "last v1")["verdict"] == "approve"               # ends the stage count again
    assert _crd("reply.md", "reply v4")["reason"] == "critique_round_cap" and len(rv.calls) == 5
    for args in (CR_CHANNEL, CR_THREAD):                                     # the capped reply stays out
        refused = _gate(manager, "fleet_slack_post", args)
        assert _act(refused) == "block" and "critique round cap" in _msg(refused), args
    assert "critique round cap" not in _msg(_gate(manager, "fleet_slack_post", CR_DM))
    assert "critique round cap" not in _msg(_gate(manager, "fleet_slack_post", CR_CHANNEL, session_id="sess-9"))


def test_critique_a_draft_is_shown_only_its_own_previous_findings(tmp_path, monkeypatch):
    _cr_load(tmp_path, monkeypatch)
    rv = _Reviewer(monkeypatch, _cr_must_fix(CR_B), _cr_must_fix(CR_A), _cr_approve())
    _crd("reply.md", "reply v1")                                  # B: must-fix
    _crd("top.md", "top v1")                                      # A: its first round, after B's must-fix
    assert not _previous(rv.calls[1]) and "Round " not in rv.calls[1]["instructions"]   # B's findings are not A's
    latest = _stage_latest(rv.calls[1])                           # what the old prompt showed, as checkable data
    assert len(latest) == 1 and "4402" in latest[0] and "still applies" in rv.calls[1]["instructions"]
    assert "including an omission" in rv.calls[1]["instructions"]   # a missing required part still counts (codex r3)
    assert "not in this submission" not in rv.calls[1]["instructions"]
    _crd("reply.md", "reply v2")                                  # B again: its own findings, not A's newer ones
    data = _previous(rv.calls[2])
    assert len(data) == 1 and "4402" in data[0] and "12-16" not in data[0]
    assert "Round 3 of at most 3" in rv.calls[2]["instructions"]  # the stage count of before sets the round
    latest = _stage_latest(rv.calls[2])                           # A's newer findings: checked, not B's round
    assert len(latest) == 1 and "12-16" in latest[0] and "4402" not in latest[0]


def test_critique_an_approve_of_another_draft_never_narrows_a_review(tmp_path, monkeypatch):
    """The previous-round block narrows what a later round may raise. Before, an approve of another draft ended the
    stage's rounds, so the next critique of a draft was a full review; it still is (codex r1)."""
    _cr_load(tmp_path, monkeypatch)
    rv = _Reviewer(monkeypatch, _cr_must_fix(CR_A), _cr_approve(), _cr_must_fix(CR_A))
    _crd("top.md", "top v1")
    _crd("reply.md", "reply v1")                                  # another draft approves
    out = _crd("top.md", "top v2")
    assert not _previous(rv.calls[2]) and "Round " not in rv.calls[2]["instructions"]
    assert out["round"] == 2                                      # the draft's own count still holds


def test_critique_the_cap_text_names_what_is_capped(tmp_path, monkeypatch):
    _cr_load(tmp_path, monkeypatch)
    _Reviewer(monkeypatch, _cr_must_fix(CR_B), _cr_must_fix(CR_B), _cr_approve(), _cr_must_fix(CR_B))
    _crd("reply.md", "reply v1")
    _crd("reply.md", "reply v2")
    _crd("other.md", "other v1")                                  # ends the stage count
    third = _crd("reply.md", "reply v3")                          # only the draft is capped
    assert third["round_cap_reached"] is True and "round for this draft" in third["next"], third
    assert "owner's DM" in third["next"] and "Do not post this draft to a channel or a thread" in third["next"]
    refused = _crd("reply.md", "reply v4")
    assert refused["reason"] == "critique_round_cap" and "round for this draft" in refused["error"], refused
    _Reviewer(monkeypatch, _cr_must_fix())
    assert _crd("fresh.md", "fresh v1")["round"] == 2              # another draft may still be critiqued
    stage_capped = _crd("a.md", "a v1")                            # the stage's third must-fix since its approve
    assert stage_capped["round_cap_reached"] is True and "round in this session" in stage_capped["next"]
    assert "round in this session" in _crd("b.md", "b v1")["error"]


def test_critique_capped_equals_the_counts_of_every_stage_and_draft(tmp_path, monkeypatch):
    """critique_capped reads once; it says what critique_rounds says for every stage and every draft."""
    import random

    _, st = _cr_load(tmp_path, monkeypatch)
    rng = random.Random(1219)
    for case in range(60):
        sid = f"prop-{case}"
        seen = set()
        for _ in range(rng.randint(0, 9)):
            stage, draft = rng.choice(["OUTPUT_REVIEW", "PLAN_REVIEW"]), rng.choice(["d1", "d2", "d3", None])
            st.record_critique(sid, stage, rng.choice(["must-fix", "must-fix", "approve"]), ["x"], findings=[],
                               draft=draft)
            seen.add((stage, draft))
        for cap in (1, 2, 3):
            want = any(st.critique_rounds(sid, stage, 3600)[0] >= cap for stage, _ in seen) or any(
                st.critique_rounds(sid, stage, 3600, draft)[0] >= cap for stage, draft in seen if draft is not None)
            assert st.critique_capped(sid, cap, 3600) is want, (case, cap)


def test_critique_the_stage_count_still_caps_several_drafts(tmp_path, monkeypatch):
    """Tighten only: three drafts with one must-fix each, no approve between, still cap the stage as before."""
    manager, _ = _cr_load(tmp_path, monkeypatch)
    rv = _Reviewer(monkeypatch, _cr_must_fix())
    assert [_crd(n, "v1")["round"] for n in ("a.md", "b.md", "c.md")] == [1, 2, 3]
    out = _crd("d.md", "v1")
    assert out["ok"] is False and out["reason"] == "critique_round_cap" and len(rv.calls) == 3, out
    assert out["open_findings"] == [] and "with the open findings" not in out["error"]   # d.md has none of its own
    assert out["latest_stage_findings"] == CR_GOOD and "latest_stage_findings" in out["error"]   # kept for the DM
    assert "round in this session" in out["error"]
    refused = _gate(manager, "fleet_slack_post", CR_CHANNEL)
    assert _act(refused) == "block" and "critique round cap" in _msg(refused)


def test_critique_drafts_count_per_session_and_stage(tmp_path, monkeypatch):
    _cr_load(tmp_path, monkeypatch)
    _Reviewer(monkeypatch, _cr_must_fix())
    for i in range(3):
        _crd("reply.md", f"v{i}")
    assert _crd("reply.md", "v9", session_id="sess-2")["round"] == 1         # another session: its own rounds
    _Reviewer(monkeypatch, _cr_must_fix(stage="PLAN_REVIEW"))
    assert _crd("reply.md", "v9", stage="PLAN_REVIEW")["round"] == 1          # another stage: its own rounds


def test_critique_a_store_from_before_drafts_is_migrated(tmp_path, monkeypatch):
    """A store whose critique_rounds has no draft column gets it; the old rows count for their stage only."""
    import time as _time
    from plugins.plugin_storage import plugin_db

    _, st = _cr_load(tmp_path, monkeypatch)
    st.record_mutation("sess-0")                             # the store and its other tables exist
    conn = plugin_db(PLUGIN_KEY)
    try:
        conn.execute("DROP TABLE IF EXISTS critique_rounds")
        conn.execute("CREATE TABLE critique_rounds (event_id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, "
                     "stage TEXT NOT NULL, verdict TEXT NOT NULL, findings TEXT NOT NULL, created_at REAL NOT NULL)")
        for _ in range(2):                                   # two must-fix rounds, recorded as the old code did
            event = conn.execute("INSERT INTO events (session_id, kind, stage) VALUES ('sess-1', 'critique', "
                                 "'OUTPUT_REVIEW')").lastrowid
            conn.execute("INSERT INTO critique_rounds VALUES (?, 'sess-1', 'OUTPUT_REVIEW', 'must-fix', ?, ?)",
                         (event, json.dumps(CR_A), _time.time()))
        conn.commit()
    finally:
        conn.close()
    assert st.critique_rounds("sess-1", "OUTPUT_REVIEW", 3600) == (2, CR_A)
    assert st.critique_rounds("sess-1", "OUTPUT_REVIEW", 3600, draft="x") == (0, [])
    rv = _Reviewer(monkeypatch, _cr_must_fix(CR_B))
    out = _crd("reply.md", "reply v1")
    assert out["round"] == 3 and out["round_cap_reached"] is True, out        # the stage count of before holds
    assert not _previous(rv.calls[0])
    assert _crd("reply.md", "reply v2")["reason"] == "critique_round_cap"
    conn = plugin_db(PLUGIN_KEY)
    try:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(critique_rounds)")]
        drafts = [row[0] for row in conn.execute("SELECT draft FROM critique_rounds ORDER BY event_id")]
    finally:
        conn.close()
    assert cols[-1] == "draft" and drafts[:2] == [None, None] and drafts[2] and len(drafts) == 3


def test_critique_the_draft_key_is_the_set_of_artifact_names(tmp_path, monkeypatch):
    manager, _ = _cr_load(tmp_path, monkeypatch)
    key = _loaded(manager).module._draft_key
    two = [{"name": "b.md", "content": "x"}, {"name": "a.md", "content": "y"}]
    assert key(two) == key(list(reversed(two))) == key(two + [{"name": "a.md", "content": "z"}])
    assert key(two) != key(two[:1])
    assert key([{"name": "a.md", "content": "1"}]) == key([{"name": "a.md", "content": "2"}])
    assert key([{"name": "draft\ud800.md", "content": "x"}]) != key(two)          # a lone surrogate encodes too
    assert key([{"name": "draft\U0001f600.md", "content": "x"}]) != key([{"name": "draft\ud83d\ude00.md",
                                                                          "content": "x"}])   # two names, two keys
    rv = _Reviewer(monkeypatch, _cr_must_fix())
    assert _crd("draft\ud800.md", "x")["round"] == 1 and len(rv.calls) == 1


# CRITIQUE RUN LIMIT (owner rule, AD-06): at most 9 must-fix rounds per run (3 drafts x the round cap of 3), over
# every stage and draft of the session; an approve ends none of them. At the limit the tool runs no further round of
# any stage or draft (the reviewer is never called), its reply carries the hand-off for the owner's DM (the last
# draft and the open findings), and the run is stopped: the gate lets only a top-level Slack DM out.
CR_F1 = [{"location": "top:1", "problem": "the date is wrong", "fix": "replace 12-15 with 12-16"}]
CR_F2 = [{"location": "reply:2", "problem": "the job name is wrong", "fix": "replace build-linux with test-linux"}]
CR_F3 = [{"location": "dm:4", "problem": "the pipeline id is wrong", "fix": "replace 4401 with 4402"},
         {"location": "dm:6", "problem": "the owner is not named", "fix": "insert `owner: the nightly lead` after "
                                                                          "`Status:`"}]
# Three drafts with three must-fix rounds each; approves of other drafts come between them (as in a daily triage),
# so neither the stage count nor a draft's own count stops any of the nine.
CR_RUN = [("top.md", "top v1", CR_F1), ("top.md", "top v2", CR_F1), ("o1.md", "o1", None),
          ("top.md", "top v3", CR_F1), ("o2.md", "o2", None),
          ("reply.md", "reply v1", CR_F2), ("reply.md", "reply v2", CR_F2), ("o3.md", "o3", None),
          ("reply.md", "reply v3", CR_F2), ("o4.md", "o4", None),
          ("dm.md", "dm v1", CR_F3), ("dm.md", "dm v2", CR_F3), ("o5.md", "o5", None),
          ("dm.md", "dm v3: the last draft", CR_F3)]
CR_STOPPED = "critique run limit"


def _cr_run(monkeypatch, steps=CR_RUN, session_id="sess-1"):
    """Critique ``steps`` in one session; the stubbed reviewer answers each with its findings (None: approve)."""
    rv = _Reviewer(monkeypatch, *[_cr_must_fix(f) if f else _cr_approve() for _n, _t, f in steps])
    return rv, [_crd(name, text, session_id=session_id) for name, text, _f in steps]


def _cr_many(n, name="draft.md", stage="OUTPUT_REVIEW", session_id="sess-1"):
    return [_crd(name, f"v{i}", session_id=session_id, stage=stage) for i in range(n)]


def _run_probe_calls():
    """Every kind of call a stopped run must not make (tool, args), and the ones it still may."""
    refused = [("fleet_slack_post", CR_CHANNEL), ("fleet_slack_post", CR_THREAD),
               ("fleet_slack_post", {**CR_DM_ID, "thread_ts": "1765400000.000100"}),
               ("send_message", {"action": "send", "target": "slack:C0123456789", "message": "x"}),
               CR_DONE, ("kanban_create", {"title": "a new card", "body": "more drafting"}),
               ("message_agent", {"message": "please draft the reply"}),
               ("delegate_task", {"goal": "draft another reply"}),
               ("terminal", {"command": "git push origin HEAD:refs/heads/fix"})]
    allowed = [("fleet_slack_post", CR_DM), ("fleet_slack_post", CR_DM_ID),
               ("kanban_block", {"task_id": "t1", "reason": "critique run limit: open findings in the owner's DM"}),
               ("read_file", {"path": "/tmp/x"})]
    return refused, allowed


def test_critique_run_limit_the_tenth_must_fix_round_never_starts(tmp_path, monkeypatch):
    _, st = _cr_load(tmp_path, monkeypatch)
    rv, replies = _cr_run(monkeypatch)
    must_fix = [r for r in replies if r["verdict"] == "must-fix"]
    assert len(must_fix) == 9 and len(rv.calls) == 14
    assert [r["round"] for r in must_fix] == [1, 2, 3] * 3                 # each draft's own count, as before
    assert not any("run_cap_reached" in r for r in replies[:-1])
    assert replies[-1]["run_cap_reached"] is True and replies[-1]["run_rounds"] == 9
    # a 10th round of the same draft, of a fresh draft and of another stage: none reaches the reviewer
    stage_n, _sf, own_n, _of = st.critique_round_counts("sess-1", "OUTPUT_REVIEW", 3600, "x")
    assert stage_n < 3 and own_n == 0                                      # the round caps alone would let it run
    tenth = [_crd("dm.md", "dm v4"), _crd("fresh.md", "fresh v1"), _crd("plan.md", "plan v1", stage="PLAN_REVIEW")]
    for out in tenth:
        assert out["ok"] is False and out["reason"] == "critique_run_cap", out
        assert out["run_cap_reached"] is True and out["run_rounds"] == 9
    assert len(rv.calls) == 14                                             # the 10th round never started
    assert st.critique_run_rounds("sess-1", 3600) == 9                     # and recorded nothing
    assert _crd("other.md", "v1", session_id="sess-2")["verdict"] == "must-fix"   # another run: its own limit


def test_critique_run_limit_hands_off_the_last_draft_and_the_open_findings(tmp_path, monkeypatch):
    manager, _ = _cr_load(tmp_path, monkeypatch)
    _rv, replies = _cr_run(monkeypatch)
    ninth = replies[-1]
    assert ninth["verdict"] == "must-fix" and ninth["open_findings"] == CR_F3
    hand = ninth["handoff_text"]
    assert "dm v3: the last draft" in hand and "### dm.md" in hand        # the last draft
    for f in CR_F3:                                                        # every open finding, with its fix
        assert f"- {f['location']}: {f['problem']} Fix: {f['fix']}" in hand
    assert "top v" not in hand and "reply v" not in hand                   # only the last draft
    nxt = ninth["next"]
    assert "owner's DM" in nxt and "handoff_text" in nxt and "Stop" in nxt and "kanban_block" in nxt
    for retry in (_crd("dm.md", "dm v4: revised after the limit"),          # a retry gets the same hand-off:
                  _crd("plan.md", "unreviewed", stage="PLAN_REVIEW"),      # the reviewed last draft, never its
                  json.loads(registry.dispatch("codex_critique", {"stage": "OUTPUT_REVIEW", "artifacts": []},
                                               session_id="sess-1"))):     # own unreviewed text (codex r1)
        assert retry["reason"] == "critique_run_cap" and retry["open_findings"] == CR_F3, retry
        assert retry["handoff_text"] == hand
        assert "owner's DM" in retry["error"] and "no further round in this run" in retry["error"]
    assert "revised after the limit" not in hand and "unreviewed" not in hand
    for args in (CR_DM, CR_DM_ID):                                         # the owner-DM path stays open
        sent = _gate(manager, "fleet_slack_post", {**args, "text": hand[:3000]})
        assert _act(sent) != "block", (args, sent)


def test_critique_run_limit_the_hand_off_carries_the_whole_draft(tmp_path, monkeypatch):
    """Every artifact of the last draft, in full (an open finding may point at its end: codex r1)."""
    _cr_load(tmp_path, monkeypatch, critique_max_run_rounds=1)
    _Reviewer(monkeypatch, _cr_must_fix(CR_F1))
    draft = [{"name": "a.md", "content": "x" * 9000}, {"name": "b\ud800.md", "content": "y" * 5000 + " end"}]
    out = json.loads(registry.dispatch("codex_critique", {"stage": "OUTPUT_REVIEW", "task": "card",
                                                          "artifacts": draft}, session_id="sess-1"))
    hand = out["handoff_text"]
    assert out["run_cap_reached"] is True and out["run_rounds"] == 1
    assert "### a.md\n" + "x" * 9000 in hand and "### b\\ud800.md\n" + "y" * 5000 + " end" in hand
    assert CR_F1[0]["fix"] in hand and hand.encode("utf-8")              # a lone surrogate is shown escaped (r2)
    assert _crd("c.md", "c")["handoff_text"] == hand                       # the stored draft, the same text


def test_critique_run_limit_an_unusable_last_round_says_stop(tmp_path, monkeypatch):
    """The round that reaches the limit gave no concrete fix twice: its error says hand off and stop, not critique
    again (codex r2)."""
    _cr_load(tmp_path, monkeypatch, critique_max_run_rounds=1)
    _Reviewer(monkeypatch, _cr_must_fix(CR_VAGUE))
    out = _cr()
    assert out["reason"] == "critique_unusable_fix" and out["run_cap_reached"] is True, out
    assert "critique again" not in out["error"] and out["error"].endswith(out["next"])
    assert "owner's DM" in out["error"] and out["open_findings"] == CR_VAGUE and "clarify" in out["handoff_text"]


def test_critique_run_limit_a_round_from_before_the_limit_has_no_draft_text(tmp_path, monkeypatch):
    """A must-fix round recorded without its draft (before the run limit existed) still counts; the hand-off says
    the text is unavailable and keeps the findings."""
    _, st = _cr_load(tmp_path, monkeypatch, critique_max_run_rounds=1)
    st.record_critique("sess-1", "OUTPUT_REVIEW", "must-fix", ["old"], findings=CR_F1, draft="d")
    rv = _Reviewer(monkeypatch, _cr_must_fix())
    out = _crd("new.md", "new")
    assert out["reason"] == "critique_run_cap" and not rv.calls, out
    assert "Last draft text unavailable for this recorded round." in out["handoff_text"]
    assert CR_F1[0]["fix"] in out["handoff_text"] and out["open_findings"] == CR_F1


def test_critique_run_limit_stops_the_run(tmp_path, monkeypatch):
    manager, _ = _cr_load(tmp_path, monkeypatch)
    _cr_run(monkeypatch)
    refused, allowed = _run_probe_calls()
    for tool, args in refused:
        out = _gate(manager, tool, args)
        assert _act(out) == "block" and CR_STOPPED in _msg(out), (tool, args, out)
    for tool, args in allowed:
        assert CR_STOPPED not in _msg(_gate(manager, tool, args)), (tool, args)
    for tool, args in refused:                                             # another run is not stopped
        assert CR_STOPPED not in _msg(_gate(manager, tool, args, session_id="sess-9")), (tool, args)


def test_critique_run_limit_a_stopped_run_schedules_no_job(tmp_path, monkeypatch):
    """The orchestrator (the one role with the scheduled-job tool): a stopped run creates, changes, resumes or runs no
    job (it would post later, from another run); it may still list, pause or remove one."""
    manager, _ = _cr_load(tmp_path, monkeypatch, profile="orch")
    _cr_run(monkeypatch)
    for action in ("create", "update", "resume", "run", "run_now", "frobnicate", ""):
        args = {"action": action, "job_id": "j1", "prompt": "draft it again", "schedule": "1h"}
        out = _gate(manager, "cronjob_manage", args)
        assert _act(out) == "block" and CR_STOPPED in _msg(out), (action, out)
        assert CR_STOPPED not in _msg(_gate(manager, "cronjob_manage", args, session_id="sess-9")), action
    for action in ("list", "pause", "remove"):
        assert CR_STOPPED not in _msg(_gate(manager, "cronjob_manage", {"action": action, "job_id": "j1"})), action


def test_critique_runs_under_the_limit_are_unchanged(tmp_path, monkeypatch):
    """Eight must-fix rounds: every round runs, no reply carries a run key, and nothing is refused for the run."""
    manager, _ = _cr_load(tmp_path, monkeypatch)
    rv, replies = _cr_run(monkeypatch, CR_RUN[:-1])
    assert sum(r["verdict"] == "must-fix" for r in replies) == 8 and len(rv.calls) == 13
    before = {"ok", "session_id", "stage", "verdict", "findings", "round", "round_cap_reached", "next"}
    assert all(set(r) <= before for r in replies), replies
    refused, allowed = _run_probe_calls()
    for tool, args in refused + allowed:
        assert CR_STOPPED not in _msg(_gate(manager, tool, args)), (tool, args)
    rv = _Reviewer(monkeypatch, _cr_must_fix(CR_F3))
    ninth = _crd("dm.md", "dm v3")                                         # the 9th round still runs
    assert ninth["verdict"] == "must-fix" and len(rv.calls) == 1 and ninth["run_cap_reached"] is True


def test_critique_run_limit_an_approve_ends_none_of_the_rounds(tmp_path, monkeypatch):
    _cr_load(tmp_path, monkeypatch, critique_max_rounds=10)
    rv = _Reviewer(monkeypatch, *([_cr_must_fix()] * 8 + [_cr_approve(), _cr_must_fix()]))
    _cr_many(8)
    assert _crd("draft.md", "approved")["verdict"] == "approve"            # ends the draft's rounds, not the run's
    assert _crd("draft.md", "v9")["run_cap_reached"] is True
    assert _crd("draft.md", "v10")["reason"] == "critique_run_cap" and len(rv.calls) == 10


@pytest.mark.parametrize("value", [None, 0, -1, 10, 100, "nine", "", True, 1.5, "inf", [9]], ids=repr)
def test_critique_run_limit_a_bad_setting_is_nine(tmp_path, monkeypatch, value):
    """critique_max_run_rounds fails closed: a missing, malformed or out-of-range value is 9, never more."""
    _cr_load(tmp_path, monkeypatch, critique_max_rounds=10, critique_max_run_rounds=value)
    rv = _Reviewer(monkeypatch, _cr_must_fix())
    rounds = _cr_many(9)
    assert [r["round"] for r in rounds] == list(range(1, 10)) and rounds[-1]["run_cap_reached"] is True
    assert _crd("draft.md", "v9")["reason"] == "critique_run_cap" and len(rv.calls) == 9


def test_critique_run_limit_is_a_setting(tmp_path, monkeypatch):
    manager, _ = _cr_load(tmp_path, monkeypatch, critique_max_run_rounds=4)
    _Reviewer(monkeypatch, _cr_must_fix())
    _cr_many(2)
    rv = _Reviewer(monkeypatch, _cr_must_fix(stage="PLAN_REVIEW"))
    assert _cr_many(2, stage="PLAN_REVIEW")[-1]["run_cap_reached"] is True   # every stage counts toward the run
    assert _crd("x.md", "x", stage="CODE_REVIEW")["reason"] == "critique_run_cap" and len(rv.calls) == 2
    refused = _gate(manager, "fleet_slack_post", CR_CHANNEL)
    assert _act(refused) == "block" and "the limit is 4" in _msg(refused)


def test_critique_run_limit_counts_critiques_still_running(tmp_path, monkeypatch):
    """Overlapping critiques of different stages cannot pass the run limit together: each running critique may
    still come back must-fix, so it holds a place under the limit until it is recorded or released."""
    _, st = _cr_load(tmp_path, monkeypatch, critique_max_rounds=10)
    rv = _Reviewer(monkeypatch, _cr_must_fix())
    _cr_many(7)
    plan = st.claim_critique_in_run("sess-1", "PLAN_REVIEW", 600, 9, 3600)     # 7 done + 0 running < 9
    code = st.claim_critique_in_run("sess-1", "CODE_REVIEW", 600, 9, 3600)     # 7 + 1 < 9
    assert plan and code
    out = _crd("draft.md", "v7")                                           # 7 + 2 running: no room
    assert out["reason"] == "critique_in_progress" and len(rv.calls) == 7, out
    st.release_critique("sess-1", "CODE_REVIEW", code)
    assert _crd("draft.md", "v7")["round"] == 8                            # 7 + 1 running < 9: runs
    assert _crd("draft.md", "v8")["reason"] == "critique_in_progress"      # 8 + 1 running: no room
    st.record_critique("sess-1", "PLAN_REVIEW", "must-fix", ["plan"], findings=CR_F1, claim=plan)   # the 9th
    st.release_critique("sess-1", "PLAN_REVIEW", plan)
    out = _crd("draft.md", "v8")
    assert out["reason"] == "critique_run_cap" and out["open_findings"] == CR_F1 and len(rv.calls) == 8, out


def test_critique_run_limit_exactly_one_overlapping_round_hands_off(tmp_path, monkeypatch):
    """Two critiques of different stages overlap at 7 rounds: the count comes from each round's own write, so only
    the 9th sees the limit (codex r1); and a recorded round gives its place under the limit back at once."""
    _, st = _cr_load(tmp_path, monkeypatch, critique_max_rounds=10)
    _Reviewer(monkeypatch, _cr_must_fix())
    _cr_many(7)
    a = st.claim_critique_in_run("sess-1", "PLAN_REVIEW", 600, 9, 3600)
    b = st.claim_critique_in_run("sess-1", "CODE_REVIEW", 600, 9, 3600)
    assert a and b and st.claim_critique_in_run("sess-1", "X_REVIEW", 600, 9, 3600) is None   # 7 + 2 running
    assert st.record_critique("sess-1", "PLAN_REVIEW", "must-fix", ["p"], findings=CR_F1, claim=a,
                              artifacts=[{"name": "p", "content": "p"}], run_window_s=3600) == 8
    assert st.record_critique("sess-1", "CODE_REVIEW", "must-fix", ["c"], findings=CR_F2, claim=b,
                              artifacts=[{"name": "c", "content": "c"}], run_window_s=3600) == 9
    assert st.claim_critique("sess-1", "PLAN_REVIEW", 600)                 # the recorded rounds left their claims
    n, findings, draft = st.critique_run_handoff("sess-1", 3600)
    assert (n, findings, draft) == (9, CR_F2, [{"name": "c", "content": "c"}])
    assert st.record_critique("sess-1", "OUTPUT_REVIEW", "approve", ["x"], findings=[], run_window_s=3600) == 9


def test_critique_run_limit_stops_a_gh_pr_write_the_open_gate_allowed(tmp_path, monkeypatch):
    """A run whose OUTPUT_REVIEW approved, then reached the limit in another stage: a `gh pr` write that the
    critique gate lets through is refused for the run (codex r3)."""
    manager, _ = _cr_load(tmp_path, monkeypatch, critique_max_rounds=10)
    _Reviewer(monkeypatch, _cr_approve())
    assert _cr()["verdict"] == "approve"
    _Reviewer(monkeypatch, _cr_must_fix(stage="CODE_REVIEW"))
    assert _cr_many(9, stage="CODE_REVIEW")[-1]["run_cap_reached"] is True
    create = ("terminal", {"command": "gh pr create --title t --body-file body.md"})
    out = _gate(manager, *create)
    assert _act(out) == "block" and CR_STOPPED in _msg(out), out
    assert CR_STOPPED not in _msg(_gate(manager, *create, session_id="sess-9"))


def test_critique_run_limit_a_stalled_claim_keeps_its_place_with_room(tmp_path, monkeypatch):
    """Under the limit a claim of one stage never drops a stalled claim of another, as before; its holder may still
    record (codex r3). Only when stale claims alone keep a claim out are they dropped."""
    _, st = _cr_load(tmp_path, monkeypatch, critique_max_rounds=10)
    _Reviewer(monkeypatch, _cr_must_fix())
    _cr_many(1)
    import time as _time
    t0 = _time.time()
    plan = st.claim_critique_in_run("sess-1", "PLAN_REVIEW", 600, 9, 86400)
    monkeypatch.setattr(st.time, "time", lambda: t0 + 3000)               # the plan claim is stale now
    code = st.claim_critique_in_run("sess-1", "CODE_REVIEW", 600, 9, 86400)   # 1 done + 1 running < 9: room
    assert plan and code
    st.record_critique("sess-1", "PLAN_REVIEW", "approve", ["p"], findings=[], claim=plan)   # not ClaimLost
    st.release_critique("sess-1", "CODE_REVIEW", code)
    _cr_many(6)                                                            # 7 done
    old = st.claim_critique_in_run("sess-1", "PLAN_REVIEW", 600, 9, 86400)
    busy = st.claim_critique_in_run("sess-1", "CODE_REVIEW", 600, 9, 86400)
    assert old and busy                                                    # 7 + 0, then 7 + 1: room
    monkeypatch.setattr(st.time, "time", lambda: t0 + 6000)               # both stale now
    assert st.claim_critique_in_run("sess-1", "X_REVIEW", 600, 9, 86400)   # they alone kept it out: dropped
    with pytest.raises(st.ClaimLost):
        st.record_critique("sess-1", "PLAN_REVIEW", "must-fix", ["p"], findings=CR_F1, claim=old)


def test_critique_run_limit_an_abandoned_claim_holds_no_place(tmp_path, monkeypatch):
    _, st = _cr_load(tmp_path, monkeypatch, critique_max_rounds=10)
    rv = _Reviewer(monkeypatch, _cr_must_fix())
    _cr_many(8)
    dead = st.claim_critique_in_run("sess-1", "PLAN_REVIEW", 600, 9, 3600)
    assert dead and _crd("draft.md", "v8")["reason"] == "critique_in_progress"
    import time as _time
    later = _time.time() + 3000                                            # past the stale time, inside the window
    monkeypatch.setattr(st.time, "time", lambda: later)
    assert _crd("draft.md", "v8")["run_cap_reached"] is True and len(rv.calls) == 9
    with pytest.raises(st.ClaimLost):                                      # the dead holder cannot add a 10th
        st.record_critique("sess-1", "PLAN_REVIEW", "must-fix", ["plan"], findings=CR_F1, claim=dead)
    assert st.critique_run_rounds("sess-1", 3600) == 9


def test_critique_run_limit_old_rounds_fall_out_of_the_window(tmp_path, monkeypatch):
    _, st = _cr_load(tmp_path, monkeypatch)
    _cr_run(monkeypatch)
    assert _crd("fresh.md", "v1")["reason"] == "critique_run_cap"
    import time as _time
    later = _time.time() + 25 * 3600
    monkeypatch.setattr(st.time, "time", lambda: later)
    assert _crd("fresh.md", "v1")["round"] == 1
