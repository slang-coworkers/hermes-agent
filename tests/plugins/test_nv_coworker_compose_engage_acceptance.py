"""Acceptance test for RT-F02 — Router engage modes (mention | mention-sticky |
pattern | always-on) + sender_scope, rendered per profile by nv-coworker-compose.

One ``test_ac_rt_f02_<n>`` per ADR §Acceptance criteria row (AC-1..6); each docstring's
first physical line is ``AC-RT-F02-<n>: `` plus the ADR criterion-column text VERBATIM
(the P5 docstring-to-criterion join key). The plugin is loaded from an isolated
HERMES_HOME with an EMPTY bundled dir through the real
``PluginManager().discover_and_load()`` path (shape: tests/hermes_cli/
test_plugin_api_compat.py:14-52); ``compose()`` is driven and the render asserted through
the real core parser ``gateway.config.PlatformConfig.from_dict`` (the golden value lands
in the exact ``.extra`` dict the resolver reads) plus the real platform resolvers.

Run with the Slack platform extra so the adapter imports resolve:
``uv sync --locked --python 3.11 --extra slack --extra dev`` (CI ``--extra all``). The
platform adapters ``import aiohttp`` at module top; AC-1..5's real-resolver drives are
gated on ``importlib.util.find_spec("aiohttp")`` (they also assert on the always-run
``from_dict`` ``.extra`` values), while AC-6 imports the Slack adapter WITHOUT
``importorskip`` — a missing extra makes AC-6 FAIL (not skip), per the P5 rule that a
skipped criterion is not a PASS.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
import hermes_yaml as yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_KEY = "nv-coworker-compose"
PLUGIN_SRC = REPO_ROOT / "plugins" / PLUGIN_KEY
DOC_PAGE = REPO_ROOT / "apps" / "docs" / "content" / "en" / "user-guide" / "fleet-engage-modes.md"

_PAT = r"\bhermes\b"
_CHAN = "C-on"
_SLACK_ENV = (
    "SLACK_REQUIRE_MENTION", "SLACK_STRICT_MENTION", "SLACK_THREAD_REQUIRE_MENTION",
    "SLACK_FREE_RESPONSE_CHANNELS", "SLACK_ALLOWED_CHANNELS",
    "SLACK_REQUIRE_MENTION_CHANNELS", "SLACK_MENTION_PATTERNS",
)
_DISCORD_ENV = ("DISCORD_REQUIRE_MENTION", "DISCORD_ALLOWED_CHANNELS", "DISCORD_FREE_RESPONSE_CHANNELS")
_TELEGRAM_ENV = ("TELEGRAM_REQUIRE_MENTION", "TELEGRAM_ALLOWED_CHATS", "TELEGRAM_FREE_RESPONSE_CHATS")

# The full capability table's expected PlatformConfig.extra per (platform, mode). The
# scope key (allowed_channels/allowed_chats) is added separately only when sender_scope
# is declared, so it is NOT part of these mode-only golden dicts.
_CAPS_EXPECTED = {
    ("slack", "mention"): {"require_mention": True, "strict_mention": True,
                           "thread_require_mention": True, "mention_patterns": [],
                           "free_response_channels": [], "require_mention_channels": []},
    ("slack", "mention-sticky"): {"require_mention": True, "strict_mention": False,
                                  "thread_require_mention": False, "mention_patterns": [],
                                  "free_response_channels": [], "require_mention_channels": []},
    ("slack", "pattern"): {"require_mention": True, "strict_mention": True,
                           "thread_require_mention": True, "mention_patterns": [_PAT],
                           "free_response_channels": [], "require_mention_channels": []},
    ("slack", "always-on"): {"require_mention": True, "strict_mention": False,
                             "thread_require_mention": False, "mention_patterns": [],
                             "free_response_channels": [_CHAN], "require_mention_channels": []},
    ("discord", "mention"): {"require_mention": True, "thread_require_mention": True,
                             "free_response_channels": []},
    ("discord", "mention-sticky"): {"require_mention": True, "thread_require_mention": False,
                                    "free_response_channels": []},
    ("discord", "always-on"): {"require_mention": True, "thread_require_mention": False,
                               "free_response_channels": [_CHAN]},
    ("telegram", "mention"): {"require_mention": True, "mention_patterns": [],
                              "free_response_chats": [], "free_response_topics": [],
                              "observe_unmentioned_group_messages": False},
    ("telegram", "pattern"): {"require_mention": True, "mention_patterns": [_PAT],
                              "free_response_chats": [], "free_response_topics": [],
                              "observe_unmentioned_group_messages": False},
    ("telegram", "always-on"): {"require_mention": True, "mention_patterns": [],
                                "free_response_chats": [_CHAN], "free_response_topics": [],
                                "observe_unmentioned_group_messages": False},
}
_SCOPE_KEY = {"slack": "allowed_channels", "discord": "allowed_channels", "telegram": "allowed_chats"}


def _engage_for(platform: str, mode: str, sender_scope=None) -> dict:
    block: dict = {"mode": mode}
    if mode == "pattern":
        block["patterns"] = [_PAT]
    if mode == "always-on":
        block["channels"] = [_CHAN]
    if sender_scope is not None:
        block["sender_scope"] = sender_scope
    return {platform: block}


# ── fixture spec + loader ────────────────────────────────────────────────────────
def _write_fixture_spec(spec_dir: Path, spec: dict) -> Path:
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "spines").mkdir(exist_ok=True)
    (spec_dir / "spines" / "base.yaml").write_text(
        yaml.safe_dump({"identity": "Base.", "invariants": ["Be helpful."],
                        "workflows": ["wf"],
                        "config": {"terminal": {"container_persistent": True}}}, sort_keys=False),
        encoding="utf-8")
    wf = spec_dir / "workflows" / "wf"
    wf.mkdir(parents=True, exist_ok=True)
    (wf / "SKILL.md").write_text("# wf\n\nDo the work.\n", encoding="utf-8")
    (spec_dir / "skills").mkdir(exist_ok=True)
    p = spec_dir / "coworker-types.yaml"
    p.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
    return p


def _base_spec() -> dict:
    return {
        "workspace_root": "/data/coworkers",
        "orchestrator_profile": "orchestrator",
        "default_profile": "default",
        "spines": {"base": {"source": "spines/base.yaml"}},
        "types": {"orchestrator": {"extends": ["base"], "config": {}},
                  "worker": {"extends": ["base"], "config": {}}},
        "default_config": {},
    }


def _spec_with_engage(engage: dict, extra_worker_config: dict | None = None) -> dict:
    """Place the same engage block on both coworker types AND the default profile so the
    engage-pseudo-key-removal assertion (AC-1) is exercised on every rendered profile."""
    spec = _base_spec()
    for t in spec["types"].values():
        t["config"]["engage"] = copy.deepcopy(engage)
    spec["default_config"]["engage"] = copy.deepcopy(engage)
    if extra_worker_config:
        spec["types"]["worker"]["config"].update(copy.deepcopy(extra_worker_config))
    return spec


@pytest.fixture()
def loaded(tmp_path, monkeypatch):
    from hermes_cli.plugins import PluginManager

    hermes_home = tmp_path / "hermes_home"
    (hermes_home / "plugins").mkdir(parents=True)
    shutil.copytree(PLUGIN_SRC, hermes_home / "plugins" / PLUGIN_KEY)
    (hermes_home / "config.yaml").write_text(
        yaml.safe_dump({"plugins": {"enabled": [PLUGIN_KEY]}}), encoding="utf-8")
    bundled = tmp_path / "empty_bundled"
    bundled.mkdir()

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setenv("HERMES_ENABLE_PROJECT_PLUGINS", "0")
    for var in (*_SLACK_ENV, *_DISCORD_ENV, *_TELEGRAM_ENV):
        monkeypatch.delenv(var, raising=False)

    manager = PluginManager()
    manager.discover_and_load()
    entry = manager._plugins[PLUGIN_KEY]
    assert entry.enabled is True
    assert entry.error is None
    assert entry.module is not None
    return entry.module, entry


def _render(module, tmp_path, spec: dict, name: str) -> Path:
    out = tmp_path / f"out_{name}"
    module.compose(str(_write_fixture_spec(tmp_path / f"spec_{name}", spec)), str(out))
    return out


def _read_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _worker_config(out: Path) -> dict:
    return _read_yaml(out / "worker" / "config.yaml")


# RT-F03's session-mode render (compose.py `_mirror_and_strip_platform_flags`) injects these
# two session-bucketing keys into EVERY canonical platforms.<p>.extra independent of engage
# mode; RT-F02's engage criteria are about engage keys, so they are dropped from the compared
# .extra to keep the exact-equality scoped to engage keys while still catching any OTHER
# unexpected leak. Filtered by NAME because the injected values vary by session mode.
_SESSION_FLAG_KEYS = frozenset({"group_sessions_per_user", "thread_sessions_per_user"})


def _extra(cfg: dict, platform: str) -> dict:
    # the rendered PlatformConfig.extra via the REAL core parser (gateway/config.py:724)
    from gateway.config import PlatformConfig
    e = dict(PlatformConfig.from_dict(cfg.get("platforms", {}).get(platform, {})).extra)
    return {k: v for k, v in e.items() if k not in _SESSION_FLAG_KEYS}


def _has_aiohttp() -> bool:
    return importlib.util.find_spec("aiohttp") is not None


# ── AC-RT-F02-1 ──────────────────────────────────────────────────────────────────
def test_ac_rt_f02_1(loaded, tmp_path):
    """AC-RT-F02-1: For a Slack coworker, engage mode `mention` renders `platforms.slack.extra.require_mention=true` (+ `strict_mention=true`, `thread_require_mention=true`, `mention_patterns=[]`, `free_response_channels=[]`, `require_mention_channels=[]`), and engage mode `pattern` renders the same with a non-empty `mention_patterns`; the inert `config.engage` spec pseudo-key is removed from every rendered profile."""
    module, _entry = loaded

    out = _render(module, tmp_path, _spec_with_engage(_engage_for("slack", "mention")), "s_m")
    for prof in ("worker", "orchestrator", "default"):
        assert "engage" not in _read_yaml(out / prof / "config.yaml"), prof
    assert _extra(_worker_config(out), "slack") == _CAPS_EXPECTED[("slack", "mention")]

    outp = _render(module, tmp_path, _spec_with_engage(_engage_for("slack", "pattern")), "s_p")
    assert _extra(_worker_config(outp), "slack") == _CAPS_EXPECTED[("slack", "pattern")]

    if _has_aiohttp():
        from gateway.config import PlatformConfig
        from plugins.platforms.slack.adapter import SlackAdapter
        a = SlackAdapter(PlatformConfig(extra=_extra(_worker_config(out), "slack")))
        assert a._slack_require_mention() is True
        assert a._slack_strict_mention() is True
        assert a._slack_thread_require_mention() is True
        assert a._slack_mention_patterns() == []
        ap = SlackAdapter(PlatformConfig(extra=_extra(_worker_config(outp), "slack")))
        assert len(ap._slack_mention_patterns()) == 1


# ── AC-RT-F02-2 ──────────────────────────────────────────────────────────────────
def test_ac_rt_f02_2(loaded, tmp_path):
    """AC-RT-F02-2: Engage mode `mention-sticky` renders `require_mention=true` with `strict_mention=false` AND `thread_require_mention=false` (sticky ON) while `mention` renders them true (sticky OFF); the mode value wins deterministically over a contradicting inherited value planted at the root `slack:` block, `platforms.slack`, `gateway.platforms.slack`, and `gateway.slack` (and their `extra`) — the controlled keys survive only at `platforms.slack.extra`."""
    module, _entry = loaded

    contradiction = {
        "slack": {"require_mention": False, "strict_mention": True,
                  "extra": {"thread_require_mention": True}},
        "platforms": {"slack": {"require_mention": False,
                                "extra": {"strict_mention": True, "free_response_channels": ["Cx"]}}},
        "gateway": {"slack": {"strict_mention": True, "extra": {"require_mention": False}},
                    "platforms": {"slack": {"require_mention": False,
                                            "extra": {"thread_require_mention": True}}}},
    }
    out = _render(module, tmp_path,
                  _spec_with_engage(_engage_for("slack", "mention-sticky"), contradiction), "sticky")
    cfg = _worker_config(out)
    controlled = set(_CAPS_EXPECTED[("slack", "mention-sticky")])

    def _plain(node):
        return set(node or {}) & controlled

    def _in_extra(node):
        return set((node or {}).get("extra", {})) & controlled

    gw = cfg.get("gateway") or {}
    assert _plain(cfg.get("slack")) == set() and _in_extra(cfg.get("slack")) == set()
    assert _plain(cfg.get("platforms", {}).get("slack")) == set()
    assert _plain(gw.get("slack")) == set() and _in_extra(gw.get("slack")) == set()
    gwp = gw.get("platforms", {}).get("slack")
    assert _plain(gwp) == set() and _in_extra(gwp) == set()

    # platforms.slack.extra holds EXACTLY the canonical set (the contradicting
    # free_response_channels:["Cx"] is overwritten to [])
    assert _extra(cfg, "slack") == _CAPS_EXPECTED[("slack", "mention-sticky")]

    if _has_aiohttp():
        from gateway.config import PlatformConfig
        from plugins.platforms.slack.adapter import SlackAdapter
        a = SlackAdapter(PlatformConfig(extra=_extra(cfg, "slack")))
        assert a._slack_strict_mention() is False  # sticky guards both false ->
        assert a._slack_thread_require_mention() is False  # _register_mentioned_thread enabled


# ── AC-RT-F02-3 ──────────────────────────────────────────────────────────────────
def test_ac_rt_f02_3(loaded, tmp_path):
    """AC-RT-F02-3: Engage mode `always-on` renders a bounded non-empty `free_response_channels` (Slack/Discord) / `free_response_chats` (Telegram); Telegram also resets `free_response_topics` to `[]` in every mode so no inherited forum topic admits an unmentioned message; declared `sender_scope` renders `allowed_channels` (Slack/Discord) / `allowed_chats` (Telegram) AND neutralizes each per-platform scope bypass (Telegram `guest_mode=false`, Slack `reaction_trigger_target=""`) so the declared scope cannot be widened, while leaving Slack `reaction_triggers` unchanged; Telegram uses its chat-scoped key names while Discord's spellings match Slack; and omitting `sender_scope` PRESERVES an inherited channel restriction and leaves a CANONICAL scope-bypass value untouched, while a scope-bypass value present only at a noncanonical alias is rejected (`CompositionError`, never silently relocated to canonical), and declaring `sender_scope` replaces the restriction."""
    module, _entry = loaded

    for (platform, mode), expected in _CAPS_EXPECTED.items():
        out = _render(module, tmp_path, _spec_with_engage(_engage_for(platform, mode)),
                      f"{platform}_{mode}")
        got = _extra(_worker_config(out), platform)
        assert got == expected, (platform, mode, got)
        if platform == "telegram":  # Telegram is chat-scoped, not the Slack channel keys
            assert "free_response_channels" not in got and "allowed_channels" not in got

    for platform, scope_key in _SCOPE_KEY.items():
        out = _render(module, tmp_path,
                      _spec_with_engage(_engage_for(platform, "mention", sender_scope=["C9"])),
                      f"{platform}_scope")
        assert _extra(_worker_config(out), platform)[scope_key] == ["C9"]

    inherited = {"platforms": {"slack": {"extra": {"allowed_channels": ["C-parent"]}}}}
    out = _render(module, tmp_path,
                  _spec_with_engage(_engage_for("slack", "mention-sticky"), inherited), "keepscope")
    assert _extra(_worker_config(out), "slack")["allowed_channels"] == ["C-parent"]
    out2 = _render(module, tmp_path,
                   _spec_with_engage(_engage_for("slack", "mention-sticky", sender_scope=["C-new"]),
                                     inherited), "replacescope")
    assert _extra(_worker_config(out2), "slack")["allowed_channels"] == ["C-new"]

    def _all_aliases(platform, key, value):
        return {
            platform: {key: copy.deepcopy(value), "extra": {key: copy.deepcopy(value)}},
            "platforms": {platform: {key: copy.deepcopy(value),
                                     "extra": {key: copy.deepcopy(value)}}},
            "gateway": {platform: {key: copy.deepcopy(value),
                                   "extra": {key: copy.deepcopy(value)}},
                        "platforms": {platform: {key: copy.deepcopy(value),
                                                 "extra": {key: copy.deepcopy(value)}}}},
        }

    def _assert_canonical_only(cfg, platform, key, expected):
        platform_cfg = cfg.get("platforms", {}).get(platform, {})
        assert key not in platform_cfg
        assert platform_cfg.get("extra", {}).get(key) == expected
        gw = cfg.get("gateway", {})
        for alias in (cfg.get(platform), gw.get(platform), gw.get("platforms", {}).get(platform)):
            assert key not in (alias or {})
            assert key not in ((alias or {}).get("extra") or {})

    # Inherited topic allowlists bypass require_mention unless reset at EVERY alias.
    out_t = _render(module, tmp_path,
                    _spec_with_engage(_engage_for("telegram", "mention"),
                                      _all_aliases("telegram", "free_response_topics", ["C1:2"])),
                    "tg_topic")
    _assert_canonical_only(_worker_config(out_t), "telegram", "free_response_topics", [])

    # Omitted sender_scope: scope-bypass keys are left ENTIRELY UNTOUCHED, never relocated. A
    # CANONICAL bypass value (operator's explicit placement) stays; a bypass present ONLY at a
    # noncanonical alias is left in place, where RT-F01's canonical-layout validator rejects it
    # (CompositionError) — never silently relocated to canonical and activated.
    canon_guest = {"platforms": {"telegram": {"extra": {"guest_mode": True}}}}
    out_g_keep = _render(module, tmp_path,
                         _spec_with_engage(_engage_for("telegram", "mention"), canon_guest),
                         "tg_guest_keep")
    assert _extra(_worker_config(out_g_keep), "telegram")["guest_mode"] is True
    with pytest.raises(module.CompositionError):
        _render(module, tmp_path,
                _spec_with_engage(_engage_for("telegram", "mention"),
                                  {"gateway": {"telegram": {"extra": {"guest_mode": True}}}}),
                "tg_guest_noncanon")

    guest_aliases = _all_aliases("telegram", "guest_mode", True)
    out_g = _render(module, tmp_path,
                    _spec_with_engage(_engage_for("telegram", "mention", sender_scope=["chatA"]),
                                      guest_aliases), "tg_guest")
    guest_cfg = _worker_config(out_g)
    _assert_canonical_only(guest_cfg, "telegram", "guest_mode", False)
    tge = _extra(guest_cfg, "telegram")
    assert tge["allowed_chats"] == ["chatA"]

    canon_rt = {"platforms": {"slack": {"extra": {"reaction_trigger_target": "C-elsewhere"}}}}
    out_r_keep = _render(module, tmp_path,
                         _spec_with_engage(_engage_for("slack", "mention"), canon_rt),
                         "slack_rt_keep")
    assert _extra(_worker_config(out_r_keep), "slack")["reaction_trigger_target"] == "C-elsewhere"
    with pytest.raises(module.CompositionError):
        _render(module, tmp_path,
                _spec_with_engage(_engage_for("slack", "mention"),
                                  {"gateway": {"slack": {"extra": {"reaction_trigger_target": "C-x"}}}}),
                "slack_rt_noncanon")

    # the scope-declared reset neutralizes the retarget bypass WITHOUT erasing the opt-in reaction feature
    reaction_aliases = _all_aliases("slack", "reaction_trigger_target", "C-elsewhere")
    reaction_aliases["platforms"]["slack"]["extra"]["reaction_triggers"] = ["white_check_mark"]
    out_r = _render(module, tmp_path,
                    _spec_with_engage(_engage_for("slack", "mention", sender_scope=["C9"]),
                                      reaction_aliases), "slack_rt")
    reaction_cfg = _worker_config(out_r)
    _assert_canonical_only(reaction_cfg, "slack", "reaction_trigger_target", "")
    sre = _extra(reaction_cfg, "slack")
    assert sre["allowed_channels"] == ["C9"]
    assert sre["reaction_triggers"] == ["white_check_mark"]

    if _has_aiohttp():
        from gateway.config import PlatformConfig
        from plugins.platforms.slack.adapter import SlackAdapter
        from plugins.platforms.discord.adapter import DiscordAdapter
        from plugins.platforms.telegram.adapter import TelegramAdapter
        s = _render(module, tmp_path, _spec_with_engage(_engage_for("slack", "always-on")), "s_on")
        sa = SlackAdapter(PlatformConfig(extra=_extra(_worker_config(s), "slack")))
        assert sa._slack_free_response_channels() == {_CHAN}
        # Discord/Telegram flag resolvers read only self.config.extra -> unbound on a stub; they
        # delegate to the adapter's own extra-parsing helpers, so the stub binds the real ones.
        def _stub(adapter_cls, extra, *helpers):
            stub = SimpleNamespace(config=PlatformConfig(extra=extra))
            for name in helpers:
                setattr(stub, name, getattr(adapter_cls, name).__get__(stub))
            return stub

        d = _render(module, tmp_path, _spec_with_engage(_engage_for("discord", "mention")), "d_m")
        dstub = _stub(DiscordAdapter, _extra(_worker_config(d), "discord"), "_extra_or_env_flag")
        assert DiscordAdapter._discord_require_mention(dstub) is True
        assert DiscordAdapter._discord_thread_require_mention(dstub) is True
        t = _render(module, tmp_path, _spec_with_engage(_engage_for("telegram", "mention")), "t_m")
        tstub = _stub(TelegramAdapter, _extra(_worker_config(t), "telegram"), "_extra_bool", "_extra_str_set")
        assert TelegramAdapter._telegram_require_mention(tstub) is True
        assert TelegramAdapter._telegram_free_response_topics(tstub) == set()
        gstub = _stub(TelegramAdapter, tge, "_extra_bool")
        assert TelegramAdapter._telegram_guest_mode(gstub) is False
        assert SlackAdapter(PlatformConfig(extra=sre))._slack_reaction_trigger_target() == ("", "")


