"""Unit tests for nv-cost-cap internals not isolated by a single acceptance row.

These exercise behaviours the acceptance criteria imply but do not isolate: the
fire-boundary double-count guard (a pre_gateway_dispatch + on_session_end pair on
one gateway turn must not open a second generation at unchanged spend); the
unpriced-boundary path (an unknown-priced call reaching a boundary is a
fail-closed breach, idempotent per unpriced event); the additive cap_state
migration of the recon_unpriced column on a pre-existing data.db; the
column-presence-defensive lineage_unknown on a state.db that predates the
cost_status column; and the authoritative-path reconcile-only unknown breach and
its idempotence. Loaded through the real PluginManager discovery path from an
isolated HERMES_HOME, like the acceptance test.
"""

from __future__ import annotations

import shutil
import sqlite3
import types
from pathlib import Path

import hermes_yaml as yaml

from hermes_cli.plugins import PluginManager

PLUGIN_KEY = "nv-cost-cap"
PLUGIN_DIR = Path(__file__).resolve().parents[2] / "plugins" / PLUGIN_KEY


def _load(tmp_path, monkeypatch, *, settings):
    hermes_home = tmp_path / "hermes-home"
    plugins_dir = hermes_home / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    dest = plugins_dir / PLUGIN_KEY
    if not dest.exists():
        shutil.copytree(PLUGIN_DIR, dest)
    (hermes_home / "config.yaml").write_text(
        yaml.safe_dump(
            {"plugins": {"enabled": [PLUGIN_KEY], "entries": {PLUGIN_KEY: {"settings": settings}}}}
        ),
        encoding="utf-8",
    )
    empty_bundled = tmp_path / "bundled"
    empty_bundled.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path / "os-home"))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(empty_bundled))
    monkeypatch.delenv("HERMES_MANAGED_DIR", raising=False)
    manager = PluginManager()
    manager.discover_and_load()
    loaded = manager._plugins[PLUGIN_KEY]
    assert loaded.enabled and loaded.error is None and loaded.module is not None
    return hermes_home, manager, loaded


def _seed(hermes_home, sessions, usage):
    conn = sqlite3.connect(hermes_home / "state.db")
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, "
            "parent_session_id TEXT, estimated_cost_usd REAL DEFAULT 0, "
            "started_at REAL NOT NULL DEFAULT 0, ended_at REAL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS session_model_usage (session_id TEXT, "
            "model TEXT, task TEXT DEFAULT '', estimated_cost_usd REAL NOT NULL DEFAULT 0, "
            "PRIMARY KEY (session_id, model, task))"
        )
        conn.executemany(
            "INSERT OR REPLACE INTO sessions (id, parent_session_id, estimated_cost_usd, ended_at) "
            "VALUES (?, ?, ?, ?)",
            sessions,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO session_model_usage (session_id, model, task, estimated_cost_usd) "
            "VALUES (?, ?, ?, ?)",
            usage,
        )
        conn.commit()
    finally:
        conn.close()


def _seed_with_status(hermes_home, sessions, usage):
    """Seed state.db WITH the runtime cost_status column on both tables.

    sessions rows: (id, parent_session_id, estimated_cost_usd, ended_at, cost_status)
    usage rows:    (session_id, model, task, estimated_cost_usd, cost_status)
    """
    conn = sqlite3.connect(hermes_home / "state.db")
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, "
            "parent_session_id TEXT, estimated_cost_usd REAL DEFAULT 0, cost_status TEXT, "
            "started_at REAL NOT NULL DEFAULT 0, ended_at REAL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS session_model_usage (session_id TEXT, "
            "model TEXT, task TEXT DEFAULT '', estimated_cost_usd REAL NOT NULL DEFAULT 0, "
            "cost_status TEXT, PRIMARY KEY (session_id, model, task))"
        )
        conn.executemany(
            "INSERT OR REPLACE INTO sessions "
            "(id, parent_session_id, estimated_cost_usd, ended_at, cost_status) "
            "VALUES (?, ?, ?, ?, ?)",
            sessions,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO session_model_usage "
            "(session_id, model, task, estimated_cost_usd, cost_status) VALUES (?, ?, ?, ?, ?)",
            usage,
        )
        conn.commit()
    finally:
        conn.close()


def _pgd(manager, route_key, session_id):
    source = types.SimpleNamespace(platform="cli")
    event = types.SimpleNamespace(source=source, text="hi")
    store = types.SimpleNamespace(
        peek_session_id=lambda key: session_id if key == route_key else None
    )
    gateway = types.SimpleNamespace(
        _session_key_for_source=lambda s: route_key, session_store=store
    )
    return manager.invoke_hook(
        "pre_gateway_dispatch", event=event, gateway=gateway, session_store=store
    )


def _has(results, action):
    return any(isinstance(r, dict) and r.get("action") == action for r in results)


def _pgd_platform(manager, route_key, session_id, platform):
    source = types.SimpleNamespace(platform=platform)
    event = types.SimpleNamespace(source=source, text="hi")
    store = types.SimpleNamespace(
        peek_session_id=lambda key: session_id if key == route_key else None
    )
    gateway = types.SimpleNamespace(
        _session_key_for_source=lambda s: route_key, session_store=store
    )
    return manager.invoke_hook(
        "pre_gateway_dispatch", event=event, gateway=gateway, session_store=store
    )


def _llm_cb(manager):
    cbs = manager._middleware.get("llm_execution", [])
    assert cbs
    return cbs[-1]


def test_boundary_no_double_count(tmp_path, monkeypatch):
    """A boundary at unchanged spend opens no new generation and records no duplicate episode."""
    hermes_home, manager, loaded = _load(
        tmp_path, monkeypatch,
        settings={"profile_ceiling_usd": 100.0, "p90_window_sessions": 2},
    )
    # One completed session (total 2.0) => Tier-1 cap = 2.0; an active session over it.
    _seed(
        hermes_home,
        sessions=[("h1", None, 2.0, 1.7e9), ("s", None, 5.0, None)],
        usage=[("h1", "opus", "", 2.0), ("s", "opus", "", 5.0)],
    )
    # First boundary: over Tier-1 (under Tier-2) -> exactly one escalation episode.
    manager.invoke_hook(
        "on_session_end", session_id="s", completed=True, failed=False,
        interrupted=False, model="opus", platform="cli",
    )
    eps = loaded.module.episodes("s")
    assert len(eps) == 1
    gen = eps[0]["budgetGen"]

    # Second boundary at UNCHANGED spend (the pre_gateway_dispatch that follows
    # on_session_end on one gateway turn): no new episode, no generation bump.
    assert not _has(_pgd(manager, "rk", "s"), "skip")
    eps2 = loaded.module.episodes("s")
    assert len(eps2) == 1
    assert eps2[0]["budgetGen"] == gen


