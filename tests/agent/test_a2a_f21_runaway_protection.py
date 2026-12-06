"""A2A-F21 runaway protection — hermetic proof of the native guardrails a CONFIGURE row turns on.

Node ids join the ADR criteria mechanically: test_ac_a2a_f21_<n> <-> AC-A2A-F21-<n>.
The live criterion AC-A2A-F21-5 has no function here (its artifact is
tests/e2e-scenarios/A2A-F21/AC-A2A-F21-5.md). No network; nothing written under ~/.hermes.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent.tool_guardrails import (
    STALL_GUARD_IDENTICAL_CALL_THRESHOLD,
    ToolCallGuardrailConfig,
    ToolCallGuardrailController,
    is_stall_guard_repeatable,
)


@pytest.mark.parametrize("hard_stop_enabled", [True, False], ids=["hard_stop_enabled", "hard_stop_disabled"])
def test_ac_a2a_f21_1(hard_stop_enabled):
    """With hard_stop_enabled: true and a low hard_stop_after.exact_failure, an identical failing tool call is refused before its next execution; with the stock default false the same sequence is warned and, past the stock exact_failure cap, refused too, but the turn is never halted. The flag itself is what halts a run of distinct failures: with hard_stop_after.same_tool_failure 2, two different failing web_search calls halt the turn exactly when hard_stop_enabled is true, and through the executor the tool then runs only twice.

    Since v0.23.6 (upstream f398febd545) the exact-args breaker answers a ``steer``: the replay does
    not run (``allows_execution`` is False, and ``agent/tool_executor.py`` refuses any non-allowing
    decision) and the turn goes on with the steer in the tool result. That breaker fires on every
    platform whatever ``hard_stop_enabled`` says, so the protection is stricter than the old block."""
    args = {"cmd": "sh -c 'echo boom; exit 1'"}
    fail = '{"error": "boom", "exit_code": 1}'

    configured = ToolCallGuardrailController(
        ToolCallGuardrailConfig.from_mapping(
            {
                "hard_stop_enabled": True,
                "warn_after": {"exact_failure": 2},
                "hard_stop_after": {"exact_failure": 2},
            }
        )
    )
    assert configured.before_call("terminal", args).action == "allow"
    configured.after_call("terminal", args, fail, failed=True)
    assert configured.before_call("terminal", args).action == "allow"
    configured.after_call("terminal", args, fail, failed=True)
    refused = configured.before_call("terminal", args)
    assert refused.allows_execution is False, "configured hard_stop_enabled did not circuit-break the runaway"
    assert refused.action == "steer"
    assert refused.code == "repeated_exact_failure_steer"

    # Negative control: the stock default (hard_stop_enabled false) must still WARN and never
    # HALT the turn -- asserting the warn defeats a regression that silently drops warnings.
    default = ToolCallGuardrailController(ToolCallGuardrailConfig.from_mapping({}))
    assert default.config.hard_stop_enabled is False
    after_actions = []
    for _ in range(default.config.exact_failure_block_after):
        assert default.before_call("terminal", args).action == "allow"
        after_actions.append(default.after_call("terminal", args, fail, failed=True).action)
    assert "warn" in after_actions, "warnings must still fire when hard stops are disabled"
    assert "block" not in after_actions and "halt" not in after_actions, (
        "stock default must never halt the turn -- config is what turns warn into a hard stop"
    )
    # The stock default also refuses the replay past its exact_failure cap, as a steer that
    # leaves the turn running: no halt decision is recorded.
    replay = default.before_call("terminal", args)
    assert replay.allows_execution is False
    assert replay.action == "steer" and replay.code == "repeated_exact_failure_steer"
    assert replay.should_halt is False and default.halt_decision is None

    # The exact-args steer above fires whatever the flag says; the flag's own effect is the
    # same_tool_failure halt over DIFFERENT arguments.
    flag_config = {"hard_stop_enabled": hard_stop_enabled, "hard_stop_after": {"same_tool_failure": 2}}
    flagged = ToolCallGuardrailController(ToolCallGuardrailConfig.from_mapping(flag_config))
    first = flagged.after_call("web_search", {"query": "q1"}, fail, failed=True)
    assert first.should_halt is False
    decision = flagged.after_call("web_search", {"query": "q2"}, fail, failed=True)
    assert decision.should_halt is hard_stop_enabled
    assert (flagged.halt_decision is not None) is hard_stop_enabled
    if hard_stop_enabled:
        assert decision.code == "same_tool_failure_halt"

    # Through the executor: three distinct failing searches; the halt stops the turn after two.
    from tests.agent.test_tool_call_guardrail_runtime import _make_agent, _run_scripted_calls

    agent = _make_agent("web_search", config={"tool_loop_guardrails": flag_config})
    out, executed, _ = _run_scripted_calls(
        agent, "web_search", [{"query": f"q{i}"} for i in range(1, 4)], fail)
    assert executed == (2 if hard_stop_enabled else 3)
    assert (out.get("turn_exit_reason") == "guardrail_halt") is hard_stop_enabled


def test_ac_a2a_f21_2():
    """The native identical-tool-call breaker appends an observational loop-breaker notice on the 3rd consecutive identical call+result, while a poller-exempt tool and a changed result get no notice."""
    ctrl = ToolCallGuardrailController()
    args = {"target": "peer-b", "message": "ack"}
    result = '{"status": "sent"}'
    assert ctrl.observe_call("message_agent", args, result).notice is None
    assert ctrl.observe_call("message_agent", args, result).notice is None
    notice = ctrl.observe_call("message_agent", args, result).notice
    assert notice is not None and isinstance(notice, str) and notice.strip(), (
        "identical-call breaker did not fire on the 3rd consecutive identical call"
    )
    assert STALL_GUARD_IDENTICAL_CALL_THRESHOLD == 3

    # Negative control A: a poller-exempt tool never gets the loop-breaker notice.
    assert is_stall_guard_repeatable("process_manage") is True
    poller = ToolCallGuardrailController()
    for _ in range(5):
        assert poller.observe_call("process_manage", {"pid": 42}, '{"running": true}').notice is None

    # Negative control B: a call whose result changes each time is not an identical repeat.
    changing = ToolCallGuardrailController()
    for i in range(5):
        assert changing.observe_call("web_search", {"q": "x"}, f'{{"n": {i}}}').notice is None


def test_ac_a2a_f21_3(tmp_path, monkeypatch):
    """The kanban.failure_limit circuit-breaker auto-blocks a task once its consecutive-failure count reaches the configured limit, and leaves it un-blocked below the limit."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="a2a-f21 runaway reproducer")
        kb.claim_task(conn, tid)

        # Negative control: one failure of a limit of two does not trip the breaker.
        tripped_1 = kb._record_task_failure(conn, tid, "boom-1", outcome="crashed", failure_limit=2)
        assert tripped_1 is False
        assert kb.get_task(conn, tid).status != "blocked"

        tripped_2 = kb._record_task_failure(conn, tid, "boom-2", outcome="crashed", failure_limit=2)
        assert tripped_2 is True, "circuit-breaker did not trip at the configured failure_limit"
        assert kb.get_task(conn, tid).status == "blocked"