# ── AC-RT-F02-4 ──────────────────────────────────────────────────────────────────
def test_ac_rt_f02_4(loaded, tmp_path):
    """AC-RT-F02-4: The plugin registers no `pre_gateway_dispatch` (routing) hook, and the render fails closed with `CompositionError` on: an `always-on` spec with no bounded channels (empty, missing, scalar `"*"`, or any list containing a `"*"` element — blanket-forward), a declared `sender_scope` that is empty / scalar `"*"` / any list containing a `"*"` element (silently widens access), `pattern` on Discord (no `mention_patterns`), `mention-sticky` on Telegram (no sticky model), `pattern` without `patterns`, an unknown mode, an engage block carrying a key outside {`mode`, `patterns`, `channels`, `sender_scope`} (e.g. a misspelled `sender_scpoe` that would otherwise silently drop the intended `sender_scope`), and any unsupported platform."""
    module, entry = loaded

    assert "pre_gateway_dispatch" not in entry.hooks_registered

    def _reject(engage: dict, tag: str):
        with pytest.raises(module.CompositionError):
            _render(module, tmp_path, _spec_with_engage(engage), tag)

    _reject({"slack": {"mode": "always-on"}}, "on_no_channels")
    _reject({"slack": {"mode": "always-on", "channels": []}}, "on_empty")
    _reject({"slack": {"mode": "always-on", "channels": "*"}}, "on_wildcard_scalar")
    _reject({"discord": {"mode": "always-on", "channels": ["*"]}}, "on_wildcard_list")
    _reject({"discord": {"mode": "pattern", "patterns": ["x"]}}, "disc_pattern")
    _reject({"telegram": {"mode": "mention-sticky"}}, "tg_sticky")
    _reject({"slack": {"mode": "pattern"}}, "pattern_no_patterns")
    _reject({"slack": {"mode": "banter"}}, "unknown_mode")
    _reject({"irc": {"mode": "mention"}}, "unsupported_platform")
    # an empty/wildcard sender_scope silently widens access (empty allowlist == no
    # restriction), so it is rejected rather than rendered
    _reject({"slack": {"mode": "mention", "sender_scope": []}}, "scope_empty")
    _reject({"slack": {"mode": "mention", "sender_scope": "*"}}, "scope_wildcard_scalar")
    _reject({"slack": {"mode": "mention", "sender_scope": ["*"]}}, "scope_wildcard")
    _reject({"slack": {"mode": "mention", "sender_scope": ["C9", "*"]}}, "scope_wildcard_member")

    # an unknown/misspelled engage-block key is rejected, and the error names the offending
    # key — a silently-ignored `sender_scpoe` would drop the intended scope with no error
    with pytest.raises(module.CompositionError, match=r"sender_scpoe"):
        _render(module, tmp_path,
                _spec_with_engage({"slack": {"mode": "mention", "sender_scpoe": ["C9"]}}),
                "unknown_engage_key")