def test_unpriced_boundary_is_failclosed_and_idempotent(tmp_path, monkeypatch):
    """An unknown-priced call reaching a boundary is a fail-closed breach, recorded once."""
    from agent import estop

    _, manager, loaded = _load(
        tmp_path, monkeypatch, settings={"profile_ceiling_usd": 1.0},
    )
    usage = {"input_tokens": 10, "output_tokens": 5, "request_count": 1}
    # An unpriced model: recorded unpriced (never as free).
    loaded.module.record_api_request(
        "s-up", "definitely-not-a-real-model-zzz", usage, "req-1",
        provider="anthropic", base_url="",
    )
    assert not estop.is_engaged()

    manager.invoke_hook(
        "on_session_end", session_id="s-up", completed=True, failed=False,
        interrupted=False, model="x", platform="cli",
    )
    eps = loaded.module.episodes("s-up")
    assert len(eps) == 1
    assert eps[0]["kind"] == "unknown_pricing"
    assert estop.is_engaged()

    # Same unpriced event, repeated boundary: no duplicate episode.
    manager.invoke_hook(
        "on_session_end", session_id="s-up", completed=True, failed=False,
        interrupted=False, model="x", platform="cli",
    )
    assert len(loaded.module.episodes("s-up")) == 1
    estop.disengage()


def test_set_state_cannot_undo_atomic_effective_bump(tmp_path, monkeypatch):
    """A set_state that updates other columns (or a stale effective) never lowers effective spend."""
    _, _, loaded = _load(tmp_path, monkeypatch, settings={})
    store = loaded.module.store
    assert store.bump_effective("s", 10.0) == 10.0
    # Updating an unrelated column must not rewrite effective back down.
    store.set_state("s", blocked=1, budget_gen=3)
    assert store.get_state("s")["effective_usd"] == 10.0
    # Even an explicit stale/lower effective is clamped by MAX and cannot lower it.
    store.set_state("s", effective_usd=0.0)
    assert store.get_state("s")["effective_usd"] == 10.0


def test_immortal_platform_enum_never_stops(tmp_path, monkeypatch):
    """A platform-immortal session (Platform enum, not str) is never skipped, blocked, refused, or ESTOP'd."""
    from agent import estop
    from gateway.config import Platform

    hermes_home, manager, _ = _load(
        tmp_path, monkeypatch,
        settings={"profile_ceiling_usd": 1.0, "immortal_platforms": ["slack"]},
    )
    # Well over the ceiling — a non-immortal session here would be stopped.
    _seed(
        hermes_home,
        sessions=[("s-slack", None, 9.0, None)],
        usage=[("s-slack", "opus", "", 9.0)],
    )
    # pre_gateway_dispatch carries the Platform enum and must classify immortal
    # (persisting the flag for the platform-less callbacks below).
    assert not _has(_pgd_platform(manager, "rk", "s-slack", Platform.SLACK), "skip")
    # pre_tool_call / llm_execution receive no platform — they read the persisted flag.
    assert not _has(
        manager.invoke_hook(
            "pre_tool_call", tool_name="terminal", args={}, session_id="s-slack",
            task_id="t", tool_call_id="tc", turn_id="tn", api_request_id="a",
        ),
        "block",
    )
    calls = {"n": 0}

    def next_call(payload=None):
        calls["n"] += 1
        return "ok"

    out = _llm_cb(manager)(
        request={"model": "opus"}, next_call=next_call, session_id="s-slack",
        model="opus", api_mode="anthropic_messages", provider="anthropic",
        base_url="", api_request_id="x", turn_id="t",
    )
    assert calls["n"] == 1 and out == "ok"
    assert not estop.is_engaged()


def test_immortal_policy_revocation_takes_effect(tmp_path, monkeypatch):
    """Removing a platform from the immortal config makes an over-ceiling session enforce again."""
    from gateway.config import Platform

    hermes_home, manager, _ = _load(
        tmp_path, monkeypatch,
        settings={"profile_ceiling_usd": 1.0, "immortal_platforms": ["slack"]},
    )
    _seed(hermes_home, sessions=[("s-slack", None, 9.0, None)],
          usage=[("s-slack", "opus", "", 9.0)])
    # Classify immortal via the platform enum (persists the platform).
    assert not _has(_pgd_platform(manager, "rk", "s-slack", Platform.SLACK), "skip")

    # Reload at the SAME home with immortality REVOKED (empty immortal_platforms).
    _, manager2, _ = _load(tmp_path, monkeypatch, settings={"profile_ceiling_usd": 1.0})
    # A platform-less pre_tool_call now recomputes against live config -> block.
    assert _has(
        manager2.invoke_hook(
            "pre_tool_call", tool_name="terminal", args={}, session_id="s-slack",
            task_id="t", tool_call_id="tc", turn_id="tn", api_request_id="a",
        ),
        "block",
    )


def test_moa_unpriced_remains_fail_closed(tmp_path, monkeypatch):
    """A MoA (provider='moa') unpriceable turn stays fail-closed unpriced — never a free $0."""
    _, manager, loaded = _load(tmp_path, monkeypatch, settings={"profile_ceiling_usd": 1.0})
    usage = {"input_tokens": 10, "output_tokens": 5, "request_count": 1}
    total = loaded.module.record_api_request(
        "s-moa", "moa", usage, "req-moa", provider="moa", base_url="",
    )
    assert total == 0.0
    # Recorded unpriced (never a benign $0), so the middleware must refuse.
    assert loaded.module.store.unpriced_count("s-moa") == 1

    calls = {"n": 0}

    def next_call(payload=None):
        calls["n"] += 1
        return "ok"

    out = _llm_cb(manager)(
        request={"model": "moa"}, next_call=next_call, session_id="s-moa",
        model="moa", api_mode="anthropic_messages", provider="moa",
        base_url="", api_request_id="z", turn_id="t",
    )
    assert calls["n"] == 0
    assert getattr(out, "stop_reason", None) == "end_turn"


