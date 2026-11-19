"""The order guard's open issues, closed (plan:
.claude/agentic_order_guard_open_issues_implementation_plan.md).

1. Only the rh-trader subagent may place during a cycle. Measured 2026-11-18:
   Claude Code sends ``agent_type: "rh-trader"`` for it and none for the
   top-level session, where the headless coordinator runs.
2. The order's account must be the account this run's preflight inputs were
   read from (verified assembled captures).
3. The FMP market-hours read is time-boxed (covered in
   tests/test_agentic_order_guard.py's market-hours tests).
4. A cycle state that can't be read denies instead of reading as "no cycle".
Fully offline; reuses the main guard test's real-cycle fixture.
"""
from __future__ import annotations

import json

from execution import agentic_order_guard as guard
from tests.test_agentic_order_guard import (
    ACCOUNT, DECLINE, PLACE, RUN_ID, assemble_account_input, buy_input, code, decide, env, make_cycle,
)


# --- 1. identity ---------------------------------------------------------------

def test_top_level_session_without_agent_type_cannot_place(tmp_path):
    make_cycle(tmp_path)
    with env():
        allow, reason = decide(PLACE, buy_input(), tmp_path, agent_type=None)
    assert not allow and code(reason) == guard.DENY_NOT_TRADER
    assert "top-level session" in reason


def test_trader_identity_forms_accepted(tmp_path):
    make_cycle(tmp_path)
    with env():
        assert decide(PLACE, buy_input(), tmp_path, agent_type="rh-trader")[0] is True
        assert decide(PLACE, buy_input(), tmp_path, agent_type="plugin:rh-trader")[0] is True
        for other in ("rh-risk-manager", "general-purpose", "rh-trader-x", ""):
            allow, reason = decide(PLACE, buy_input(), tmp_path, agent_type=other)
            assert not allow and code(reason) == guard.DENY_NOT_TRADER, other


def test_decline_is_denied_whoever_asks(tmp_path):
    make_cycle(tmp_path)
    for agent in (None, "rh-trader"):
        allow, reason = decide(DECLINE, {"approval_id": "x"}, tmp_path, agent_type=agent)
        assert not allow and code(reason) == guard.DENY_DECLINE_IN_CYCLE


def test_identity_is_not_required_when_no_cycle_runs(tmp_path):
    """The attended path (no cycle) is unchanged: the top-level session may place."""
    assert decide(PLACE, buy_input(), tmp_path, agent_type=None) == (True, guard.ALLOW_NO_CYCLE)


# --- 2. the Agentic account ------------------------------------------------------

def test_order_to_another_account_denied(tmp_path):
    make_cycle(tmp_path)
    with env():
        allow, reason = decide(PLACE, buy_input(account_number="MAIN999"), tmp_path)
    assert not allow and code(reason) == guard.DENY_ACCOUNT
    assert "MAIN999" not in reason and ACCOUNT not in reason   # account numbers are never logged


def test_no_assembled_account_input_denied(tmp_path):
    run_dir = make_cycle(tmp_path)
    (run_dir / "inputs" / ".assembled.json").unlink()
    with env():
        allow, reason = decide(PLACE, buy_input(), tmp_path)
    assert not allow and code(reason) == guard.DENY_ACCOUNT_UNKNOWN


def test_hand_edited_account_input_denied(tmp_path):
    run_dir = make_cycle(tmp_path)
    p = run_dir / "inputs" / "portfolio.json"
    p.write_text(json.dumps({"data": {"account_number": ACCOUNT, "total_value": "999999"}}))
    with env():
        allow, reason = decide(PLACE, buy_input(), tmp_path)
    assert not allow and code(reason) == guard.DENY_ACCOUNT_UNKNOWN
    assert "modified after assemble" in reason


def test_inputs_from_two_accounts_denied(tmp_path):
    make_cycle(tmp_path)
    assemble_account_input(tmp_path, "OTHER2", tool="get_equity_positions", name="positions.json")
    with env():
        allow, reason = decide(PLACE, buy_input(), tmp_path)
    assert not allow and code(reason) == guard.DENY_ACCOUNT_UNKNOWN and "disagree" in reason


def test_several_inputs_for_the_same_account_allowed(tmp_path):
    make_cycle(tmp_path)
    assemble_account_input(tmp_path, ACCOUNT, tool="get_equity_positions", name="positions.json")
    assemble_account_input(tmp_path, ACCOUNT, tool="get_equity_orders", name="open_orders.json")
    with env():
        assert decide(PLACE, buy_input(), tmp_path) == (True, guard.ALLOW_CHECKS_PASSED)


def test_account_from_captures_even_without_where(tmp_path):
    """assemble allows no --where when every capture is one account; the guard
    reads the account from the verified captures themselves."""
    from execution import agentic_inputs as ai
    from tests.test_agentic_order_guard import NOW
    run_dir = make_cycle(tmp_path)
    (run_dir / "inputs" / ".assembled.json").unlink()
    (run_dir / "inputs" / "portfolio.json").unlink()
    ai.capture_event({"tool_name": "mcp__Robinhood__get_equity_positions",
                      "tool_input": {"account_number": ACCOUNT}, "tool_response": {"data": {"positions": []}}},
                     tmp_path, now=NOW)
    assert "written" in ai.assemble(RUN_ID, "get_equity_positions", "positions.json", output_dir=tmp_path)
    with env():
        assert decide(PLACE, buy_input(), tmp_path) == (True, guard.ALLOW_CHECKS_PASSED)


# --- 4. unreadable cycle state ------------------------------------------------------

def test_unlistable_agentic_folder_denies_order_tools(tmp_path):
    (tmp_path / "agentic").write_text("not a folder")   # exists, can't be listed
    for tool in (PLACE, DECLINE):
        allow, reason = decide(tool, buy_input(), tmp_path)
        assert not allow and code(reason) == guard.DENY_CYCLE_STATE_UNKNOWN
    assert decide("mcp__Robinhood__get_portfolio", {}, tmp_path) == (True, guard.ALLOW_OUT_OF_SCOPE)


def test_corrupt_recent_cycle_json_denies(tmp_path):
    run_dir = make_cycle(tmp_path)
    (run_dir / "cycle.json").write_text("{not json")
    allow, reason = decide(PLACE, buy_input(), tmp_path)
    assert not allow and code(reason) == guard.DENY_CYCLE_STATE_UNKNOWN and RUN_ID in reason


def test_corrupt_old_cycle_json_does_not_block_forever(tmp_path):
    old = tmp_path / "agentic" / "20260101T150000Z"
    old.mkdir(parents=True)
    (old / "cycle.json").write_text("{not json")
    assert decide(PLACE, buy_input(), tmp_path, agent_type=None) == (True, guard.ALLOW_NO_CYCLE)


def test_no_agentic_folder_is_no_cycle(tmp_path):
    assert decide(DECLINE, {}, tmp_path) == (True, guard.ALLOW_NO_CYCLE)
