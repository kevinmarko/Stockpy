"""Robinhood queue builder: ``max_order_rate`` is not applied while building the queue
(spread-refresh PR, 2026-12-01).

Live evidence: ~22 ``PRE-TRADE GATE BLOCKED [max_order_rate]: 10 orders in past 60 s`` lines per
cycle. One shared ``PreTradeRiskGate`` evaluated every queue intent in a tight loop and
``max_order_rate_check`` counted each evaluation as a submitted order, so intents 11+ always got
``allow_place=false``. The builder submits nothing. Every other check (and the deferred
account-level ones, exactly as before) is unchanged.
"""
from __future__ import annotations

from datetime import datetime, timezone


from dto_models import MacroEconomicDTO
from execution import queue_builder as qb
from execution.risk_gate import PreTradeRiskGate, RiskContext
from execution.broker_base import OrderIntent, OrderSide

NOW = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)  # a Tuesday, 10:00 ET (market open)


def _intent(sym: str, qty: float = 1.0, side=OrderSide.BUY) -> OrderIntent:
    return OrderIntent(symbol=sym, side=side, qty=qty, limit_price=10.0, strategy_id="main_pipeline")


def _ctx() -> RiskContext:
    return RiskContext(timestamp=NOW)


def test_skipped_set_adds_only_the_order_rate_check():
    assert qb.QUEUE_SKIPPED_CHECKS == qb.QUEUE_DEFERRED_CHECKS | {"max_order_rate"}
    assert "max_order_rate" not in qb.QUEUE_DEFERRED_CHECKS      # deferred set exactly as before


def test_thirty_one_intents_through_one_gate_never_report_max_order_rate():
    gate = PreTradeRiskGate()
    ctx = _ctx()
    reasons_all: list[str] = []
    for i in range(31):
        _allowed, reasons = qb.gate_intent(_intent(f"S{i:02d}"), ctx, gate)
        reasons_all.extend(reasons)
    assert not [r for r in reasons_all if r.startswith("max_order_rate")]


def test_rate_check_still_blocks_where_orders_really_are_submitted():
    """Control: the same loop through the gate WITHOUT the queue's skip hits the cap, so the
    test above is meaningful and the paper paths (which call run_all themselves) still pace."""
    gate = PreTradeRiskGate()
    ctx = _ctx()
    blocked = 0
    for i in range(31):
        ok, results = gate.run_all(_intent(f"S{i:02d}"), ctx, skip=qb.QUEUE_DEFERRED_CHECKS)
        blocked += 0 if ok else sum(1 for r in results if r.check_name == "max_order_rate" and not r.passed)
    assert blocked > 0


def test_other_checks_still_block_in_the_queue_builder(monkeypatch):
    import settings as settings_mod

    monkeypatch.setattr(settings_mod.settings, "MACRO_REGIME_GATE_ENABLED", True, raising=False)
    ctx = RiskContext(
        macro=MacroEconomicDTO(0.5, 3.0, 2.0, data_unavailable=True),
        timestamp=NOW,
    )
    allowed, reasons = qb.gate_intent(_intent("AAA"), ctx, PreTradeRiskGate())
    assert allowed is False
    assert any(r.startswith("macro_kill_switch") for r in reasons)


def test_gate_failure_still_fails_closed(monkeypatch):
    gate = PreTradeRiskGate()
    monkeypatch.setattr(gate, "run_all", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    allowed, reasons = qb.gate_intent(_intent("AAA"), _ctx(), gate)
    assert allowed is False and reasons[0].startswith("gate_error")


def test_built_queue_of_31_sell_intents_has_no_rate_block_and_all_are_placeable(monkeypatch):
    """End to end through build_execution_queue in live mode: the alphabetical tail (intents
    11+) used to get allow_place=false with a max_order_rate reason."""
    from tests.test_queue_builder import _RTH, _Pos, _Rec, _rr

    monkeypatch.setattr(qb, "_max_notional", lambda: 5000.0)
    held = {}
    syms = [f"S{i:02d}" for i in range(31)]
    for sym in syms:
        held[sym] = _Pos(sym, 10, 100.0, 120.0, 1200.0, 200.0)
    rr = _rr([_Rec(sym, "SELL", 0.9) for sym in syms], held=held)
    payload = qb.build_execution_queue(rr, mode="live", now=_RTH)
    assert payload["n_intents"] == 31
    reasons = [r for i in payload["intents"] for r in i["gate_reasons"]]
    assert not [r for r in reasons if r.startswith("max_order_rate")]
    assert payload["n_placeable"] == 31
    assert payload["deferred_account_checks"] == sorted(qb.QUEUE_DEFERRED_CHECKS)
