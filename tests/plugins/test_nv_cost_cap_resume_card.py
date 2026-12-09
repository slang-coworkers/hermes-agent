"""COST-F30.b resume-card hardening, beyond the acceptance criteria.

Reuses the acceptance module's real-discovery fixture (isolated HOME, empty bundled dir, real
``agent.estop`` with a spied ``disengage``, recorded ``send_message_tool``) so every case runs the
plugin as loaded on a stock tree.
"""

import pathlib

import pytest

from tests.plugins.test_nv_cost_cap_resume_card_acceptance import (
    NOTICE_TAIL,
    _approve,
    _card,
    _decisions,
    _messages,
    _new_stop,
    _own_sp,
)

# The acceptance module's `env` fixture, registered by module rather than imported by name: an
# imported fixture is shadowed by every test parameter that requests it.
pytest_plugins = ["tests.plugins.test_nv_cost_cap_resume_card_acceptance"]


def test_money_read_unavailable_keeps_stop(env):
    """With state.db gone, the spend readers degrade to "no new spend"; Approve must treat the session as open."""
    card = _new_stop(env, "s-noread", blocked=False)
    (env.home / "state.db").unlink()
    before = _own_sp(env).read_bytes()
    res = _approve(env, card["card_id"])
    assert res["ok"] is False and res["reason"] == "money-block-active", res
    assert "s-noread" in res["text"]
    assert _card(env, card["card_id"])["status"] == "pending"
    assert _own_sp(env).read_bytes() == before and env.disengage_calls == []


def test_interrupt_during_disengage_still_records_the_resume(env):
    """A disengage() that outlives the interrupted-after window still lands as approved, with its notice."""
    resume = env.mod.resume
    card = _new_stop(env, "s-slow", blocked=False)
    t0 = resume._clock()
    spy = env.estop.disengage

    def _slow(*a, **k):
        env.monkeypatch.setattr(resume, "_clock", lambda: t0 + resume.INTERRUPTED_AFTER_SECONDS + 30)
        env.mod.reconcile_once()
        assert _card(env, card["card_id"])["status"] == "interrupted"
        return spy(*a, **k)

    env.monkeypatch.setattr(env.estop, "disengage", _slow)
    res = _approve(env, card["card_id"])
    assert res["ok"] is True and res["reason"] == "resumed", res
    assert len(env.disengage_calls) == 1 and not _own_sp(env).exists()
    assert _card(env, card["card_id"])["status"] == "approved"
    assert [d["decision"] for d in _decisions(env, card["card_id"])] == ["attempt", "interrupted", "approve"]
    assert len([m for m in _messages(env) if NOTICE_TAIL in m]) == 1


def test_post_lift_probe_failure_still_records_the_resume(env):
    """A failing existence probe after a real lift must not turn the resume into a reported failure."""
    card = _new_stop(env, "s-probe-err", blocked=False)
    candidates = set(card["candidates"])
    spy = env.estop.disengage
    real_exists = pathlib.Path.exists

    def _exists(self, *a, **k):
        if str(self) in candidates:
            raise PermissionError("stat denied")
        return real_exists(self, *a, **k)

    def _lift_then_break_stat(*a, **k):
        out = spy(*a, **k)
        env.monkeypatch.setattr(pathlib.Path, "exists", _exists)
        return out

    env.monkeypatch.setattr(env.estop, "disengage", _lift_then_break_stat)
    res = _approve(env, card["card_id"])
    env.monkeypatch.setattr(pathlib.Path, "exists", real_exists)
    assert res["ok"] is True and res["reason"] == "resumed", res
    assert _card(env, card["card_id"])["status"] == "approved"
    approve = [d for d in _decisions(env, card["card_id"]) if d["decision"] == "approve"]
    assert len(approve) == 1 and all(e["present"] is None for e in approve[0]["outcome"]["after"])
    assert len([m for m in _messages(env) if NOTICE_TAIL in m]) == 1


def test_money_reader_fails_after_preflight_keeps_stop(env):
    """state.db opens and lists sessions, but the spend columns are unreadable: Approve treats the session as open."""
    import sqlite3

    card = _new_stop(env, "s-badschema", blocked=False)
    db = env.home / "state.db"
    db.unlink()
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT)")
        conn.execute("INSERT INTO sessions (id) VALUES ('s-badschema')")
        conn.commit()
    finally:
        conn.close()
    before = _own_sp(env).read_bytes()
    res = _approve(env, card["card_id"])
    assert res["ok"] is False and res["reason"] == "money-block-active", res
    assert _card(env, card["card_id"])["status"] == "pending"
    assert _own_sp(env).read_bytes() == before and env.disengage_calls == []