def test_new_day_first_fire_crosses(tmp_path, monkeypatch):
    """An immortal session that crosses the ceiling on the new day's first boundary records a day-two episode."""
    from agent import estop

    hermes_home, manager, loaded = _load(
        tmp_path, monkeypatch,
        settings={"profile_ceiling_usd": 1.0, "immortal_session_ids": ["s-im"]},
    )

    def day_eps(day):
        return [e for e in loaded.module.episodes("s-im") if e.get("day") == day]

    # Day 1: 0.5 < 1.0 ceiling -> no crossing.
    _seed(hermes_home, sessions=[("s-im", None, 0.5, None)], usage=[("s-im", "opus", "", 0.5)])
    manager.invoke_hook(
        "on_session_end", session_id="s-im", completed=True, failed=False,
        interrupted=False, model="opus", platform="cli", _today="2026-09-14",
    )
    assert day_eps("2026-09-14") == []

    # Day 2, first boundary already carries new spend (0.5 -> 2.0). The new-day
    # baseline is the previous day's ending total (0.5), so delta 1.5 crosses.
    _seed(hermes_home, sessions=[("s-im", None, 2.0, None)], usage=[("s-im", "opus", "", 2.0)])
    manager.invoke_hook(
        "on_session_end", session_id="s-im", completed=True, failed=False,
        interrupted=False, model="opus", platform="cli", _today="2026-09-15",
    )
    assert len(day_eps("2026-09-15")) == 1
    assert not estop.is_engaged()


def test_nonfinite_ceiling_refused(tmp_path, monkeypatch):
    """A non-finite ceiling is refused and never persisted (would silently disable Tier-2)."""
    _, _, loaded = _load(tmp_path, monkeypatch, settings={})
    loaded.module.set_fleet_ceiling(10.0)
    assert loaded.module.resolve_ceiling() == 10.0
    for bad in (float("nan"), float("inf")):
        try:
            loaded.module.set_fleet_ceiling(bad)
            raise AssertionError("expected ValueError for a non-finite fleet ceiling")
        except ValueError:
            pass
    # The earlier valid owner-pinned value is unchanged (no stray write).
    assert loaded.module.resolve_ceiling() == 10.0


def test_recon_unpriced_column_additive_migration(tmp_path, monkeypatch):
    """An existing cap_state without recon_unpriced is migrated additively (default 0), not rebuilt."""
    from plugins.plugin_storage import plugin_data_dir

    _, _, loaded = _load(tmp_path, monkeypatch, settings={})
    db_path = plugin_data_dir(PLUGIN_KEY) / "data.db"
    conn = sqlite3.connect(db_path)
    try:
        # The cap_state schema as it was BEFORE recon_unpriced existed.
        conn.execute(
            "CREATE TABLE cap_state (session_id TEXT PRIMARY KEY, "
            "effective_usd REAL NOT NULL DEFAULT 0, window_start_total REAL NOT NULL DEFAULT 0, "
            "last_evaluated_total REAL NOT NULL DEFAULT 0, last_unpriced_count INTEGER NOT NULL DEFAULT 0, "
            "budget_gen INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0, "
            "immortal INTEGER NOT NULL DEFAULT 0, platform TEXT, day_key TEXT, "
            "day_start_total REAL NOT NULL DEFAULT 0)"
        )
        conn.execute(
            "INSERT INTO cap_state (session_id, effective_usd, blocked) VALUES ('old', 4.0, 1)"
        )
        conn.commit()
    finally:
        conn.close()

    # First store access migrates in place (ALTER TABLE ADD COLUMN), no rebuild.
    state = loaded.module.store.get_state("old")
    assert state["recon_unpriced"] == 0
    assert state["effective_usd"] == 4.0
    assert state["blocked"] == 1


def test_lineage_unknown_legacy_schema_is_false_and_crash_safe(tmp_path, monkeypatch):
    """policy.lineage_unknown returns False (never raises) when state.db predates the cost_status column."""
    hermes_home, _, loaded = _load(tmp_path, monkeypatch, settings={})
    # _seed builds the pre-cost_status schema (no cost_status column on either table).
    _seed(hermes_home, sessions=[("s", None, 0.0, None), ("c", "s", 0.0, None)],
          usage=[("c", "opus", "", 0.0)])
    db = str(hermes_home / "state.db")
    assert loaded.module.policy.lineage_unknown("s", state_db_path=db) is False


def test_authoritative_unknown_boundary_failclosed_idempotent(tmp_path, monkeypatch):
    """A reconcile-only unknown row ($0, cost_status='unknown') on a descendant is a fail-closed breach, recorded once across repeated boundaries."""
    from agent import estop

    hermes_home, manager, loaded = _load(
        tmp_path, monkeypatch, settings={"profile_ceiling_usd": 100.0},
    )
    # Ceiling 100 >> the $0 the unknown row sums to, so any breach is unknown-driven,
    # not a numeric crossing. The unknown marker sits on a DESCENDANT (parent 's'),
    # proving the reconcile scans cost_status across the whole lineage.
    _seed_with_status(
        hermes_home,
        sessions=[("s", None, 0.0, None, None), ("c", "s", 0.0, None, None)],
        usage=[("c", "opus", "", 0.0, "unknown")],
    )
    assert _has(_pgd(manager, "rk", "s"), "skip")
    eps = loaded.module.episodes("s")
    assert len(eps) == 1 and eps[0]["kind"] == "unknown_pricing"
    gen = eps[0]["budgetGen"]
    assert estop.is_engaged()

    # Repeated boundary at the same unknown signal: no duplicate episode, no gen bump.
    assert _has(_pgd(manager, "rk", "s"), "skip")
    eps2 = loaded.module.episodes("s")
    assert len(eps2) == 1 and eps2[0]["budgetGen"] == gen
    estop.disengage()


