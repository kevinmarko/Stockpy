"""Tests for execution/agentic_order_guard.py and .claude/hooks/guard_agentic_orders.sh.

The guard is the code-enforced PreToolUse check on Robinhood order-power tools
while an unattended agentic cycle runs (the headless coordinator has
``place_equity_order`` / ``decline_trade_approval`` pre-approved because its
``--allowedTools`` is the union of the four agents' tools). Each test builds a
real running cycle in a tmp OUTPUT_DIR with ``agentic_cycle.start_cycle`` plus
a ``preflight.json``. Fully offline: market hours are patched, no Robinhood.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

from execution import agentic_cycle as ac
from execution import agentic_order_guard as guard
from execution.receipts_store import make_dedup_key, make_ref_id

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / ".claude" / "hooks" / "guard_agentic_orders.sh"

# 10:10 ET on a Tuesday: inside regular hours.
NOW = datetime(2026, 11, 10, 15, 10, tzinfo=timezone.utc)
GEN = "2026-11-10T15:00:00+00:00"
RUN_ID = "20261110T150000Z"
BUY_COID = "c-T-buy-1"
SELL_COID = "c-X-sell-1"
PLACE = "mcp__claude_ai_Robinhood__place_equity_order"
DECLINE = "mcp__Robinhood__decline_trade_approval"


def _queue(mode="live"):
    return {"mode": mode, "generated_at": GEN, "kill_switch_active": False, "intents": [
        {"client_order_id": BUY_COID, "symbol": "T", "side": "buy", "conviction": 0.9,
         "target_notional": 100.0, "allow_place": True, "gate_allowed": True, "gate_reasons": [],
         "order_type": "limit", "limit_offset_bps": 20},
        {"client_order_id": SELL_COID, "symbol": "X", "side": "sell", "conviction": 0.8,
         "qty": 3, "allow_place": True, "gate_allowed": True, "gate_reasons": []},
    ]}


def _verdicts(mode="live"):
    return [
        {"client_order_id": BUY_COID, "symbol": "T", "side": "buy", "passed": True,
         "placeable": mode == "live", "qty": 4.0, "order_type": "limit", "limit_price": 25.05,
         "est_notional": 100.2, "reasons": []},
        {"client_order_id": SELL_COID, "symbol": "X", "side": "sell", "passed": True,
         "placeable": mode == "live", "qty": 3.0, "order_type": "market", "limit_price": None,
         "reasons": []},
        {"client_order_id": "c-V-vetoed", "symbol": "V", "side": "buy", "passed": False,
         "placeable": False, "qty": 2.0, "limit_price": None, "reasons": ["spread_too_wide"]},
    ]


ACCOUNT = "AGENTIC1"


def assemble_account_input(out: Path, account: str, *, tool="get_portfolio", name="portfolio.json") -> None:
    from execution import agentic_inputs as ai
    assert ai.capture_event({"tool_name": f"mcp__Robinhood__{tool}", "tool_input": {"account_number": account},
                             "tool_response": {"data": {"account_number": account, "total_value": "1000"}}},
                            out, now=NOW) is not None
    res = ai.assemble(RUN_ID, tool, name, where=[f"account_number={account}"], output_dir=out)
    assert "written" in res, res


def make_cycle(out: Path, *, mode="live", verdicts=None, run_blockers=(), preflight=True) -> Path:
    q = _queue(mode)
    raw = json.dumps(q, indent=1).encode("utf-8")
    out.mkdir(parents=True, exist_ok=True)
    (out / "execution_queue.json").write_bytes(raw)
    g = ac.GateResult(True, None, run_id=RUN_ID, mode=mode, n_actionable=2)
    ac.start_cycle(g, q, now=NOW, output_dir=out, raw=raw)
    run_dir = out / "agentic" / RUN_ID
    # The Risk Manager's account-scoped input, captured and assembled for the
    # Agentic account (the guard binds orders to this account).
    assemble_account_input(out, ACCOUNT)
    if preflight:
        pf = {"queue_generated_at": GEN, "run_blockers": list(run_blockers),
              "verdicts": verdicts if verdicts is not None else _verdicts(mode)}
        (run_dir / "preflight.json").write_text(json.dumps(pf), encoding="utf-8")
    return run_dir


def buy_input(**over):
    d = {"account_number": "AGENTIC1", "symbol": "T", "side": "buy", "type": "limit",
         "quantity": "4", "limit_price": "25.05", "ref_id": make_ref_id(BUY_COID),
         "time_in_force": "gfd", "market_hours": "regular_hours"}
    d.update(over)
    return {k: v for k, v in d.items() if v is not None}


def sell_input(**over):
    d = {"account_number": "AGENTIC1", "symbol": "X", "side": "sell", "type": "market",
         "quantity": "3", "ref_id": make_ref_id(SELL_COID)}
    d.update(over)
    return {k: v for k, v in d.items() if v is not None}


@contextlib.contextmanager
def env(mode="live", market=True):
    from settings import settings
    patches = [mock.patch.object(settings, "ROBINHOOD_EXECUTION_MODE", mode)]
    if isinstance(market, BaseException):
        patches.append(mock.patch("shared.market_hours.is_us_market_open_now", side_effect=market))
    else:
        patches.append(mock.patch("shared.market_hours.is_us_market_open_now", return_value=market))
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        yield


def decide(tool, tool_input, out, **kw):
    # Default to the identity Claude Code sends for the Trader subagent.
    kw.setdefault("agent_type", guard.TRADER_AGENT)
    return guard.decide(tool, tool_input, output_dir=out, now=NOW, **kw)


def code(reason: str) -> str:
    return reason.split(":", 1)[0]


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name,hit", [
    ("mcp__Robinhood__place_equity_order", True),
    ("mcp__robinhood-trading__decline_trade_approval", True),
    ("mcp__claude_ai_Robinhood__cancel_equity_order", True),
    ("mcp__Robinhood__exercise_option", True),
    ("mcp__Robinhood__place_crypto_order", True),
    ("place_equity_order", True),
    ("mcp__Robinhood__review_equity_order", False),
    ("mcp__Robinhood__get_trade_approvals", False),
    ("mcp__Vercel__cancel_deployment", False),
    ("Bash", False),
])
def test_scope(name, hit):
    assert guard.in_scope(name) is hit


def test_out_of_scope_tool_allowed_even_during_cycle(tmp_path):
    make_cycle(tmp_path)
    with env():
        assert decide("mcp__Robinhood__review_equity_order", {}, tmp_path) == (True, guard.ALLOW_OUT_OF_SCOPE)


# ---------------------------------------------------------------------------
# No running cycle
# ---------------------------------------------------------------------------

def test_no_cycle_allows_attended_placement_and_decline(tmp_path):
    with env():
        assert decide(PLACE, {"symbol": "ANY"}, tmp_path) == (True, guard.ALLOW_NO_CYCLE)
        assert decide(DECLINE, {"approval_id": "a"}, tmp_path) == (True, guard.ALLOW_NO_CYCLE)


@pytest.mark.parametrize("status", [None, "completed", "failed"])
@pytest.mark.parametrize("tool, tool_input", [(PLACE, buy_input()), (DECLINE, {"approval_id": "a"})])
def test_launched_session_may_not_order_without_a_running_cycle(tmp_path, monkeypatch, status, tool, tool_input):
    """The unattended session keeps its pre-approved order tools after it calls
    finish or fail (and before begin); the guard used to allow them all then."""
    if status is not None:
        make_cycle(tmp_path)
        path = tmp_path / "agentic" / RUN_ID / "cycle.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "status": status}))
    with env():
        assert decide(tool, tool_input, tmp_path) == (True, guard.ALLOW_NO_CYCLE)  # attended
        monkeypatch.setenv(guard.LAUNCHED_ENV, "1")
        allow, reason = decide(tool, tool_input, tmp_path)
        assert allow is False and code(reason) == guard.DENY_LAUNCHED_NO_CYCLE
        # Tools that are not order tools stay out of scope.
        assert decide("mcp__Robinhood__get_portfolio", {}, tmp_path)[0] is True


def test_launched_session_keeps_the_normal_checks_while_its_cycle_runs(tmp_path, monkeypatch):
    make_cycle(tmp_path)
    monkeypatch.setenv(guard.LAUNCHED_ENV, "1")
    with env():
        assert decide(PLACE, buy_input(), tmp_path) == (True, guard.ALLOW_CHECKS_PASSED)
        assert decide(DECLINE, {}, tmp_path)[0] is False


def test_finished_cycle_is_not_running(tmp_path):
    make_cycle(tmp_path)
    path = tmp_path / "agentic" / RUN_ID / "cycle.json"
    state = json.loads(path.read_text())
    state["status"] = "completed"
    path.write_text(json.dumps(state))
    with env():
        assert decide(DECLINE, {}, tmp_path) == (True, guard.ALLOW_NO_CYCLE)


# ---------------------------------------------------------------------------
# Running cycle: non-placement order tools
# ---------------------------------------------------------------------------

def test_decline_denied_during_cycle(tmp_path):
    make_cycle(tmp_path)
    with env():
        allow, reason = decide(DECLINE, {"account_number": "A", "approval_id": "x"}, tmp_path)
    assert not allow and code(reason) == guard.DENY_DECLINE_IN_CYCLE


@pytest.mark.parametrize("tool", ["mcp__Robinhood__cancel_equity_order", "mcp__Robinhood__place_option_order",
                                  "mcp__Robinhood__exercise_option", "mcp__Robinhood__place_crypto_order"])
def test_other_order_tools_denied_during_cycle(tmp_path, tool):
    make_cycle(tmp_path)
    with env():
        allow, reason = decide(tool, {}, tmp_path)
    assert not allow and code(reason) == guard.DENY_TOOL_IN_CYCLE


# ---------------------------------------------------------------------------
# Running cycle: place_equity_order
# ---------------------------------------------------------------------------

def test_place_allowed_for_exact_passed_verdict(tmp_path):
    make_cycle(tmp_path)
    with env():
        assert decide(PLACE, buy_input(), tmp_path) == (True, guard.ALLOW_CHECKS_PASSED)
        assert decide(PLACE, sell_input(), tmp_path) == (True, guard.ALLOW_CHECKS_PASSED)
        # Numeric strings or numbers, a smaller qty, a better limit, case differences.
        assert decide(PLACE, buy_input(quantity=3, limit_price=25.0, symbol="t", side="BUY"),
                      tmp_path)[0] is True


def test_place_allowed_for_rh_trader_subagent_and_denied_for_another(tmp_path):
    make_cycle(tmp_path)
    with env():
        assert decide(PLACE, buy_input(), tmp_path, agent_type="rh-trader")[0] is True
        allow, reason = decide(PLACE, buy_input(), tmp_path, agent_type="rh-research-scout")
    assert not allow and code(reason) == guard.DENY_NOT_TRADER


def test_review_mode_cycle_denied(tmp_path):
    make_cycle(tmp_path, mode="review")
    with env():
        allow, reason = decide(PLACE, buy_input(), tmp_path)
    assert not allow and code(reason) == guard.DENY_CYCLE_MODE


def test_settings_mode_downgrade_denied(tmp_path):
    make_cycle(tmp_path)
    with env(mode="review"):
        allow, reason = decide(PLACE, buy_input(), tmp_path)
    assert not allow and code(reason) == guard.DENY_SETTINGS_MODE


def test_vetoed_verdict_denied(tmp_path):
    make_cycle(tmp_path)
    with env():
        allow, reason = decide(PLACE, buy_input(symbol="V", type="market", limit_price=None, quantity="2",
                                                ref_id=make_ref_id("c-V-vetoed")), tmp_path)
    assert not allow and code(reason) == guard.DENY_NO_VERDICT


def test_wrong_ref_id_denied(tmp_path):
    make_cycle(tmp_path)
    with env():
        allow, reason = decide(PLACE, buy_input(ref_id="some-other-ref"), tmp_path)
        allow2, reason2 = decide(PLACE, buy_input(ref_id=make_ref_id(SELL_COID)), tmp_path)
    assert not allow and code(reason) == guard.DENY_NO_VERDICT
    # The SELL verdict's ref_id with the BUY's symbol/side.
    assert not allow2 and code(reason2) == guard.DENY_SYMBOL


def test_side_mismatch_denied(tmp_path):
    make_cycle(tmp_path)
    with env():
        allow, reason = decide(PLACE, sell_input(side="buy"), tmp_path)
    assert not allow and code(reason) == guard.DENY_SIDE


def test_qty_above_verdict_denied(tmp_path):
    make_cycle(tmp_path)
    with env():
        allow, reason = decide(PLACE, buy_input(quantity="4.5"), tmp_path)
    assert not allow and code(reason) == guard.DENY_QTY


def test_buy_limit_above_verdict_denied(tmp_path):
    make_cycle(tmp_path)
    with env():
        allow, reason = decide(PLACE, buy_input(limit_price="25.06"), tmp_path)
    assert not allow and code(reason) == guard.DENY_LIMIT_ABOVE


def test_limit_verdict_needs_limit_order(tmp_path):
    make_cycle(tmp_path)
    with env():
        a1, r1 = decide(PLACE, buy_input(type="market", limit_price=None), tmp_path)
        a2, r2 = decide(PLACE, buy_input(limit_price=None), tmp_path)
        a3, r3 = decide(PLACE, sell_input(type="limit", limit_price="1"), tmp_path)
    assert not a1 and code(r1) == guard.DENY_ORDER_TYPE
    assert not a2 and code(r2) == guard.DENY_LIMIT_MISSING
    assert not a3 and code(r3) == guard.DENY_ORDER_TYPE


def test_sell_limit_below_verdict_denied(tmp_path):
    verdicts = _verdicts()
    verdicts[1]["limit_price"] = 10.0
    make_cycle(tmp_path, verdicts=verdicts)
    with env():
        assert decide(PLACE, sell_input(type="limit", limit_price="10.00"), tmp_path)[0] is True
        allow, reason = decide(PLACE, sell_input(type="limit", limit_price="9.99"), tmp_path)
    assert not allow and code(reason) == guard.DENY_LIMIT_BELOW


@pytest.mark.parametrize("field", ["ref_id", "quantity", "symbol", "side", "type", "account_number"])
def test_missing_field_denied(tmp_path, field):
    make_cycle(tmp_path)
    inp = buy_input()
    inp.pop(field)
    with env():
        allow, reason = decide(PLACE, inp, tmp_path)
    assert not allow and reason == f"{guard.DENY_MISSING_FIELD}: {field}"


def test_dollar_amount_order_denied(tmp_path):
    make_cycle(tmp_path)
    with env():
        allow, reason = decide(PLACE, sell_input(dollar_amount="50.00"), tmp_path)
    assert not allow and code(reason) == guard.DENY_UNSUPPORTED_FIELD


def test_market_closed_denied(tmp_path):
    make_cycle(tmp_path)
    with env(market=False):
        allow, reason = decide(PLACE, buy_input(), tmp_path)
    assert not allow and code(reason) == guard.DENY_MARKET_CLOSED


def test_market_hours_error_falls_back_to_the_offline_calendar(tmp_path):
    """The FMP-backed check failing is not a deny by itself: the network-free
    NYSE calendar decides (NOW is a regular Tuesday 10:10 ET → open)."""
    make_cycle(tmp_path)
    with env(market=RuntimeError("fmp down")):
        assert decide(PLACE, buy_input(), tmp_path) == (True, guard.ALLOW_CHECKS_PASSED)
    with env(market=RuntimeError("fmp down")), \
            mock.patch("shared.market_hours.offline_us_market_open", return_value=False):
        allow, reason = decide(PLACE, buy_input(), tmp_path)
    assert not allow and reason == f"{guard.DENY_MARKET_CLOSED}: offline_calendar"


def test_market_hours_both_checks_failing_denied(tmp_path):
    make_cycle(tmp_path)
    with env(market=RuntimeError("fmp down")), \
            mock.patch("shared.market_hours.offline_us_market_open", side_effect=RuntimeError("no tz")):
        allow, reason = decide(PLACE, buy_input(), tmp_path)
    assert not allow and code(reason) == guard.DENY_MARKET_UNKNOWN


def test_slow_market_hours_read_is_bounded(tmp_path):
    """A stalled FMP read can't hold the hook past its 10 s kill: after
    MARKET_CHECK_BUDGET_S the offline calendar answers."""
    import time
    make_cycle(tmp_path)

    def _stall(_now):
        time.sleep(5)
        return True

    from settings import settings
    with mock.patch.object(settings, "ROBINHOOD_EXECUTION_MODE", "live"), \
            mock.patch.object(guard, "MARKET_CHECK_BUDGET_S", 0.2), \
            mock.patch("shared.market_hours.is_us_market_open_now", side_effect=_stall), \
            mock.patch("shared.market_hours.offline_us_market_open", return_value=False):
        t0 = time.monotonic()
        allow, reason = decide(PLACE, buy_input(), tmp_path)
        elapsed = time.monotonic() - t0
    assert not allow and reason == f"{guard.DENY_MARKET_CLOSED}: offline_calendar"
    assert elapsed < 2.0


def test_kill_switch_file_denied(tmp_path):
    make_cycle(tmp_path)
    (tmp_path / "KILL_SWITCH").write_text("halt")
    with env():
        allow, reason = decide(PLACE, sell_input(), tmp_path)
    assert not allow and code(reason) == guard.DENY_KILL_SWITCH


def test_soft_halt_blocks_buy_not_sell(tmp_path):
    make_cycle(tmp_path)
    (tmp_path / "SOFT_HALT").write_text("halt buys")
    with env():
        allow, reason = decide(PLACE, buy_input(), tmp_path)
        assert decide(PLACE, sell_input(), tmp_path) == (True, guard.ALLOW_CHECKS_PASSED)
    assert not allow and code(reason) == guard.DENY_SOFT_HALT


def test_soft_halt_unreadable_denies_buy(tmp_path):
    make_cycle(tmp_path)
    with env(), mock.patch.object(ac, "verify_queue",
                                  return_value={"ok": True, "reason": None}), \
            mock.patch("execution.kill_switch.GlobalKillSwitch.is_soft_halt_active",
                       side_effect=OSError("io")):
        allow, reason = decide(PLACE, buy_input(), tmp_path)
    assert not allow and code(reason) == guard.DENY_SOFT_HALT_UNREADABLE


def test_verify_queue_failure_denied(tmp_path):
    run_dir = make_cycle(tmp_path)
    (run_dir / "execution_queue.json").write_text("{}")  # snapshot tampered
    with env():
        allow, reason = decide(PLACE, buy_input(), tmp_path)
    assert not allow and code(reason) == guard.DENY_QUEUE_VERIFY


def test_preflight_missing_other_queue_or_blocked_denied(tmp_path):
    make_cycle(tmp_path / "a", preflight=False)
    run_b = make_cycle(tmp_path / "b")
    pf = json.loads((run_b / "preflight.json").read_text())
    pf["queue_generated_at"] = "2026-11-10T14:00:00+00:00"
    (run_b / "preflight.json").write_text(json.dumps(pf))
    make_cycle(tmp_path / "c", run_blockers=["queue_stale"])
    with env():
        a, ra = decide(PLACE, buy_input(), tmp_path / "a")
        b, rb = decide(PLACE, buy_input(), tmp_path / "b")
        c, rc = decide(PLACE, buy_input(), tmp_path / "c")
    assert not a and code(ra) == guard.DENY_PREFLIGHT_MISSING
    assert not b and code(rb) == guard.DENY_PREFLIGHT_OTHER_QUEUE
    assert not c and code(rc) == guard.DENY_PREFLIGHT_BLOCKERS


def test_already_in_placed_ledger_denied(tmp_path):
    make_cycle(tmp_path)
    rec = {"ts": NOW.isoformat(), "dedup_key": make_dedup_key("T", "buy", NOW), "symbol": "T",
           "side": "buy", "qty": 4}
    (tmp_path / "execution_placed.jsonl").write_text(json.dumps(rec) + "\n")
    with env():
        allow, reason = decide(PLACE, buy_input(), tmp_path)
        # A different symbol/side is unaffected.
        assert decide(PLACE, sell_input(), tmp_path)[0] is True
    assert not allow and code(reason) == guard.DENY_ALREADY_PLACED


def test_yesterdays_ledger_entry_does_not_block(tmp_path):
    make_cycle(tmp_path)
    rec = {"dedup_key": "2026-11-09:T:buy", "symbol": "T", "side": "buy"}
    (tmp_path / "execution_placed.jsonl").write_text(json.dumps(rec) + "\n")
    with env():
        assert decide(PLACE, buy_input(), tmp_path)[0] is True


def test_ledger_read_error_denied(tmp_path):
    make_cycle(tmp_path)
    with env(), mock.patch("execution.receipts_store.read_placed_ledger_checked",
                           return_value=([], "PermissionError: denied"), create=True):
        allow, reason = decide(PLACE, buy_input(), tmp_path)
    assert not allow and code(reason) == guard.DENY_LEDGER


def test_guard_exception_fails_closed(tmp_path):
    make_cycle(tmp_path)
    with env(), mock.patch.object(ac, "verify_queue", side_effect=RuntimeError("boom")):
        allow, reason = decide(PLACE, buy_input(), tmp_path)
    assert not allow and code(reason) == guard.DENY_GUARD_ERROR and "boom" in reason


def test_guard_exception_in_cycle_lookup_fails_closed(tmp_path):
    (tmp_path / "agentic").mkdir()   # an existing folder, so the scan reaches running_run_dir
    with mock.patch("execution.agentic_inputs.running_run_dir", side_effect=RuntimeError("scan")):
        allow, reason = decide(DECLINE, {}, tmp_path)
        assert decide("mcp__Robinhood__get_portfolio", {}, tmp_path) == (True, guard.ALLOW_OUT_OF_SCOPE)
    assert not allow and code(reason) == guard.DENY_GUARD_ERROR


def test_module_defines_no_order_submission_symbol():
    """Mirror of tests/test_pipeline_smoke.py's per-file execution-zone guard
    (this module is not on that list; keep it compliant anyway)."""
    import ast
    tree = ast.parse((REPO / "execution" / "agentic_order_guard.py").read_text(encoding="utf-8"))
    bad = [n.name for n in ast.walk(tree)
           if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
           and (n.name.startswith("place_") or n.name.endswith("_order")
                or n.name in {"submit_order", "buy_order", "sell_order"})]
    assert not bad


# ---------------------------------------------------------------------------
# Hook CLI
# ---------------------------------------------------------------------------

def _run_cli(event, out: Path) -> str:
    stdin = io.StringIO(event if isinstance(event, str) else json.dumps(event))
    stdout = io.StringIO()
    with mock.patch("sys.stdin", stdin), mock.patch("sys.stdout", stdout), \
            mock.patch.object(guard, "_now", return_value=NOW), \
            mock.patch("execution.agentic_inputs._now", return_value=NOW):
        assert guard.main(["--output-dir", str(out), "hook"]) == 0
    return stdout.getvalue()


def test_cli_prints_deny_json(tmp_path):
    make_cycle(tmp_path)
    with env():
        text = _run_cli({"tool_name": DECLINE, "tool_input": {"approval_id": "x"}}, tmp_path)
    payload = json.loads(text)
    hso = payload["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse" and hso["permissionDecision"] == "deny"
    assert guard.DENY_DECLINE_IN_CYCLE in hso["permissionDecisionReason"]
    log = (tmp_path / "agentic" / guard.GUARD_LOG_FILENAME).read_text().splitlines()
    assert json.loads(log[-1])["allow"] is False


def test_cli_prints_nothing_on_allow(tmp_path):
    make_cycle(tmp_path)
    with env():
        assert _run_cli({"tool_name": PLACE, "tool_input": buy_input(), "agent_type": "rh-trader"},
                        tmp_path) == ""
        assert _run_cli({"tool_name": "mcp__Robinhood__get_portfolio", "tool_input": {}}, tmp_path) == ""


def test_cli_unreadable_input_denies(tmp_path):
    payload = json.loads(_run_cli("not json", tmp_path))
    assert payload["hookSpecificOutput"]["permissionDecision"] == "deny"


# ---------------------------------------------------------------------------
# Shell hook (fail closed) and registration
# ---------------------------------------------------------------------------

def _deny_from(proc) -> str:
    payload = json.loads(proc.stdout)
    assert payload["hookSpecificOutput"]["permissionDecision"] == "deny"
    return payload["hookSpecificOutput"]["permissionDecisionReason"]


def _hook_copy(tmp_path: Path) -> Path:
    """A copy of the hook in a fake repo with no .venv and no git."""
    root = tmp_path / "fake_repo"
    (root / ".claude" / "hooks").mkdir(parents=True)
    dst = root / ".claude" / "hooks" / HOOK.name
    shutil.copy2(HOOK, dst)
    return dst


def _bash_env(tmp_path: Path) -> dict:
    e = dict(os.environ)
    e["GIT_CEILING_DIRECTORIES"] = str(tmp_path)  # git must not find the real repo above
    return e


needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


@needs_bash
def test_shell_hook_denies_when_no_interpreter(tmp_path):
    hook = _hook_copy(tmp_path)
    proc = subprocess.run(["bash", str(hook)], input=json.dumps({"tool_name": PLACE, "tool_input": {}}),
                          capture_output=True, text=True, check=False, timeout=30, env=_bash_env(tmp_path))
    assert proc.returncode == 2
    assert "no .venv/bin/python3" in _deny_from(proc)


@needs_bash
@pytest.mark.parametrize("body,needle", [
    ("exit 1", "guard process failed (exit 1)"),
    ("echo not-a-decision", "guard printed no decision"),
])
def test_shell_hook_denies_when_python_fails(tmp_path, body, needle):
    hook = _hook_copy(tmp_path)
    py = hook.parent.parent.parent / ".venv" / "bin" / "python3"
    py.parent.mkdir(parents=True)
    py.write_text(f"#!/usr/bin/env bash\ncat >/dev/null\n{body}\n")
    py.chmod(0o755)
    proc = subprocess.run(["bash", str(hook)], input="{}", capture_output=True, text=True, check=False,
                          timeout=30, env=_bash_env(tmp_path))
    assert proc.returncode == 2
    assert needle in _deny_from(proc)


@needs_bash
def test_shell_hook_passes_python_output_through(tmp_path):
    hook = _hook_copy(tmp_path)
    py = hook.parent.parent.parent / ".venv" / "bin" / "python3"
    py.parent.mkdir(parents=True)
    deny = json.dumps(guard.deny_payload("x"))
    py.write_text("#!/usr/bin/env bash\ncat >/dev/null\nprintf '%s\\n' '" + deny + "'\n")
    py.chmod(0o755)
    proc = subprocess.run(["bash", str(hook)], input="{}", capture_output=True, text=True, check=False,
                          timeout=30, env=_bash_env(tmp_path))
    assert proc.returncode == 0 and json.loads(proc.stdout) == json.loads(deny)


@needs_bash
@pytest.mark.skipif(not (REPO / ".venv" / "bin" / "python3").exists(), reason="needs the repo .venv")
def test_real_shell_hook_allows_out_of_scope_and_no_cycle(tmp_path):
    e = dict(os.environ)
    e["OUTPUT_DIR"] = str(tmp_path)
    for tool in ("mcp__Robinhood__get_portfolio", DECLINE):
        proc = subprocess.run(["bash", str(HOOK)], input=json.dumps({"tool_name": tool, "tool_input": {}}),
                              capture_output=True, text=True, check=False, timeout=60, cwd=str(REPO), env=e)
        assert proc.returncode == 0 and proc.stdout == "", (tool, proc.stdout, proc.stderr)


def test_hook_registered_for_robinhood_order_tools_only():
    cfg = json.loads((REPO / ".claude" / "settings.json").read_text())
    entries = [e for e in cfg["hooks"]["PreToolUse"]
               if any("guard_agentic_orders.sh" in h.get("command", "") for h in e["hooks"])]
    assert len(entries) == 1
    hook = entries[0]["hooks"][0]
    assert hook.get("onFailure") == "block" and 10 <= hook.get("timeout", 0) <= 30
    pat = re.compile(entries[0]["matcher"])
    for server in ("robinhood-trading", "Robinhood", "claude_ai_Robinhood"):
        for tool in ("place_equity_order", "decline_trade_approval", "cancel_equity_order",
                     "exercise_option", "place_option_order"):
            assert pat.search(f"mcp__{server}__{tool}"), (server, tool)
    for name in ("mcp__Robinhood__review_equity_order", "mcp__Robinhood__get_trade_approvals",
                 "mcp__investyo__get_regime_status", "mcp__Vercel__cancel_deployment", "Bash", "Edit"):
        assert not pat.search(name), name