def test_exhausted_notice_warning_says_the_stop_was_lifted(env, caplog):
    """A post-resume notice that used all its attempts warns that the stop WAS lifted, never that it was kept."""
    import json
    import logging

    import gateway.outbound.send as smt

    env.monkeypatch.setattr(smt, "send_message_tool", lambda args, **k: json.dumps(
        {"error": "down"} if NOTICE_TAIL in args.get("message", "") else {"success": True}))
    card = _new_stop(env, "s-notice-down", blocked=False)
    with caplog.at_level(logging.WARNING):
        assert _approve(env, card["card_id"])["reason"] == "resumed"
        for _ in range(3):
            env.mod.resume.drain_outbox_once()
    final = [r.getMessage() for r in caplog.records
             if card["card_id"] in r.getMessage() and "delivering notice" in r.getMessage()]
    assert len(final) == 1, [r.getMessage() for r in caplog.records]
    assert "WAS lifted" in final[0] and "stop is kept" not in final[0], final[0]



@pytest.mark.parametrize("caller", ["launch_process_env", "legacy_secret_scope", "bound_scope"])
def test_a_drain_sends_each_card_under_its_own_profile_s_credentials(env, caller):
    """The drain sends through core's send engine, which resolves the outbound credentials: each profile's
    outbox is drained bound to that profile (home, secrets and terminal policy together), never with the
    credentials of whoever started the drain. Two profiles with different outbound credentials: a drain
    started from the launch profile (its credential in the process environment, no scope bound), under a
    legacy secret scope, or bound to the approver profile sends the costbot card with costbot's credential."""
    import json

    import gateway.outbound.send as smt
    from agent.runtime_scope import bind_profile_scope
    from agent.secret_scope import get_secret, reset_secret_scope, set_secret_scope
    from hermes_constants import get_hermes_home

    (env.home / ".env").write_text("SLACK_BOT_TOKEN=test-cred-costbot\n", encoding="utf-8")
    (env.approver_home / ".env").write_text("SLACK_BOT_TOKEN=test-cred-approver\n", encoding="utf-8")
    env.monkeypatch.setattr(env.mod.resume, "kick_drain", lambda: None)  # the drain below is the only one
    seen = []
    env.monkeypatch.setattr(smt, "send_message_tool", lambda args, **k: seen.append(
        (get_secret("SLACK_BOT_TOKEN"), str(get_hermes_home()))) or json.dumps({"success": True}))
    _new_stop(env, "s-two-profiles", blocked=True)
    # The drain runs in the approver's process: its home is the process home, its credential the environment's.
    env.monkeypatch.setenv("HERMES_HOME", str(env.approver_home))
    env.monkeypatch.setenv("SLACK_BOT_TOKEN", "test-cred-approver")
    if caller == "bound_scope":
        with bind_profile_scope(env.approver_home):
            assert env.mod.resume.drain_outbox_once() == 1
    elif caller == "legacy_secret_scope":
        token = set_secret_scope({"SLACK_BOT_TOKEN": "test-cred-approver"}, profile_home=str(env.approver_home))
        try:
            assert env.mod.resume.drain_outbox_once() == 1
        finally:
            reset_secret_scope(token)
    else:
        assert env.mod.resume.drain_outbox_once() == 1
    assert seen == [("test-cred-costbot", str(env.home))]


def test_a_hosted_kick_leaves_the_card_to_the_local_drain_loop(env):
    """A hosted caller may not bind a local profile, so its kick claims nothing and the card stays pending;
    the gateway's drain loop, even when a hosted dispatch started it (its task copies that context), runs
    each pass in its own context and delivers the card exactly once."""
    import asyncio

    from hermes_scope import Principal, Scope, pop_state, push_state

    real_kick = env.mod.resume.kick_drain
    env.monkeypatch.setattr(env.mod.resume, "kick_drain", lambda: None)  # the enqueue below queues only
    card = _new_stop(env, "s-hosted-kick", blocked=True)
    assert [r["status"] for r in env.mod.store.resume_outbox()] == ["pending"]
    hosted = Scope("acme", "agent-7", Principal("u1"), owner=Principal("u1"), can_administer=True)
    token = push_state(scope=hosted)
    try:
        real_kick()
        assert env.mod.resume.drain_outbox_once() == 0
        assert [r["status"] for r in env.mod.store.resume_outbox()] == ["pending"]
        assert not any(card["card_id"] in m for m in _messages(env))
        assert asyncio.run(env.mod._drain_pass()) == 1
        assert asyncio.run(env.mod._drain_pass()) == 0
    finally:
        pop_state(token)
    assert [r["status"] for r in env.mod.store.resume_outbox()] == ["sent"]
    assert sum(card["card_id"] in m for m in _messages(env)) == 1


def test_the_drain_binds_each_profile_through_the_published_outbound_seam():
    """The per-profile bind goes through core's published outbound seam
    (``gateway.outbound.send.profile_outbound_scope``), never a private core import, so the plugin imports
    nothing ``hermes plugins validate`` warns on for it."""
    from pathlib import Path

    from hermes_cli.plugin_validate_private_imports import is_public_import, private_import_findings

    plugin_dir = Path(__file__).resolve().parents[2] / "plugins" / "nv-cost-cap"
    assert is_public_import("gateway.outbound.send", "profile_outbound_scope")
    assert [f for f in private_import_findings(plugin_dir) if "runtime_scope" in f] == []