def test_reported_cost_from_core_is_accrued_as_is(tmp_path, monkeypatch):
    """``reported_cost`` (core's own price for the response: a float) is the call's amount; anything else
    there is ignored and the call is priced as before (unpriced, fail-closed, for an unknown model)."""
    _, _, loaded = _load(tmp_path, monkeypatch, settings={"profile_ceiling_usd": 100.0})
    store = loaded.module.store
    usage = {"input_tokens": 17, "output_tokens": 8, "request_count": 1, "reported_cost": 4.8077e-06}
    total = loaded.module.record_api_request(
        "s-ok", "vendor/open-model-x", usage, "req-1", provider="anthropic", base_url="",
    )
    assert abs(total - 4.8077e-06) < 1e-15
    assert store.unpriced_count("s-ok") == 0
    assert loaded.module._session_stopped("s-ok", today="2026-01-01") == (False, "under")
    for n, bad in enumerate((True, "0.1", -1.0, 0.0, float("nan"), float("inf"), 5), start=2):
        sid = f"s-bad-{n}"
        loaded.module.record_api_request(
            sid, "vendor/open-model-x", dict(usage, reported_cost=bad), f"req-{n}", provider="anthropic", base_url="",
        )
        assert store.unpriced_count(sid) == 1, bad
        assert loaded.module._session_stopped(sid, today="2026-01-01") == (True, "unpriced")


def test_tier1_floor_raises_a_small_p90(tmp_path, monkeypatch):
    """settings.tier1_floor_usd raises the rolling p90 to the floor (nanoclaw's $10); no history stays inf."""
    hermes_home, _, loaded = _load(
        tmp_path, monkeypatch, settings={"p90_window_sessions": 5, "tier1_floor_usd": 10},
    )
    assert loaded.module.tier1_cap(str(hermes_home)) == float("inf")
    _seed(
        hermes_home,
        sessions=[("h1", None, 0.5, 1.7e9), ("h2", None, 2.0, 1.7e9)],
        usage=[("h1", "m", "", 0.5), ("h2", "m", "", 2.0)],
    )
    assert loaded.module.tier1_cap(str(hermes_home)) == 10.0
    _seed(hermes_home, sessions=[("h3", None, 40.0, 1.7e9)], usage=[("h3", "m", "", 40.0)])
    assert loaded.module.tier1_cap(str(hermes_home)) == 40.0


def test_the_tier2_decision_never_reads_tier1(tmp_path, monkeypatch):
    """Tier-1 is read only after the Tier-2 decision. A breach is recorded without reading it, so a failing
    Tier-1 lookup can never keep a breach from being recorded; under the ceiling the boundary does read it and
    survives its failure (no Tier-1, no escalation)."""
    hermes_home, manager, loaded = _load(
        tmp_path, monkeypatch,
        settings={"profile_ceiling_usd": 1.0, "p90_window_sessions": 5, "estop_on_breach": False},
    )
    _seed(
        hermes_home,
        sessions=[("h1", None, 2.0, 1.7e9), ("s-big", None, 5.0, None), ("s-small", None, 0.5, None)],
        usage=[("h1", "m", "", 2.0), ("s-big", "m", "", 5.0), ("s-small", "m", "", 0.5)],
    )
    reads = []

    def failing_tier1(profile_home):
        reads.append(profile_home)
        raise RuntimeError("a bad Tier-1 setting")

    monkeypatch.setattr(loaded.module, "tier1_cap", failing_tier1)
    assert _has(_pgd(manager, "rk", "s-big"), "skip")
    assert [e["kind"] for e in loaded.module.episodes("s-big")] == ["breach"]
    assert reads == [], "the Tier-2 breach path read Tier-1"
    assert not _has(_pgd(manager, "rk-small", "s-small"), "skip")
    assert len(reads) == 1, "under the ceiling the boundary must read Tier-1"
    assert loaded.module.episodes("s-small") == []


def test_an_oversized_tier1_floor_never_blocks_a_tier2_stop(tmp_path, monkeypatch):
    """A floor too large for a float (a YAML integer) is ignored (the p90 stands) and the Tier-2 breach is
    still recorded at the boundary."""
    hermes_home, manager, loaded = _load(
        tmp_path, monkeypatch,
        settings={"profile_ceiling_usd": 1.0, "p90_window_sessions": 5, "tier1_floor_usd": 10**400,
                  "estop_on_breach": False},
    )
    _seed(
        hermes_home,
        sessions=[("h1", None, 2.0, 1.7e9), ("s-big", None, 5.0, None)],
        usage=[("h1", "m", "", 2.0), ("s-big", "m", "", 5.0)],
    )
    assert loaded.module.tier1_cap(str(hermes_home)) == 2.0
    assert _has(_pgd(manager, "rk", "s-big"), "skip")
    assert [e["kind"] for e in loaded.module.episodes("s-big")] == ["breach"]


def test_reconcile_counts_a_session_row_task_once(tmp_path, monkeypatch):
    """Core accounts a prompt-cache keep-alive (task ``cache_warm``) and a voice turn (task ``voice_chat``)
    through ``usage.queue_usage``, which adds to the sessions row AND to the task's attribution row; an
    auxiliary call (``record_auxiliary_usage``) adds to its attribution row only. Written through the real
    storage interface, the reconcile counts each dollar once."""
    from persistence.conversation.usage import TokenCounts
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session, seed_usage

    hermes_home, _, loaded = _load(tmp_path, monkeypatch, settings={"profile_ceiling_usd": 100.0})
    route = {"model": "m", "billing_provider": "p", "api_call_count": 1, "input_tokens": 10}
    with open_persistence(profile_scope(home=hermes_home)) as s:
        seed_session(s, "s", "cli")
        seed_usage(s, "s", estimated_cost_usd=1.0, **route)
        seed_usage(s, "s", estimated_cost_usd=0.25, task="cache_warm", **route)
        seed_usage(s, "s", estimated_cost_usd=0.5, task="voice_chat", **route)
        s.usage.record_auxiliary_usage("s", "compression", model="m", billing_provider="p",
                                       tokens=TokenCounts(input_tokens=5), estimated_cost_usd=2.0)
    db = loaded.module._state_db_path()
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT estimated_cost_usd FROM sessions WHERE id = 's'").fetchone()[0] == 1.75
    finally:
        conn.close()
    assert abs(loaded.module.policy.reconcile_session("s", state_db_path=db) - 3.75) < 1e-12