# ── AC-RT-F02-5 ──────────────────────────────────────────────────────────────────
def test_ac_rt_f02_5(loaded):
    """AC-RT-F02-5: The doc page `apps/docs/content/en/user-guide/fleet-engage-modes.md` carries a mapping table with one row per supported `(platform, engage mode)` naming its exact rendered Hermes key set, lists the unsupported combinations, and records: `sender_scope` is channel/chat scope only (per-user admission is RT-F01/RT-F05), that a declared `sender_scope` resets Telegram `guest_mode` and Slack `reaction_trigger_target` while the Slack `reaction_triggers` emoji surface stays out of engage-mode scope, room deliberation is A2A-F18 (not gateway fan-out), the no-router/never-blanket-forward invariant, the Discord env-precedence caveat, and that Slack mention-sticky is the native equivalent (broader than remembered-mentions), not exact NanoClaw parity."""
    assert DOC_PAGE.is_file(), f"missing doc page {DOC_PAGE}"
    text = DOC_PAGE.read_text(encoding="utf-8")
    import re as _re

    matched_rows = 0
    rows: dict[tuple[str, str], set] = {}
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")] if line.strip().startswith("|") else []
        if len(cells) >= 3 and (cells[0], cells[1]) in _CAPS_EXPECTED:
            matched_rows += 1
            raw_keys = [part.strip().strip("`") for part in cells[2].split(",") if part.strip()]
            assert all(_re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", item) for item in raw_keys), cells[2]
            rows[(cells[0], cells[1])] = set(raw_keys)
    assert matched_rows == len(_CAPS_EXPECTED), f"expected {len(_CAPS_EXPECTED)} table rows, matched {matched_rows}"
    for key, expected in _CAPS_EXPECTED.items():
        assert key in rows, f"doc table missing row for {key}"
        assert rows[key] == set(expected), (key, rows[key], set(expected))

    low = text.lower()

    def _line_has(*needles):
        return any(all(n in ln.lower() for n in needles) for ln in text.splitlines())
    unsupported = ("unsupported", "not supported", "compositionerror")
    assert any(_line_has("discord", "pattern", m) for m in unsupported), "discord/pattern unsupported not documented"
    assert any(_line_has("telegram", "mention-sticky", m) for m in unsupported), "telegram/mention-sticky unsupported not documented"

    assert "A2A-F18" in text, "room deliberation ownership (A2A-F18) not documented"
    assert "blanket-forward" in low, "never-blanket-forward invariant not documented"
    assert "sender_scope" in text and ("allow_from" in text or "RT-F01" in text or "RT-F05" in text)
    assert "pre_gateway_dispatch" in text or "no router" in low or "no hook" in low
    assert "only `allowed_channels` is env-first" in text
    assert "DISCORD_ALLOWED_CHANNELS" in text
    assert "read `.extra` first" in text
    assert _line_has("sender_scope", "guest_mode", "reset", "false"), \
        "Telegram guest_mode scope-declared reset not documented"
    assert _line_has("sender_scope", "reaction_trigger_target", "reset"), \
        "Slack reaction_trigger_target scope-declared reset not documented"
    assert _line_has("reaction_triggers", "outside", "engage"), \
        "Slack reaction_triggers engage-mode boundary not documented"
    assert "parity" in low or "broader" in low


# ── AC-RT-F02-6 ──────────────────────────────────────────────────────────────────
def test_ac_rt_f02_6(loaded, tmp_path):
    """AC-RT-F02-6: For a rendered Slack coworker in `mention` mode, driving the real `SlackAdapter._handle_slack_message` admission path calls the stubbed `handle_message` zero times for an un-mentioned channel message, exactly once for a mentioned one, and not again for an un-mentioned thread follow-up while strict mention is on."""
    module, _entry = loaded
    from gateway.config import PlatformConfig
    from plugins.platforms.slack.adapter import SlackAdapter

    out = _render(module, tmp_path, _spec_with_engage(_engage_for("slack", "mention")), "admit")
    adapter = SlackAdapter(PlatformConfig(extra=_extra(_worker_config(out), "slack")))
    adapter._bot_user_id = "UBOT"
    adapter._team_bot_user_ids["T1"] = "UBOT"
    adapter._has_active_session_for_thread = lambda **_: False

    async def _empty(**_):
        return ""

    async def _name(*_a, **_k):
        return "User"

    adapter._fetch_thread_context = _empty
    adapter._fetch_thread_parent_text = _empty
    adapter._resolve_user_name = _name

    handled: list = []

    async def _capture(event):
        handled.append(event)

    adapter.handle_message = _capture

    def _event(text, ts, thread_ts=None):
        e = {"type": "message", "channel": "C123", "channel_type": "channel",
             "team": "T1", "user": "U123", "text": text, "ts": ts}
        if thread_ts is not None:
            e["thread_ts"] = thread_ts
        return e

    run = asyncio.run
    run(adapter._handle_slack_message(_event("vpn is down", "100.0")))
    assert len(handled) == 0, "un-mentioned channel message must not engage"
    run(adapter._handle_slack_message(_event("<@UBOT> start", "101.0", thread_ts="101.0")))
    assert len(handled) == 1, "mentioned message must engage once"
    run(adapter._handle_slack_message(_event("follow up", "102.0", thread_ts="101.0")))
    assert len(handled) == 1, "strict mention must not sticky-wake an un-mentioned follow-up"


def test_render_engage_rejects_blank_and_whitespace_members(loaded, tmp_path):
    """Hardening for AC-RT-F02-4: a blank/whitespace channel or sender_scope member
    (an empty adapter allowlist == unrestricted), a blank OR syntactically-invalid
    pattern (the adapter drops an un-compilable regex, degrading pattern→mention-only),
    and a non-string mode all fail closed with CompositionError, not just the ``*``
    wildcard the criterion enumerates. A member that is not a string or non-boolean
    integer (None, a mapping, a float, a bool) is refused; a non-boolean integer id
    (a Telegram numeric chat id) is accepted and rendered."""
    module, _entry = loaded

    def _reject(engage: dict, tag: str):
        with pytest.raises(module.CompositionError):
            _render(module, tmp_path, _spec_with_engage(engage), tag)

    _reject({"slack": {"mode": ["mention"]}}, "mode_non_string")
    _reject({"slack": {"mode": "always-on", "channels": [""]}}, "chan_blank")
    _reject({"slack": {"mode": "always-on", "channels": ["   "]}}, "chan_ws")
    _reject({"slack": {"mode": "always-on", "channels": ["C-ok", ""]}}, "chan_blank_member")
    _reject({"slack": {"mode": "mention", "sender_scope": [""]}}, "scope_blank")
    _reject({"slack": {"mode": "mention", "sender_scope": [" "]}}, "scope_ws")
    _reject({"slack": {"mode": "mention", "sender_scope": ["C9", "  "]}}, "scope_blank_member")
    _reject({"slack": {"mode": "pattern", "patterns": [""]}}, "pat_blank")
    _reject({"slack": {"mode": "pattern", "patterns": ["  "]}}, "pat_ws")
    _reject({"telegram": {"mode": "pattern", "patterns": [""]}}, "tg_pat_blank")
    # invalid regexes must fail here because the adapter silently drops them
    _reject({"slack": {"mode": "pattern", "patterns": ["("]}}, "pat_invalid_regex")
    _reject({"telegram": {"mode": "pattern", "patterns": ["ok", "a["]}}, "tg_pat_invalid_regex")

    # bool is an int subclass, so cover it explicitly.
    _reject({"slack": {"mode": "mention", "sender_scope": [None]}}, "scope_none")
    _reject({"slack": {"mode": "mention", "sender_scope": [{}]}}, "scope_mapping")
    _reject({"slack": {"mode": "mention", "sender_scope": [True]}}, "scope_bool")
    _reject({"slack": {"mode": "always-on", "channels": [1.5]}}, "chan_float")

    # a non-boolean integer id (a Telegram numeric chat id) is accepted and rendered
    out = _render(module, tmp_path,
                  _spec_with_engage({"telegram": {"mode": "always-on", "channels": [-1001234567890]}}),
                  "numeric_id")
    assert _extra(_worker_config(out), "telegram")["free_response_chats"] == [-1001234567890]


def test_render_engage_alias_strip_prunes_noncanonical_preserves_canonical(loaded, tmp_path):
    """Hardening for AC-RT-F02-2/-3 reconciled with RT-F01's canonical-layout check:
    controlled + scope keys are stripped from all four alias locations for slack,
    discord and telegram; a NONCANONICAL alias (root <p>, gateway.<p>,
    gateway.platforms.<p>) the strip empties is PRUNED so it does not trip RT-F01's
    _require_canonical_platform_layout, while unrelated fields under the canonical
    platforms.<p> survive; the canonical set + declared scope land at
    platforms.<p>.extra; default and orchestrator profiles render canonical too; and
    the inbound doc link is present in multi-profile-gateways.md."""
    module, _entry = loaded

    mode_for = {"slack": "mention-sticky", "discord": "mention-sticky", "telegram": "mention"}
    for platform, mode in mode_for.items():
        expected = _CAPS_EXPECTED[(platform, mode)]
        scope_key = _SCOPE_KEY[platform]
        controlled = set(expected)
        checkset = controlled | {scope_key}

        # Stale controlled + scope values at every alias. At the three NONCANONICAL
        # aliases they are the ONLY content, so the strip empties the block and the
        # render prunes it (RT-F01 rejects any surviving noncanonical platform key);
        # unrelated sentinels live only at the canonical platforms.<p> and must survive.
        def _stale():
            s = {k: f"STALE-{k}" for k in controlled}
            s[scope_key] = ["C-STALE"]
            return s

        alias_block = {
            platform: _stale(),
            "platforms": {platform: {**_stale(), "token": "tok-canon",
                                     "extra": {**_stale(), "custom_sentinel": "keep"}}},
            "gateway": {platform: {**_stale(), "extra": _stale()},
                        "platforms": {platform: {**_stale(), "extra": _stale()}}},
        }
        out = _render(
            module, tmp_path,
            _spec_with_engage(_engage_for(platform, mode, sender_scope=["C-new"]), alias_block),
            f"alias_{platform}")
        cfg = _worker_config(out)

        assert platform not in cfg
        gw = cfg.get("gateway") or {}
        assert platform not in gw
        assert platform not in (gw.get("platforms") or {})

        got = _extra(cfg, platform)
        for k, v in expected.items():
            assert got[k] == v, (platform, k, got.get(k))
        assert got[scope_key] == ["C-new"], (platform, got.get(scope_key))

        pnode = cfg.get("platforms", {}).get(platform)
        assert pnode.get("token") == "tok-canon"
        assert pnode.get("extra", {}).get("custom_sentinel") == "keep"
        assert set(pnode) & checkset == set()

        for prof in ("default", "orchestrator"):
            pextra = _extra(_read_yaml(out / prof / "config.yaml"), platform)
            for k, v in expected.items():
                assert pextra[k] == v, (prof, platform, k)

    mpg = REPO_ROOT / "apps" / "docs" / "content" / "en" / "user-guide" / "multi-profile-gateways.md"
    assert mpg.is_file(), f"missing {mpg}"
    assert "fleet-engage-modes.md" in mpg.read_text(encoding="utf-8"), "inbound doc link absent"


def test_render_engage_noncanonical_alias_with_unrelated_field_raises(loaded, tmp_path):
    """The prune does not weaken RT-F01. _render_engage's own prune fires ONLY on a
    noncanonical block the controlled-key strip itself emptied, so a noncanonical block
    carrying an unrelated (non-controlled) field the strip never touches must survive it
    and trip _require_canonical_platform_layout with CompositionError — pruning it would
    let a noncanonical platform key slip past RT-F01.

    This asserts only content-bearing noncanonical blocks: an empty noncanonical block
    ({} / {"extra": {}}) is absorbed by the session render's _prune_empty before
    _require_canonical_platform_layout, so it never reaches RT-F01. An empty block carries
    no bypass value, no port and no route, so fail-closed for real bypass values is
    unaffected."""
    module, _entry = loaded
    for alias in (
        # unrelated field present → block is non-vacuous, survives every prune, must raise
        {"slack": {"token": "t"}},
        {"gateway": {"slack": {"token": "t"}}},
        {"gateway": {"platforms": {"slack": {"token": "t"}}}},
    ):
        with pytest.raises(module.CompositionError):
            _render(module, tmp_path,
                    _spec_with_engage(_engage_for("slack", "mention"), alias),
                    "noncanon_unrelated")

    mpg = REPO_ROOT / "apps" / "docs" / "content" / "en" / "user-guide" / "multi-profile-gateways.md"
    assert mpg.is_file(), f"missing {mpg}"
    assert "fleet-engage-modes.md" in mpg.read_text(encoding="utf-8"), "inbound doc link absent"


def test_render_engage_detaches_yaml_anchor_aliases(loaded, tmp_path):
    """A spec that aliases two platform blocks to one object (a YAML anchor surviving
    _deep_merge's subtree-insert path) renders each platform's own canonical set
    independently — the in-place render of one platform does not pollute the other.
    Covers both a shared whole platform block and a shared nested extra mapping."""
    module, _entry = loaded
    engage = {"slack": {"mode": "mention"}, "telegram": {"mode": "mention"}}

    # (a) two platforms reference one whole block object (platforms.slack IS platforms.telegram)
    shared_block: dict = {}
    out_a = _render(module, tmp_path,
                    _spec_with_engage(engage, {"platforms": {"slack": shared_block,
                                                             "telegram": shared_block}}),
                    "anchor_block")
    cfg_a = _worker_config(out_a)
    assert _extra(cfg_a, "slack") == _CAPS_EXPECTED[("slack", "mention")]
    assert _extra(cfg_a, "telegram") == _CAPS_EXPECTED[("telegram", "mention")]

    # (b) two platforms reference one nested extra mapping (blocks distinct, .extra aliased)
    shared_extra: dict = {}
    out_b = _render(module, tmp_path,
                    _spec_with_engage(engage, {"platforms": {"slack": {"extra": shared_extra},
                                                             "telegram": {"extra": shared_extra}}}),
                    "anchor_extra")
    cfg_b = _worker_config(out_b)
    assert _extra(cfg_b, "slack") == _CAPS_EXPECTED[("slack", "mention")]
    assert _extra(cfg_b, "telegram") == _CAPS_EXPECTED[("telegram", "mention")]


def test_render_engage_rejects_alias_only_bypass(loaded, tmp_path):
    """With sender_scope omitted, a scope-bypass key (Telegram guest_mode, Slack
    reaction_trigger_target) present ONLY at a noncanonical loader alias — never at
    canonical platforms.<p>.extra — is left entirely untouched (never relocated to
    canonical), so the surviving noncanonical platform block trips RT-F01's
    _require_canonical_platform_layout with CompositionError. A canonical bypass value
    stays active (AC-3 keep-cases); this guards the fail-closed noncanonical-only path."""
    module, _entry = loaded

    # Telegram guest_mode only under gateway.telegram (a noncanonical alias)
    with pytest.raises(module.CompositionError):
        _render(module, tmp_path,
                _spec_with_engage(_engage_for("telegram", "mention"),
                                  {"gateway": {"telegram": {"extra": {"guest_mode": True}}}}),
                "guest_alias_only")

    # Slack reaction_trigger_target only under the root slack: block (a noncanonical alias)
    with pytest.raises(module.CompositionError):
        _render(module, tmp_path,
                _spec_with_engage(_engage_for("slack", "mention"),
                                  {"slack": {"extra": {"reaction_trigger_target": "C-elsewhere"}}}),
                "rtt_alias_only")