def _blocks(text: str) -> list[str]:
    """Match units: each Markdown table row is its own block; other paragraphs are line-joined.

    Splitting only on blank lines would make a whole table one block, letting terms in
    unrelated rows falsely co-occur — so table rows are separated here.
    """
    blocks: list[str] = []
    for paragraph in text.split("\n\n"):
        lines = [line.strip().lower() for line in paragraph.splitlines() if line.strip()]
        table_rows = [line for line in lines if line.startswith("|")]
        if table_rows:
            blocks.extend(table_rows)
        elif lines:
            blocks.append(" ".join(lines))
    return blocks


def test_ac_a2a_f21_4():
    """The guardrail documentation states the managed-scope-pinned fleet config and maps each NanoClaw runaway behaviour to its honest Hermes landing, including that echo-drop's message-level suppression is not fully native."""
    repo_root = Path(__file__).resolve().parents[2]
    config_md = repo_root / "website" / "docs" / "user-guide" / "configuration.md"
    docker_md = repo_root / "website" / "docs" / "user-guide" / "docker.md"
    assert config_md.exists() and docker_md.exists(), "guardrail doc pages are missing"

    blocks = _blocks(config_md.read_text(encoding="utf-8")) + _blocks(docker_md.read_text(encoding="utf-8"))

    def co_occurs_all(*terms: str) -> bool:
        ts = [t.lower() for t in terms]
        return any(all(t in blk for t in ts) for blk in blocks)

    assert co_occurs_all("managed scope", "tool_loop_guardrails", "kanban.failure_limit"), (
        "the fleet runaway config is not documented as pinned in managed scope"
    )
    assert co_occurs_all("hard_stop_enabled: true", "failure_limit"), (
        "the pinned fleet guardrail config (hard_stop_enabled: true + failure_limit) is not documented together"
    )
    # echo-drop's landing must be stated HONESTLY: the identical-call breaker is only a
    # partial mitigation, so the block must carry the not-shipped/deferred caveat.
    assert co_occurs_all("echo-drop", "identical-call", "deferred") or co_occurs_all(
        "echo-drop", "identical-call", "not shipped"
    ), "echo-drop's landing must state that its message-level suppression is deferred / not shipped"
    mappings = [
        ("bounced-a2a", "cross-gateway"),
        ("runaway card", "cost"),
        ("a2a_max_pingpong_turns", "not rendered"),
    ]
    unmapped = [pair for pair in mappings if not co_occurs_all(*pair)]
    assert not unmapped, f"NanoClaw runaway behaviours not mapped to their landing together: {unmapped}"