def test_core_cost_is_accrued_as_core_priced_it(tmp_path, monkeypatch):
    """``usage.core_cost`` (the amount core priced the main-loop response at, its served and declared
    cache-write tier included; 0.0 for an included call) is the call's amount: the cap never re-prices the
    tokens, which carry no tier. Anything but a finite float >= 0 there is ignored and the call is priced
    from its tokens as before (unpriced, fail-closed, for an unknown model)."""
    _, _, loaded = _load(tmp_path, monkeypatch, settings={"profile_ceiling_usd": 100.0})
    store = loaded.module.store
    # Tokens of a 1h-tier cache write: re-priced without the tier they cost $0.37545, core booked $0.60045.
    usage = {"input_tokens": 100, "output_tokens": 10, "cache_write_tokens": 100000, "request_count": 1}
    total = loaded.module.record_api_request(
        "s-tier", "claude-sonnet-4-5", dict(usage, core_cost=0.60045), "req-1", provider="anthropic",
        base_url="https://api.anthropic.com")
    assert total == 0.60045
    total = loaded.module.record_api_request(
        "s-incl", "vendor/open-model-x", dict(usage, core_cost=0.0), "req-1", provider="custom", base_url="")
    assert total == 0.0 and store.unpriced_count("s-incl") == 0
    assert loaded.module._session_stopped("s-incl", today="2026-01-01") == (False, "under")
    for n, bad in enumerate((True, "0.1", -1.0, float("nan"), float("inf"), 5, None), start=2):
        sid = f"s-bad-{n}"
        loaded.module.record_api_request(
            sid, "vendor/open-model-x", dict(usage, core_cost=bad), f"req-{n}", provider="custom", base_url="")
        assert store.unpriced_count(sid) == 1, bad


def _warm_cap(tmp_path, monkeypatch):
    """nv-cost-cap as the active plugin manager, and a prompt-cache warmer armed on session ``s``, its route
    priced at the warmer tests' official rates."""
    from decimal import Decimal

    from agent.usage_pricing import PricingEntry
    from hermes_cli import plugins as plugins_mod
    from tests.agent.prompt_cache_lifecycle import test_warmer as tw

    _, manager, loaded = _load(tmp_path, monkeypatch, settings={"profile_ceiling_usd": 100.0})
    monkeypatch.setattr(plugins_mod, "_plugin_manager", manager)
    monkeypatch.setattr(plugins_mod, "_plugin_managers_by_home", {})
    entry = PricingEntry(**{k: Decimal(str(v)) for k, v in vars(tw._OPUS).items()}, source="official_docs_snapshot")
    monkeypatch.setattr("agent.usage_pricing.get_pricing_entry", lambda *a, **k: entry)
    monkeypatch.setattr(tw.pcw.PromptCacheWarmer, "_pricing", lambda self: tw._OPUS)
    agent = tw._agent(platform="cli")
    warmer = tw.pcw.get_prompt_cache_warmer(agent)
    assert tw._arm(agent) is None
    return loaded, agent, warmer, tw


def _calls(loaded, session_id):
    conn = loaded.module.store._conn()
    try:
        return conn.execute("SELECT api_request_id, amount_usd, priced FROM calls WHERE session_id = ?",
                            (session_id,)).fetchall()
    finally:
        conn.close()


def test_a_keep_alive_is_accrued_live_at_core_s_price(tmp_path, monkeypatch):
    """A prompt-cache keep-alive (sent from the warmer's timer, no tool hook runs) is accrued at once, at the
    price core books for it, under its own request id; an unknown price is recorded unpriced (fail-closed)."""
    loaded, agent, warmer, tw = _warm_cap(tmp_path, monkeypatch)
    tw._fire(warmer)
    ((request_id, amount, is_priced),) = _calls(loaded, "s")
    assert request_id.startswith("cache-warm-") and is_priced == 1
    assert amount == agent.session_estimated_cost_usd > 0
    assert loaded.module.session_spend("s") == amount

    from agent.usage_pricing import CostResult

    # The next reply cannot be priced (the economics still decide to warm on the known rates).
    monkeypatch.setattr(tw.pcw.PromptCacheWarmer, "_cache_costs_known", lambda self, *a: True)
    monkeypatch.setattr("agent.usage_pricing.estimate_usage_cost",
                        lambda *a, **k: CostResult(amount_usd=None, status="unknown", source="none", label="?"))
    tw._fire(warmer)
    assert loaded.module.store.unpriced_count("s") == 1
    assert loaded.module._session_stopped("s", today="2026-01-01") == (True, "unpriced")


def test_a_stopped_session_sends_no_keep_alive(tmp_path, monkeypatch):
    """The cap's llm_execution gate holds a keep-alive of a session it stopped: nothing reaches the provider,
    nothing is accrued, and warming ends."""
    loaded, agent, warmer, tw = _warm_cap(tmp_path, monkeypatch)
    loaded.module.store.set_state("s", blocked=1)
    tw._fire(warmer)
    assert agent._anthropic_client.calls == [] and _calls(loaded, "s") == []
    assert warmer.status["state"] == "inactive"


def test_a_restored_session_s_reconciled_spend_never_hides_a_live_keep_alive(tmp_path, monkeypatch):
    """A restored session whose reconciled spend ($10 in state.db) exceeds its fast-path ledger: a keep-alive
    charged before core's row lands is added on top of that spend, not hidden under it, and the row landing
    later counts it once."""
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session, seed_usage

    loaded, _agent, warmer, tw = _warm_cap(tmp_path, monkeypatch)
    hermes_home = tmp_path / "hermes-home"
    route = {"model": "m", "billing_provider": "p", "api_call_count": 1, "input_tokens": 10}
    with open_persistence(profile_scope(home=hermes_home)) as s:
        seed_session(s, "s", "cli")
        seed_usage(s, "s", estimated_cost_usd=10.0, **route)
    tw._fire(warmer)
    ((_rid, amount, _priced),) = _calls(loaded, "s")
    assert amount > 0
    # The gate before core's cache_warm row is flushed: reconciled $10 plus the live charge.
    loaded.module._session_stopped("s", today="2026-01-01")
    assert abs(loaded.module.session_spend("s") - (10.0 + amount)) < 1e-9
    with open_persistence(profile_scope(home=hermes_home)) as s:
        seed_usage(s, "s", estimated_cost_usd=amount, task="cache_warm", **route)
    loaded.module._session_stopped("s", today="2026-01-01")
    assert abs(loaded.module.session_spend("s") - (10.0 + amount)) < 1e-9


def test_a_pending_keep_alive_charge_survives_later_unrelated_durable_spend(tmp_path, monkeypatch):
    """$10 durable; keep-alive A is charged and its row is still pending; an unrelated $2 lands; keep-alive B
    is charged. Effective spend is 10 + 2 + A + B at every step (the gate's reconcile included), and stays so
    as A's and then B's rows land: each pending charge counts until its own durable row is seen."""
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session, seed_usage

    loaded, _agent, warmer, tw = _warm_cap(tmp_path, monkeypatch)
    hermes_home = tmp_path / "hermes-home"
    route = {"model": "m", "billing_provider": "p", "api_call_count": 1, "input_tokens": 10}
    with open_persistence(profile_scope(home=hermes_home)) as s:
        seed_session(s, "s", "cli")
        seed_usage(s, "s", estimated_cost_usd=10.0, **route)
    tw._fire(warmer)
    ((_rid, a, _p),) = _calls(loaded, "s")
    with open_persistence(profile_scope(home=hermes_home)) as s:
        seed_usage(s, "s", estimated_cost_usd=2.0, **route)
    loaded.module._session_stopped("s", today="2026-01-01")
    assert abs(loaded.module.session_spend("s") - (12.0 + a)) < 1e-9
    tw._fire(warmer)
    amounts = [r[1] for r in _calls(loaded, "s")]
    assert len(amounts) == 2
    b = amounts[0] + amounts[1] - a
    assert abs(loaded.module.session_spend("s") - (12.0 + a + b)) < 1e-9
    for landed in (a, b):
        with open_persistence(profile_scope(home=hermes_home)) as s:
            seed_usage(s, "s", estimated_cost_usd=landed, task="cache_warm", **route)
        loaded.module._session_stopped("s", today="2026-01-01")
        assert abs(loaded.module.session_spend("s") - (12.0 + a + b)) < 1e-9


_ROUTE = {"model": "m", "billing_provider": "p", "api_call_count": 1, "input_tokens": 10}


def _durable_session(tmp_path, monkeypatch, usd=10.0):
    """nv-cost-cap on a state.db holding ``usd`` of session ``s``'s spend, none of it keep-alives."""
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session, seed_usage

    hermes_home, _manager, loaded = _load(tmp_path, monkeypatch, settings={"profile_ceiling_usd": 100.0})
    with open_persistence(profile_scope(home=hermes_home)) as s:
        seed_session(s, "s", "cli")
        seed_usage(s, "s", estimated_cost_usd=usd, **_ROUTE)
    return hermes_home, loaded


def _land(hermes_home, usd):
    """Core's queued cache_warm usage row for one keep-alive lands in state.db."""
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_usage

    with open_persistence(profile_scope(home=hermes_home)) as s:
        seed_usage(s, "s", estimated_cost_usd=usd, task="cache_warm", **_ROUTE)


def _keep_alive(loaded, request_id, usd):
    return loaded.module._post_auxiliary_call(
        session_id="s", aux_task="cache_warm", api_request_id=request_id, usage={"core_cost": usd})


def _pending(loaded):
    conn = loaded.module.store._conn()
    try:
        return conn.execute("SELECT api_request_id FROM live_pending WHERE session_id = 's'").fetchall()
    finally:
        conn.close()


def test_keep_alive_rows_landing_out_of_order_count_each_charge_once(tmp_path, monkeypatch):
    """$10 durable; keep-alives A ($2) and B ($3) are charged; B's row lands first, then A's. Effective spend is
    $15 at every step: B's $3 landing never retires A's $2 (which left B counted twice and pinned $16)."""
    home, loaded = _durable_session(tmp_path, monkeypatch)
    assert loaded.module._refresh_effective("s") == 10.0
    assert _keep_alive(loaded, "a", 2.0) == 12.0
    assert _keep_alive(loaded, "b", 3.0) == 15.0
    _land(home, 3.0)
    assert loaded.module._refresh_effective("s") == 15.0
    _land(home, 2.0)
    assert loaded.module._refresh_effective("s") == 15.0
    assert _pending(loaded) == []


def test_a_failed_reconcile_during_a_keep_alive_charge_counts_the_pending_charges_once(tmp_path, monkeypatch):
    """$10 durable and A's $1 pending; the reconcile raises while B's $1 is charged. B settles on the last
    reconciled $10 plus both pending charges ($12), never on the effective $11 that already holds A plus both
    again ($13), and stays $12 after the reconcile recovers and as both rows land."""
    import sqlite3 as _sqlite3

    home, loaded = _durable_session(tmp_path, monkeypatch)
    assert loaded.module._refresh_effective("s") == 10.0
    assert _keep_alive(loaded, "a", 1.0) == 11.0
    real = loaded.module.policy.reconcile_session

    def locked(*a, **k):
        raise _sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(loaded.module.policy, "reconcile_session", locked)
    assert _keep_alive(loaded, "b", 1.0) == 12.0
    monkeypatch.setattr(loaded.module.policy, "reconcile_session", real)
    assert loaded.module._refresh_effective("s") == 12.0
    for usd in (1.0, 1.0):
        _land(home, usd)
        assert loaded.module._refresh_effective("s") == 12.0
    assert _pending(loaded) == []


def test_a_keep_alive_charged_while_the_durable_total_is_unreadable_retires_once_its_row_lands(tmp_path, monkeypatch):
    """The durable cache_warm total cannot be read while A's $1 is charged (the gate before the send read it):
    A stays pending, and once its row lands and the total reads again it is retired, so spend is $11 once, not
    the $12 a charge that never retires pins."""
    home, loaded = _durable_session(tmp_path, monkeypatch)
    assert loaded.module._refresh_effective("s") == 10.0  # the llm_execution gate right before the send
    real = loaded.module.policy.durable_warm_spend
    monkeypatch.setattr(loaded.module.policy, "durable_warm_spend", lambda *a, **k: None)
    assert _keep_alive(loaded, "a", 1.0) == 11.0
    _land(home, 1.0)
    assert loaded.module._refresh_effective("s") == 11.0  # still unreadable: A stays counted, once
    monkeypatch.setattr(loaded.module.policy, "durable_warm_spend", real)
    assert loaded.module._refresh_effective("s") == 11.0
    assert _pending(loaded) == []


def test_a_degraded_reconcile_read_never_hides_a_new_keep_alive_charge(tmp_path, monkeypatch):
    """The reconcile reads $10, then a degraded read returns 0.0 while A's $1 is charged: A is counted on the
    $10 already read ($11), not lost under it."""
    _home, loaded = _durable_session(tmp_path, monkeypatch)
    assert loaded.module._refresh_effective("s") == 10.0
    monkeypatch.setattr(loaded.module.policy, "reconcile_session", lambda *a, **k: 0.0)
    assert _keep_alive(loaded, "a", 1.0) == 11.0


def test_a_response_with_no_usage_is_unpriced_even_on_a_rated_model(tmp_path, monkeypatch):
    """A billed response whose usage block is missing is booked unpriced (fail-closed), never as a $0 priced row,
    on a model that has a rate; a subscription-included route stays a real $0."""
    _, manager, loaded = _load(tmp_path, monkeypatch, settings={"profile_ceiling_usd": 100.0})
    mod = loaded.module
    for usage in (None, {}):
        sid = f"s-nousage-{usage!r}"
        mod.record_api_request(sid, "claude-opus-4-5", usage, "req-1", provider="anthropic", base_url="")
        assert mod.store.unpriced_count(sid) == 1
        assert mod.session_spend(sid) == 0.0

    # Tokens present: priced as before.
    mod.record_api_request("s-tok", "claude-opus-4-5", {"input_tokens": 10, "output_tokens": 5}, "req-1",
                           provider="anthropic", base_url="")
    assert mod.store.unpriced_count("s-tok") == 0 and mod.session_spend("s-tok") > 0

    # Core's own $0 for an included call (core_cost) is still a priced $0.
    mod.record_api_request("s-inc", "claude-opus-4-5", {"core_cost": 0.0}, "req-1", provider="anthropic", base_url="")
    assert mod.store.unpriced_count("s-inc") == 0

    # Through the hook path as well.
    manager.invoke_hook("post_api_request", session_id="s-hook", model="claude-opus-4-5", provider="anthropic",
                        base_url="", api_request_id="req-h", usage=None)
    assert mod.store.unpriced_count("s-hook") == 1


def test_zero_counter_usage_is_unpriced_on_a_rated_route_but_priced_zero_on_trusted_paths(tmp_path, monkeypatch):
    """A usage block with no billable counter prices a false $0 on a rated model: unpriced. An included route
    and an explicit core_cost=0.0 stay a real, priced $0."""
    _, _manager, loaded = _load(tmp_path, monkeypatch, settings={"profile_ceiling_usd": 100.0})
    mod = loaded.module
    mod.record_api_request("s-z", "claude-opus-4-5", {"output_tokens": 0}, "r1", provider="anthropic", base_url="")
    mod.record_api_request("s-z2", "claude-opus-4-5", {"input_tokens": 0, "output_tokens": 0}, "r1",
                           provider="anthropic", base_url="")
    assert mod.store.unpriced_count("s-z") == 1 and mod.store.unpriced_count("s-z2") == 1
    mod.record_api_request("s-c", "claude-opus-4-5", {"output_tokens": 0, "core_cost": 0.0}, "r1",
                           provider="anthropic", base_url="")
    assert mod.store.unpriced_count("s-c") == 0


def test_usage_none_on_an_included_route_books_a_priced_zero(tmp_path, monkeypatch):
    from decimal import Decimal
    from unittest.mock import patch

    from agent.usage_pricing import CostResult

    _, _manager, loaded = _load(tmp_path, monkeypatch, settings={"profile_ceiling_usd": 100.0})
    mod = loaded.module
    included = CostResult(amount_usd=Decimal(0), status="included", source="none", label="included")
    with patch("agent.usage_pricing.estimate_usage_cost", return_value=included):
        mod.record_api_request("s-inc2", "m", None, "r1", provider="p", base_url="")
        mod.record_api_request("s-inc2", "m", {"output_tokens": 0}, "r2", provider="p", base_url="")
    assert mod.store.unpriced_count("s-inc2") == 0


def _stop_and_dispatch(manager, loaded, sid, request_id):
    """Spend past the cap, then one ``llm_execution`` dispatch. Returns (calls reaching the provider, response)."""
    calls = {"n": 0}

    def next_call(payload=None):
        calls["n"] += 1
        return "real"

    out = _llm_cb(manager)(
        request={"model": "claude-opus-4-5"}, next_call=next_call, session_id=sid, model="claude-opus-4-5",
        api_mode="chat_completions", provider="anthropic", base_url="", api_request_id=request_id, turn_id="t",
    )
    return calls["n"], out


def _fire_nousage(manager, sid, request_id):
    manager.invoke_hook("post_api_request", session_id=sid, model="claude-opus-4-5", provider="anthropic",
                        base_url="", api_request_id=request_id, usage=None)


def test_the_caps_own_synthetic_stop_response_books_nothing(tmp_path, monkeypatch):
    """The stop response never reached the provider: its post_api_request (usage=None) must not book an unpriced
    row, so Continue does not re-stop on it as unknown pricing. A real usage-less call right after is still unpriced,
    and a mark left by a hook that never ran is dropped by the next real dispatch under the same id."""
    _, manager, loaded = _load(tmp_path, monkeypatch, settings={"profile_ceiling_usd": 0.05})
    mod = loaded.module
    mod.record_api_request("s-syn", "claude-opus-4-5", {"core_cost": 0.075}, "spent", provider="anthropic", base_url="")
    n, out = _stop_and_dispatch(manager, loaded, "s-syn", "t:api:1")
    assert n == 0 and out is not None and out != "real"  # synthetic stop, provider not called
    _fire_nousage(manager, "s-syn", "t:api:1")
    assert mod.store.unpriced_count("s-syn") == 0
    _stopped, reason = mod._session_stopped("s-syn", today=mod._today({}), platform=None)
    assert reason != "unpriced"

    # A real usage-less call right after (a new request id) is still booked unpriced.
    _fire_nousage(manager, "s-syn", "t:api:2")
    assert mod.store.unpriced_count("s-syn") == 1

    # A stale mark (its hook never ran) is dropped by the next real dispatch under the same id, so that real
    # usage-less call is booked unpriced, not skipped.
    mod._mark_synthetic("s-free", "t:api:9")
    n2, _ = _stop_and_dispatch(manager, loaded, "s-free", "t:api:9")
    assert n2 == 1
    _fire_nousage(manager, "s-free", "t:api:9")
    assert mod.store.unpriced_count("s-free") == 1
    assert ("s-free", "t:api:9") not in mod._synthetic_ids


def _spent_stopped_session(tmp_path, monkeypatch, sid):
    _, manager, loaded = _load(tmp_path, monkeypatch, settings={"profile_ceiling_usd": 0.05})
    loaded.module.record_api_request(sid, "claude-opus-4-5", {"core_cost": 0.075}, "spent",
                                     provider="anthropic", base_url="")
    return manager, loaded


def _dispatch_with(manager, sid, **extra):
    return _llm_cb(manager)(
        request={"model": "claude-opus-4-5"}, next_call=lambda payload=None: "real", session_id=sid,
        model="claude-opus-4-5", api_mode="chat_completions", provider="anthropic", base_url="", **extra,
    )


def _booked(tmp_path, sid):
    """(priced rows, unpriced rows) the ledger holds for the session."""
    db = tmp_path / "hermes-home" / "plugin-data" / "nv-cost-cap" / "data.db"
    rows = sqlite3.connect(db).execute("select priced from calls where session_id = ?", (sid,)).fetchall()
    return sum(1 for (p,) in rows if p), sum(1 for (p,) in rows if not p)


def _is_synthetic(out):
    return out != "real" and out.choices[0].finish_reason == "stop" and out.usage is None


def test_a_cache_warm_stop_is_never_marked(tmp_path, monkeypatch):
    """The warmer never reaches post_api_request, so a mark for its stop would never be consumed. Only the
    aux_task flag counts: the warmer passes it with or without a turn id."""
    manager, loaded = _spent_stopped_session(tmp_path, monkeypatch, "s-cw")
    mod = loaded.module
    for extra in ({"api_request_id": "cache-warm-abc", "aux_task": "cache_warm"},
                  {"api_request_id": "t:api:1", "aux_task": "cache_warm", "turn_id": "t"}):
        assert _is_synthetic(_dispatch_with(manager, "s-cw", **extra))
        assert not mod._synthetic_ids


def test_a_turn_whose_request_id_looks_like_a_warmer_id_is_marked_and_books_nothing(tmp_path, monkeypatch):
    """A relay turn id starts with the session id, so a session named ``cache-warm-...`` makes a turn request id
    with the warmer prefix; the prefix must not skip the mark (the turn passes no aux_task)."""
    sid = "cache-warm-example"
    turn_id = f"{sid}:task:12345678"
    request_id = f"{turn_id}:api:3"
    manager, loaded = _spent_stopped_session(tmp_path, monkeypatch, sid)
    mod = loaded.module
    before = _booked(tmp_path, sid)
    assert _is_synthetic(_dispatch_with(manager, sid, api_request_id=request_id, turn_id=turn_id))
    assert (sid, request_id) in mod._synthetic_ids
    _fire_nousage(manager, sid, request_id)
    assert _booked(tmp_path, sid) == before == (1, 0)
    assert (sid, request_id) not in mod._synthetic_ids


def test_a_plain_turn_path_stop_is_marked_and_books_nothing(tmp_path, monkeypatch):
    manager, loaded = _spent_stopped_session(tmp_path, monkeypatch, "s-tp")
    mod = loaded.module
    assert _is_synthetic(_dispatch_with(manager, "s-tp", api_request_id="t:api:3", turn_id="t"))
    assert ("s-tp", "t:api:3") in mod._synthetic_ids
    _fire_nousage(manager, "s-tp", "t:api:3")
    assert _booked(tmp_path, "s-tp") == (1, 0) and not mod._synthetic_ids


def test_evicting_a_mark_is_logged(tmp_path, monkeypatch, caplog):
    _, _manager, loaded = _load(tmp_path, monkeypatch, settings={"profile_ceiling_usd": 100.0})
    mod = loaded.module
    mod._synthetic_ids.clear()
    with caplog.at_level("WARNING"):
        for i in range(mod._SYNTHETIC_MAX + 1):
            mod._mark_synthetic(f"s-ev-{i}", f"id-{i}")
    assert len(mod._synthetic_ids) == mod._SYNTHETIC_MAX
    assert [
        (r.levelname, r.args) for r in caplog.records if "evicted a synthetic-stop mark" in r.getMessage()
    ] == [("WARNING", (mod._SYNTHETIC_MAX, "s-ev-0"))]
    mod._synthetic_ids.clear()


def test_a_raising_log_handler_cannot_divert_an_over_cap_dispatch_to_the_provider(tmp_path, monkeypatch):
    import logging

    manager, loaded = _spent_stopped_session(tmp_path, monkeypatch, "s-lh")
    mod = loaded.module
    mod._synthetic_ids.clear()
    for i in range(mod._SYNTHETIC_MAX):
        mod._mark_synthetic("s-other", f"id-{i}")

    class Raising(logging.Handler):
        def emit(self, record):
            raise RuntimeError("handler failure")

    handler = Raising(level=logging.WARNING)
    mod.logger.addHandler(handler)
    try:
        out = _dispatch_with(manager, "s-lh", api_request_id="t:api:5", turn_id="t")  # evicts one mark
    finally:
        mod.logger.removeHandler(handler)
        mod._synthetic_ids.clear()
    assert _is_synthetic(out)  # the provider (next_call) was not reached
