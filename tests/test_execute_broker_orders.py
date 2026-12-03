"""
tests/test_execute_broker_orders.py
=====================================
Branch-coverage tests for ``main_orchestrator._execute_broker_orders`` — the
pipeline's order-submission path. Since Alpaca was removed (2026-09-30) the
only automated broker is the local FMP paper ledger (``FMPPaperBroker``);
going live (``ADVISORY_ONLY=False`` and ``PAPER_TRADING=False``) places no
pipeline orders at all.

Everything here is FULLY OFFLINE. No real ``FMPPaperBroker`` is ever
constructed, no network I/O, no real SQLite writes. The tests patch the *source* modules that
``_execute_broker_orders`` re-imports locally (it does its broker imports inside
the function body, after the ADVISORY_ONLY guard) so the real ``OrderManager``,
``PreTradeRiskGate`` seam, ``RiskContext``, ``OrderIntent`` and the real
``KillSwitchActiveError`` are exercised against an in-memory MockBroker.

SAFETY: the platform ships ``ADVISORY_ONLY=True`` (broker quarantined). These
tests flip ``settings.ADVISORY_ONLY`` to ``False`` *only* via monkeypatch (auto
-restored) and *only* against a MockBroker — a real order can never be placed
because ``execution.fmp_paper_broker.FMPPaperBroker`` is replaced by a factory
that returns the MockBroker (and US market hours are patched open). The ADVISORY_ONLY quarantine guard itself is covered by
``test_advisory_only_guard_is_a_noop``.

Coverage map
------------
- test_advisory_only_guard_is_a_noop        — (a) guard returns early, broker never built
- test_normal_cycle_records_buy_sell_intents— (b) BUY+SELL reach broker; BUY qty from _kelly_target_qty (NOT 1.0)
- test_buy_qty_is_kelly_sized_not_one_share — (b) explicit regression guard for the hardcoded-1.0 bug
- test_dry_run_never_reaches_broker          — (b) DRY_RUN semantics: manager-level guard, zero broker submits
- test_kill_switch_aborts_order_loop         — (c) KillSwitchActiveError aborts loop, no broker submit
- test_going_live_constructs_no_broker_and_submits_nothing — going live → no pipeline orders
- test_broker_error_on_one_symbol_is_non_fatal — (e) one symbol raises → logged, cycle continues
- test_unsizable_buy_is_skipped              — BUY with no account equity is skipped, not fabricated to 1 share
- test_buy_target_qty_reflects_post_regime_derate — (g) Kelly_Target_Post_Regime > Kelly Target -> target_qty > qty
- test_buy_target_qty_falls_back_when_column_absent — (g) no Kelly_Target_Post_Regime column -> target_qty == qty
- test_buy_target_qty_equals_qty_when_no_derate — (g) Kelly_Target_Post_Regime == Kelly Target -> target_qty == qty
- test_sell_target_qty_always_equals_qty      — (g) SELL/TRIM: target_qty == qty, unchanged by this feature
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import AsyncIterator, Optional
from unittest.mock import MagicMock

import pandas as pd
import pytest

import main_orchestrator
from execution.broker_base import (
    AccountSnapshot,
    BrokerBase,
    OrderIntent,
    OrderResult,
    OrderSide,
    OrderStatus,
    PositionSnapshot,
)


# ---------------------------------------------------------------------------
# Local MockBroker (deliberately NOT a shared conftest fixture — this test file
# must stand alone on the base branch). Modeled on the mocks in
# tests/test_order_manager_idempotency.py and tests/test_reconciliation.py.
# ---------------------------------------------------------------------------

class MockBroker(BrokerBase):
    """In-memory BrokerBase stub with configurable positions/equity and optional
    per-symbol submit-error injection."""

    def __init__(
        self,
        *,
        positions: Optional[list[PositionSnapshot]] = None,
        equity: float = 100_000.0,
        raise_on_symbols: Optional[set[str]] = None,
        buying_power: Optional[float] = None,
    ) -> None:
        self._positions = positions or []
        self._equity = equity
        self._buying_power = buying_power
        self._raise_on_symbols = raise_on_symbols or set()
        self.submitted: list[OrderIntent] = []
        self.get_positions_calls = 0
        self.get_account_calls = 0

    async def submit_order(self, intent: OrderIntent) -> OrderResult:
        if intent.symbol in self._raise_on_symbols:
            raise RuntimeError(f"Simulated broker submit failure for {intent.symbol}")
        self.submitted.append(intent)
        return OrderResult(
            client_order_id=intent.client_order_id or "",
            broker_order_id=f"mock-{len(self.submitted)}",
            status=OrderStatus.ACCEPTED,
        )

    async def cancel_order(self, broker_order_id: str) -> bool:
        return True

    async def get_open_positions(self) -> list[PositionSnapshot]:
        self.get_positions_calls += 1
        return list(self._positions)

    async def get_account(self) -> AccountSnapshot:
        self.get_account_calls += 1
        return AccountSnapshot(
            equity=self._equity, cash=self._equity,
            buying_power=self._equity * 2 if self._buying_power is None else self._buying_power,
        )

    async def get_orders(self, status=None, limit=100) -> list[OrderResult]:
        return []

    async def stream_trade_updates(self) -> AsyncIterator:
        return
        yield  # make it an async generator


class _PassThroughRiskGate:
    """Stand-in for PreTradeRiskGate that always passes — keeps the tests free of
    wall-clock market-hours flakiness. The real gate is exercised in
    tests/test_risk_gate.py; here we only care about the orchestrator branches."""

    def run_all(self, intent, context, **_kw):
        return True, []


class _FakeKillSwitch:
    """Stand-in for GlobalKillSwitch with a controllable ``is_active``."""

    def __init__(self, active: bool = False, reason: str = "test-reason") -> None:
        # MagicMock so the number of is_active() checks is observable.
        self.is_active = MagicMock(return_value=active)
        self._reason = reason

    def reason(self) -> str:
        return self._reason


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _pos(symbol: str, qty: float) -> PositionSnapshot:
    """A pipeline-owned paper position (the paper path only trades its own)."""
    return PositionSnapshot(
        symbol=symbol,
        qty=qty,
        avg_entry_price=100.0,
        market_value=qty * 100.0,
        unrealized_pl=0.0,
        strategy_id=main_orchestrator.PIPELINE_STRATEGY_ID,
    )


def _make_ts_store(positions: Optional[dict[str, float]] = None) -> MagicMock:
    """MagicMock TransactionsStore whose open_trades_df() reports ``positions``."""
    ts = MagicMock()
    positions = positions or {}
    if positions:
        records = [
            {"symbol": sym, "shares": qty, "exit_ts": None}
            for sym, qty in positions.items()
        ]
        ts.open_trades_df.return_value = pd.DataFrame(records)
    else:
        ts.open_trades_df.return_value = pd.DataFrame()
    return ts


def _df(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def _install_enabled_broker_stack(
    monkeypatch,
    *,
    broker: MockBroker,
    ts_store: MagicMock,
    kill_switch: _FakeKillSwitch,
    market_open: bool = True,
) -> MagicMock:
    """Wire up the enabled (ADVISORY_ONLY=False, PAPER_TRADING=True) paper
    broker path against mocks and return the patched telemetry mock so callers
    can assert on log calls.

    Patches the SOURCE modules that ``_execute_broker_orders`` imports locally:
      * execution.fmp_paper_broker.FMPPaperBroker -> factory returning ``broker``
      * shared.market_hours.is_us_market_open_now -> ``market_open``
      * transactions_store.TransactionsStore  -> factory returning ``ts_store``
      * execution.risk_gate.PreTradeRiskGate  -> pass-through gate
      * execution.order_manager.GlobalKillSwitch -> factory returning ``kill_switch``
    The REAL OrderManager / RiskContext / OrderIntent / KillSwitchActiveError are
    used unchanged.
    """
    import shared.market_hours as agent_mod
    import execution.fmp_paper_broker as fmp_mod
    import execution.risk_gate as risk_mod
    import execution.order_manager as om_mod
    import transactions_store as ts_mod

    monkeypatch.setattr(main_orchestrator.settings, "ADVISORY_ONLY", False, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_TRADING", True, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "BROKER_BACKEND", "fmp_paper", raising=False)
    monkeypatch.setattr(fmp_mod, "FMPPaperBroker", lambda *a, **k: broker)
    monkeypatch.setattr(agent_mod, "is_us_market_open_now", lambda now: market_open)
    # The paper session clock pinned to the same reading (regular or closed),
    # so a test never depends on whether the wall clock is in a pre/post
    # session. Extended sessions: tests/test_execute_broker_orders_extended.py.
    monkeypatch.setattr(
        agent_mod, "paper_session",
        lambda now, regular_open=None: "regular" if market_open else None,
    )
    monkeypatch.setattr(ts_mod, "TransactionsStore", lambda *a, **k: ts_store)
    monkeypatch.setattr(risk_mod, "PreTradeRiskGate", lambda *a, **k: _PassThroughRiskGate())
    monkeypatch.setattr(om_mod, "GlobalKillSwitch", lambda *a, **k: kill_switch)

    telemetry_mock = MagicMock()
    monkeypatch.setattr(main_orchestrator, "telemetry", telemetry_mock)
    return telemetry_mock


# ---------------------------------------------------------------------------
# (a) ADVISORY_ONLY quarantine guard
# ---------------------------------------------------------------------------

def test_advisory_only_guard_is_a_noop(monkeypatch):
    """ADVISORY_ONLY=True → function returns immediately, no broker constructed."""
    import execution.fmp_paper_broker as fmp_mod

    monkeypatch.setattr(main_orchestrator.settings, "ADVISORY_ONLY", True, raising=False)

    broker_ctor = MagicMock(name="FMPPaperBroker")
    monkeypatch.setattr(fmp_mod, "FMPPaperBroker", broker_ctor)

    telemetry_mock = MagicMock()
    monkeypatch.setattr(main_orchestrator, "telemetry", telemetry_mock)

    df = _df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0}])

    result = asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert result is None
    # The broker class is imported *after* the guard, so with the guard active it
    # must never even be constructed.
    broker_ctor.assert_not_called()
    # And the quarantine notice is logged so the operator sees it in the run log.
    assert telemetry_mock.info.called
    logged = " ".join(str(c.args[0]) for c in telemetry_mock.info.call_args_list if c.args)
    assert "ADVISORY_ONLY" in logged


# ---------------------------------------------------------------------------
# (b) Normal cycle: BUY + SELL intents reach the broker, Kelly-sized
# ---------------------------------------------------------------------------

def test_normal_cycle_records_buy_sell_intents(monkeypatch):
    """A normal enabled cycle submits a Kelly-sized BUY and a full-close SELL."""
    broker = MockBroker(positions=[_pos("MSFT", 5.0)], equity=100_000.0)
    # Internal store matches the broker (MSFT 5) so there is no drift noise here.
    ts_store = _make_ts_store({"MSFT": 5.0})
    kill_switch = _FakeKillSwitch(active=False)
    _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=ts_store, kill_switch=kill_switch
    )

    df = _df([
        {"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "MSFT", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 200.0},
    ])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    by_symbol = {i.symbol: i for i in broker.submitted}
    assert set(by_symbol) == {"AAPL", "MSFT"}, f"unexpected submits: {broker.submitted}"

    buy = by_symbol["AAPL"]
    assert buy.side is OrderSide.BUY
    expected_qty = main_orchestrator._kelly_target_qty(0.1, 100_000.0, 100.0)
    assert expected_qty == pytest.approx(100.0)  # 0.1 * 100000 / 100
    assert buy.qty == pytest.approx(expected_qty)

    sell = by_symbol["MSFT"]
    assert sell.side is OrderSide.SELL
    assert sell.qty == pytest.approx(5.0)  # abs(open position qty)


def test_buy_qty_is_kelly_sized_not_one_share(monkeypatch):
    """Regression guard for the real past bug where BUY submitted a hardcoded
    qty=1.0 regardless of conviction (which neutered the position-size risk
    check). The BUY qty MUST come from _kelly_target_qty(weight, equity, price)."""
    broker = MockBroker(positions=[], equity=50_000.0)
    ts_store = _make_ts_store({})
    kill_switch = _FakeKillSwitch(active=False)
    _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=ts_store, kill_switch=kill_switch
    )

    # weight 0.2, equity 50k, price 25 -> 0.2*50000/25 = 400 shares (far from 1.0)
    df = _df([{"Symbol": "NVDA", "Action Signal": "BUY", "Kelly Target": 0.2, "Price": 25.0}])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert len(broker.submitted) == 1
    buy = broker.submitted[0]
    assert buy.qty == pytest.approx(400.0)
    assert buy.qty != pytest.approx(1.0), "BUY qty must not be the hardcoded 1-share default"


def test_dry_run_never_reaches_broker(monkeypatch):
    """DRY_RUN semantics: OrderManager intercepts at the manager level, so a
    dry-run cycle logs intent but the broker's submit_order is never called."""
    broker = MockBroker(positions=[], equity=100_000.0)
    ts_store = _make_ts_store({})
    kill_switch = _FakeKillSwitch(active=False)
    _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=ts_store, kill_switch=kill_switch
    )

    df = _df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0}])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=True))

    assert broker.submitted == [], "dry_run must not reach broker.submit_order"


# ---------------------------------------------------------------------------
# (c) Active kill switch aborts the whole order loop
# ---------------------------------------------------------------------------

def test_kill_switch_aborts_order_loop(monkeypatch):
    """An active kill switch → KillSwitchActiveError on the first submit → the
    loop aborts (returns) before submitting anything, and does NOT continue to
    the next symbol."""
    broker = MockBroker(positions=[], equity=100_000.0)
    ts_store = _make_ts_store({})
    kill_switch = _FakeKillSwitch(active=True, reason="operator halt")
    telemetry_mock = _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=ts_store, kill_switch=kill_switch
    )

    # Two eligible BUYs: if the loop *continued* past the raise, is_active would
    # be checked twice. Abort-on-first-raise means exactly one check.
    df = _df([
        {"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "MSFT", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 200.0},
    ])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert broker.submitted == [], "no order may reach the broker when kill switch is active"
    assert kill_switch.is_active.call_count == 1, "loop must abort after the first raise, not continue"
    # CRITICAL banner naming the kill switch is emitted.
    crit = " ".join(str(c.args[0]) for c in telemetry_mock.critical.call_args_list if c.args)
    assert "Kill switch" in crit


# ---------------------------------------------------------------------------
# (e) A broker error on one symbol is non-fatal — the cycle continues
# ---------------------------------------------------------------------------

def test_broker_error_on_one_symbol_is_non_fatal(monkeypatch):
    """submit_order raising for one symbol is caught and logged; the loop
    proceeds to the next symbol, which submits successfully."""
    broker = MockBroker(positions=[], equity=100_000.0, raise_on_symbols={"AAPL"})
    ts_store = _make_ts_store({})
    kill_switch = _FakeKillSwitch(active=False)
    telemetry_mock = _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=ts_store, kill_switch=kill_switch
    )

    df = _df([
        {"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "MSFT", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 200.0},
    ])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    # AAPL raised (not recorded); MSFT still submitted → loop did not abort.
    submitted_symbols = {i.symbol for i in broker.submitted}
    assert submitted_symbols == {"MSFT"}, f"expected only MSFT recorded, got {submitted_symbols}"
    assert telemetry_mock.error.called, "the per-symbol failure must be logged as ERROR"
    err = " ".join(str(c.args[0]) for c in telemetry_mock.error.call_args_list if c.args)
    assert "AAPL" in err or "Order submission failed" in err


# ---------------------------------------------------------------------------
# Extra: an unsizable BUY (no account equity) is skipped, never fabricated
# ---------------------------------------------------------------------------

def test_unsizable_buy_is_skipped(monkeypatch):
    """When the account has zero equity, the BUY cannot be sized (Kelly Target is
    a weight) and is SKIPPED rather than submitted at a fabricated 1-share size
    (CONSTRAINT #4)."""
    broker = MockBroker(positions=[], equity=0.0)
    ts_store = _make_ts_store({})
    kill_switch = _FakeKillSwitch(active=False)
    telemetry_mock = _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=ts_store, kill_switch=kill_switch
    )

    df = _df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0}])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert broker.submitted == [], "an unsizable BUY must not be submitted"
    assert telemetry_mock.warning.called, "the skip must be logged as a WARNING"


# ---------------------------------------------------------------------------
# (g) OrderIntent.target_qty -- the pre-portfolio-cap, pre-Dual-Momentum
#     sizing target implied by Kelly_Target_Post_Regime (BUY only; SELL/TRIM
#     always equals qty since a full close has no distinct target).
# ---------------------------------------------------------------------------

def test_buy_target_qty_reflects_post_regime_derate(monkeypatch):
    """Kelly_Target_Post_Regime > 'Kelly Target' simulates a portfolio-gross-
    cap or Dual-Momentum derate having shrunk the submitted 'Kelly Target'
    weight after strategy_engine.py originally computed a larger per-name
    sizing decision. target_qty must reflect the larger, pre-derate weight,
    strictly greater than the actually-submitted qty."""
    broker = MockBroker(positions=[], equity=100_000.0)
    ts_store = _make_ts_store({})
    kill_switch = _FakeKillSwitch(active=False)
    _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=ts_store, kill_switch=kill_switch
    )

    df = _df([{
        "Symbol": "AAPL", "Action Signal": "BUY",
        "Kelly Target": 0.1, "Kelly_Target_Post_Regime": 0.2,
        "Price": 100.0,
    }])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert len(broker.submitted) == 1
    buy = broker.submitted[0]
    expected_qty = main_orchestrator._kelly_target_qty(0.1, 100_000.0, 100.0)
    expected_target_qty = main_orchestrator._kelly_target_qty(0.2, 100_000.0, 100.0)
    assert buy.qty == pytest.approx(expected_qty)  # unaffected -- still Kelly-Target-sized
    assert buy.target_qty == pytest.approx(expected_target_qty)
    assert buy.target_qty > buy.qty


def test_buy_target_qty_falls_back_when_column_absent(monkeypatch):
    """No 'Kelly_Target_Post_Regime' column at all (an older/incompatible
    cached DataFrame) -> graceful fallback to 'Kelly Target' itself, so
    target_qty == qty (today's exact prior behavior)."""
    broker = MockBroker(positions=[], equity=100_000.0)
    ts_store = _make_ts_store({})
    kill_switch = _FakeKillSwitch(active=False)
    _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=ts_store, kill_switch=kill_switch
    )

    df = _df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0}])
    assert "Kelly_Target_Post_Regime" not in df.columns

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert len(broker.submitted) == 1
    buy = broker.submitted[0]
    expected_qty = main_orchestrator._kelly_target_qty(0.1, 100_000.0, 100.0)
    assert buy.qty == pytest.approx(expected_qty)
    assert buy.target_qty == pytest.approx(buy.qty)


def test_buy_target_qty_equals_qty_when_no_derate(monkeypatch):
    """Kelly_Target_Post_Regime present but equal to 'Kelly Target' (no
    portfolio-gross-cap / Dual-Momentum derating happened this cycle) ->
    target_qty == qty."""
    broker = MockBroker(positions=[], equity=100_000.0)
    ts_store = _make_ts_store({})
    kill_switch = _FakeKillSwitch(active=False)
    _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=ts_store, kill_switch=kill_switch
    )

    df = _df([{
        "Symbol": "AAPL", "Action Signal": "BUY",
        "Kelly Target": 0.1, "Kelly_Target_Post_Regime": 0.1,
        "Price": 100.0,
    }])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert len(broker.submitted) == 1
    buy = broker.submitted[0]
    expected_qty = main_orchestrator._kelly_target_qty(0.1, 100_000.0, 100.0)
    assert buy.qty == pytest.approx(expected_qty)
    assert buy.target_qty == pytest.approx(buy.qty)


def test_sell_target_qty_always_equals_qty(monkeypatch):
    """SELL/TRIM: target_qty == qty, unchanged by this feature -- a full
    position close has no distinct 'target' size to diverge from what's
    actually held."""
    broker = MockBroker(positions=[_pos("MSFT", 5.0)], equity=100_000.0)
    ts_store = _make_ts_store({"MSFT": 5.0})
    kill_switch = _FakeKillSwitch(active=False)
    _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=ts_store, kill_switch=kill_switch
    )

    df = _df([{
        "Symbol": "MSFT", "Action Signal": "SELL",
        "Kelly Target": 0.0, "Kelly_Target_Post_Regime": 0.0,
        "Price": 200.0,
    }])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert len(broker.submitted) == 1
    sell = broker.submitted[0]
    assert sell.side is OrderSide.SELL
    assert sell.qty == pytest.approx(5.0)
    assert sell.target_qty == pytest.approx(sell.qty)


# ---------------------------------------------------------------------------
# (f) Opt-in priority queue (settings.EXECUTION_PRIORITY_QUEUE_ENABLED) --
#     Phase-2 WebSocket-ingestion-priority-queue item 1b
# ---------------------------------------------------------------------------

def test_priority_queue_disabled_by_default_preserves_row_order(monkeypatch):
    """Flag unset (default False): submission order must be exactly final_df's
    row order, byte-identical to the pre-priority-queue behavior -- BUY (row 0)
    submitted before SELL (row 1) even though SELL is normally URGENT."""
    broker = MockBroker(positions=[_pos("MSFT", 5.0)], equity=100_000.0)
    ts_store = _make_ts_store({"MSFT": 5.0})
    kill_switch = _FakeKillSwitch(active=False)
    _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=ts_store, kill_switch=kill_switch
    )
    # EXECUTION_PRIORITY_QUEUE_ENABLED left at its real default (False) --
    # deliberately NOT monkeypatched, to prove the default is itself correct.

    df = _df([
        {"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "MSFT", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 200.0},
    ])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    submitted_symbols = [i.symbol for i in broker.submitted]
    assert submitted_symbols == ["AAPL", "MSFT"], (
        f"flag-off must preserve exact final_df row order, got {submitted_symbols}"
    )


def test_priority_queue_enabled_submits_sell_before_buy(monkeypatch):
    """Flag True: even with BUY appearing first in final_df, SELL/TRIM (URGENT)
    must reach the broker before BUY (NORMAL)."""
    broker = MockBroker(positions=[_pos("MSFT", 5.0)], equity=100_000.0)
    ts_store = _make_ts_store({"MSFT": 5.0})
    kill_switch = _FakeKillSwitch(active=False)
    _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=ts_store, kill_switch=kill_switch
    )
    monkeypatch.setattr(main_orchestrator.settings, "EXECUTION_PRIORITY_QUEUE_ENABLED", True, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "EXECUTION_QUEUE_LEAK_RATE_PER_SEC", -1, raising=False)

    df = _df([
        {"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "MSFT", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 200.0},
    ])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    submitted_symbols = [i.symbol for i in broker.submitted]
    assert submitted_symbols == ["MSFT", "AAPL"], (
        f"flag-on must submit URGENT (SELL) before NORMAL (BUY), got {submitted_symbols}"
    )
    # Both still reached the broker -- the queue reorders, it never drops.
    assert set(submitted_symbols) == {"AAPL", "MSFT"}


def test_priority_queue_enabled_kill_switch_still_aborts_remaining_drain(monkeypatch):
    """Flag True: an active kill switch must still abort submission -- checked
    at DRAIN time now, but the guarantee (no order reaches the broker) holds."""
    broker = MockBroker(positions=[], equity=100_000.0)
    ts_store = _make_ts_store({})
    kill_switch = _FakeKillSwitch(active=True, reason="operator halt")
    telemetry_mock = _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=ts_store, kill_switch=kill_switch
    )
    monkeypatch.setattr(main_orchestrator.settings, "EXECUTION_PRIORITY_QUEUE_ENABLED", True, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "EXECUTION_QUEUE_LEAK_RATE_PER_SEC", -1, raising=False)

    df = _df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0}])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert broker.submitted == [], "no order may reach the broker when kill switch is active"
    crit = " ".join(str(c.args[0]) for c in telemetry_mock.critical.call_args_list if c.args)
    assert "Kill switch" in crit

def _install_going_live(monkeypatch):
    """ADVISORY_ONLY=False + PAPER_TRADING=False, with every broker seam wired
    to a recorder so any construction or submission is observable."""
    import shared.market_hours as agent_mod
    import execution.fmp_paper_broker as fmp_mod

    broker = MockBroker(positions=[_pos("MSFT", 5.0)], equity=100_000.0)
    broker_ctor = MagicMock(name="FMPPaperBroker", return_value=broker)
    monkeypatch.setattr(main_orchestrator.settings, "ADVISORY_ONLY", False, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_TRADING", False, raising=False)
    monkeypatch.setattr(fmp_mod, "FMPPaperBroker", broker_ctor)
    monkeypatch.setattr(agent_mod, "is_us_market_open_now", lambda now: True)
    telemetry_mock = MagicMock()
    monkeypatch.setattr(main_orchestrator, "telemetry", telemetry_mock)
    alert_mock = MagicMock()
    monkeypatch.setattr("observability.alerts.send_alert", alert_mock)
    monkeypatch.setattr("diagnostics_and_visuals.telemetry.error", MagicMock())
    return broker, broker_ctor, alert_mock


def test_going_live_constructs_no_broker_and_submits_nothing(monkeypatch):
    """Going live (ADVISORY_ONLY=False, PAPER_TRADING=False): the automated
    pipeline has no live broker since Alpaca was removed, so
    _execute_broker_orders constructs NO broker and submits NOTHING -- real
    trades go only through the Robinhood queue. The misconfiguration is made
    visible with a CRITICAL alert rather than silently paper-trading."""
    broker, broker_ctor, alert_mock = _install_going_live(monkeypatch)
    df = _df([
        {"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "MSFT", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 200.0},
    ])

    result = asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert result is None
    broker_ctor.assert_not_called()
    assert broker.submitted == []
    assert broker.get_positions_calls == 0
    alert_mock.assert_called_once()
    assert alert_mock.call_args.kwargs.get("level") == "CRITICAL"


# ---------------------------------------------------------------------------
# (h) fmp_paper local ledger: RTH-only, no reconciliation, own positions only
# ---------------------------------------------------------------------------

def _install_fmp_paper_stack(monkeypatch, *, broker, ts_store, market_open: bool):
    return _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=ts_store,
        kill_switch=_FakeKillSwitch(active=False), market_open=market_open,
    )


def _tagged_pos(symbol: str, qty: float, strategy_id: str) -> PositionSnapshot:
    return PositionSnapshot(
        symbol=symbol, qty=qty, avg_entry_price=100.0,
        market_value=qty * 100.0, unrealized_pl=0.0, strategy_id=strategy_id,
    )


def test_fmp_paper_outside_market_hours_submits_nothing(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    ts_store = _make_ts_store()
    telemetry_mock = _install_fmp_paper_stack(
        monkeypatch, broker=broker, ts_store=ts_store, market_open=False
    )
    df = _df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0}])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert broker.submitted == []
    assert broker.get_positions_calls == 0, "broker must not even be queried outside RTH"
    logged = " ".join(str(c.args[0]) for c in telemetry_mock.info.call_args_list if c.args)
    assert "US market closed" in logged


def test_fmp_paper_skips_reconciliation(monkeypatch):
    # A manual position the trades ledger doesn't know about would read as
    # drift against an external broker; the paper ledger IS the ledger, so
    # reconciliation is skipped.
    broker = MockBroker(positions=[_tagged_pos("ABR", 95.0, "Manual Trade")])
    ts_store = _make_ts_store()
    telemetry_mock = _install_fmp_paper_stack(
        monkeypatch, broker=broker, ts_store=ts_store, market_open=True
    )

    asyncio.run(main_orchestrator._execute_broker_orders(_df([]), dry_run=False))

    ts_store.open_trades_df.assert_not_called()
    assert not telemetry_mock.critical.called


def test_fmp_paper_sell_never_closes_a_manual_position(monkeypatch):
    broker = MockBroker(positions=[
        _tagged_pos("ABR", 95.0, "Manual Trade"),
        _tagged_pos("MSFT", 5.0, main_orchestrator.PIPELINE_STRATEGY_ID),
    ])
    ts_store = _make_ts_store()
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=ts_store, market_open=True)
    df = _df([
        {"Symbol": "ABR", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 10.0},
        {"Symbol": "MSFT", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 200.0},
    ])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert [(i.symbol, i.side, i.qty) for i in broker.submitted] == [
        ("MSFT", OrderSide.SELL, 5.0)
    ]
    assert broker.submitted[0].strategy_id == main_orchestrator.PIPELINE_STRATEGY_ID


def test_fmp_paper_manual_holding_does_not_block_pipeline_buy(monkeypatch):
    broker = MockBroker(positions=[_tagged_pos("ABR", 95.0, "Manual Trade")], equity=100_000.0)
    ts_store = _make_ts_store()
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=ts_store, market_open=True)
    df = _df([{"Symbol": "ABR", "Action Signal": "BUY", "Kelly Target": 0.05, "Price": 10.0}])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert len(broker.submitted) == 1
    buy = broker.submitted[0]
    assert (buy.symbol, buy.side) == ("ABR", OrderSide.BUY)
    assert buy.qty == pytest.approx(main_orchestrator._kelly_target_qty(0.05, 100_000.0, 10.0))


def test_fmp_paper_does_not_rebuy_its_own_open_position(monkeypatch):
    broker = MockBroker(positions=[_tagged_pos("AAPL", 3.0, main_orchestrator.PIPELINE_STRATEGY_ID)])
    ts_store = _make_ts_store()
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=ts_store, market_open=True)
    df = _df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0}])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert broker.submitted == []


# ---------------------------------------------------------------------------
# (i) paper cold-start probe sizing + RISK REDUCE exits
# ---------------------------------------------------------------------------

def test_fmp_paper_probe_sizes_a_zero_kelly_buy(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.01, raising=False)
    df = _df([
        {"Symbol": "AGNC", "Action Signal": "STRONG BUY", "Kelly Target": 0.0,
         "Kelly_Target_Post_Regime": 0.0, "Price": 10.0,
         "Regime_Multiplier": 1.0, "GARCH_Vol": 0.25, "Meta_Label_Composite": 1.0},
        {"Symbol": "SPY", "Action Signal": "HOLD", "Kelly Target": 0.0, "Price": 500.0},
    ])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert len(broker.submitted) == 1
    buy = broker.submitted[0]
    assert (buy.symbol, buy.side) == ("AGNC", OrderSide.BUY)
    assert buy.qty == pytest.approx(100.0)  # 1% of $100k at $10


def test_fmp_paper_positive_kelly_beats_the_probe(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.01, raising=False)
    df = _df([{"Symbol": "AGNC", "Action Signal": "BUY", "Kelly Target": 0.03, "Price": 10.0}])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert broker.submitted[0].qty == pytest.approx(300.0)


def test_probe_is_off_by_default(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.0, raising=False)
    df = _df([{"Symbol": "AGNC", "Action Signal": "BUY", "Kelly Target": 0.0, "Price": 10.0}])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert broker.submitted == []


def test_probe_never_applies_when_going_live(monkeypatch):
    """The paper cold-start probe must never turn into a real-money order:
    going live places no pipeline orders at all, probe or not."""
    broker, broker_ctor, _alert = _install_going_live(monkeypatch)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.01, raising=False)
    df = _df([{"Symbol": "AGNC", "Action Signal": "BUY", "Kelly Target": 0.0, "Price": 10.0}])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    broker_ctor.assert_not_called()
    assert broker.submitted == []


def test_risk_reduce_closes_the_pipeline_position(monkeypatch):
    broker = MockBroker(positions=[
        _tagged_pos("AGNC", 100.0, main_orchestrator.PIPELINE_STRATEGY_ID),
        _tagged_pos("ABR", 95.0, "Manual Trade"),
    ])
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    df = _df([
        {"Symbol": "AGNC", "Action Signal": "RISK REDUCE", "Kelly Target": 0.0, "Price": 10.0},
        {"Symbol": "ABR", "Action Signal": "RISK REDUCE", "Kelly Target": 0.0, "Price": 10.0},
    ])

    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))

    assert [(i.symbol, i.side, i.qty) for i in broker.submitted] == [("AGNC", OrderSide.SELL, 100.0)]


def test_exit_signals_match_strategy_engine_vocabulary():
    # strategy_engine emits RISK REDUCE as its exit instruction; it must close.
    assert "RISK REDUCE" in main_orchestrator.EXIT_SIGNALS
    assert "HOLD" not in main_orchestrator.EXIT_SIGNALS


# ---------------------------------------------------------------------------
# (j) probe gating: cold start only, respects risk zeros, gross-capped
# ---------------------------------------------------------------------------

def _probe_df(rows: list[dict]) -> pd.DataFrame:
    """Rows with neutral sizing-decomposition columns unless overridden."""
    full = []
    for r in rows:
        base = {"Kelly Target": 0.0, "Regime_Multiplier": 1.0, "GARCH_Vol": 0.25, "Meta_Label_Composite": 1.0,
                "DualMomentum_Signal": "disabled"}
        base.update(r)
        full.append(base)
    return _df(full)


def _probe_on(monkeypatch, weight=0.01, closed=0, ledger_ok=True):
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_WEIGHT", weight, raising=False)
    import data.paper_account_store as pas
    monkeypatch.setattr(pas.PaperAccountStore, "count_closed_trades", lambda self, sid: closed)
    # The floor needs a readable Kelly ledger with >= 30 model trades.
    monkeypatch.setattr(main_orchestrator, "_kelly_ledger_has_model_history", lambda: ledger_ok)


def test_probe_floor_withheld_when_kelly_ledger_evidence_is_missing(monkeypatch):
    # 2026-11-23 review: an unreadable/empty Kelly ledger also sizes every BUY
    # to 0. That zero means "sizing could not run" -- the floor must not buy.
    broker = MockBroker(equity=100_000.0)
    telemetry_mock = _install_fmp_paper_stack(
        monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True
    )
    _probe_on(monkeypatch, weight=0.01, closed=40, ledger_ok=False)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Price": 10.0}])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert broker.submitted == []
    assert "Probe FLOOR withheld" in str(telemetry_mock.warning.call_args_list)


def test_cold_start_count_subtracts_operator_excluded_trades(monkeypatch, tmp_path):
    import pandas as pd
    import sqlalchemy as sa

    import data.paper_account_store as pas

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'p.db'}")
    pd.DataFrame({
        "trade_id": [2, 3], "symbol": ["SPY", "SPY"], "strategy_id": ["main_pipeline"] * 2,
        "entry_ts": ["2026-09-30 14:34:25.398092", "2026-10-02 14:00:00"],
    }).to_sql("paper_closed_trades", engine, index=False)

    class _Store:
        def __init__(self, readonly=True, shared_engine=False):
            self.engine = engine

        def count_closed_trades(self, sid):
            return 30

        def release(self):
            pass

    monkeypatch.setattr(pas, "PaperAccountStore", _Store)
    # 30 rows, one of them the operator-excluded SPY benchmark leak -> 29.
    assert main_orchestrator._model_paper_closed_count() == 29


def test_probe_off_once_kelly_has_enough_closed_trades_when_floor_disabled(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch, closed=30)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY", False, raising=False)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Price": 10.0}])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert broker.submitted == []


# ---------------------------------------------------------------------------
# (j2) paper probe FLOOR after the cold start (2026-11-23, operator option b):
#      a BUY measured Kelly sized to zero still buys the probe weight
# ---------------------------------------------------------------------------

def _info_text(telemetry_mock) -> str:
    return " ".join(
        (str(c.args[0]) % tuple(c.args[1:])) if len(c.args) > 1 else str(c.args[0])
        for c in telemetry_mock.info.call_args_list if c.args
    )


def test_probe_floor_on_by_default():
    from settings import Settings

    assert Settings.model_fields["PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY"].default is True


@pytest.mark.parametrize("closed", [29, 30, 31, 200])
def test_zero_kelly_buy_gets_the_probe_on_both_sides_of_30(monkeypatch, closed):
    # n=29: cold-start probe. n>=30: Kelly measured 0 (the 11-16 profile's lower
    # bound) -- the paper floor applies instead of zero.
    broker = MockBroker(equity=100_000.0)
    telemetry_mock = _install_fmp_paper_stack(
        monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True
    )
    _probe_on(monkeypatch, weight=0.01, closed=closed)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Price": 10.0}])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert [(o.symbol, o.qty) for o in broker.submitted] == [("AGNC", pytest.approx(100.0))]
    floor_logged = "Paper probe FLOOR sized BUY AGNC" in _info_text(telemetry_mock)
    assert floor_logged is (closed >= 30)


def test_probe_floor_never_overrides_a_positive_kelly(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch, weight=0.01, closed=40)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Price": 10.0, "Kelly Target": 0.03}])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert broker.submitted[0].qty == pytest.approx(300.0)


@pytest.mark.parametrize("col,val", [
    ("Regime_Multiplier", 0.0), ("Meta_Label_Composite", float("nan")),
    ("GARCH_Vol", float("nan")), ("GARCH_Vol", 0.0),
])
def test_probe_floor_keeps_risk_zeros_and_no_probe_on_unmeasured_vol(monkeypatch, col, val):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch, closed=30)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Price": 10.0, col: val}])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert broker.submitted == []


def test_probe_floor_is_gross_capped(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch, weight=0.05, closed=30)
    monkeypatch.setattr(main_orchestrator.settings, "MAX_PORTFOLIO_GROSS", 0.12, raising=False)
    df = _probe_df([{"Symbol": s, "Action Signal": "BUY", "Price": 10.0} for s in ("A", "B", "C")])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert [o.symbol for o in broker.submitted] == ["A", "B"]


def test_probe_floor_fails_closed_when_count_unavailable(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.01, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY", True, raising=False)
    import data.paper_account_store as pas

    def _boom(self, sid):
        raise RuntimeError("db locked")

    monkeypatch.setattr(pas.PaperAccountStore, "count_closed_trades", _boom)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Price": 10.0}])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert broker.submitted == []


def test_probe_floor_never_applies_when_going_live(monkeypatch):
    broker, broker_ctor, _alert = _install_going_live(monkeypatch)
    _probe_on(monkeypatch, weight=0.01, closed=30)
    df = _df([{"Symbol": "AGNC", "Action Signal": "BUY", "Kelly Target": 0.0, "Price": 10.0}])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    broker_ctor.assert_not_called()
    assert broker.submitted == []


def test_probe_floor_tags_the_decision_context(monkeypatch):
    import json

    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch, weight=0.01, closed=30)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Price": 10.0}])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    ctx = broker.submitted[0].decision_context
    assert ctx["provenance_tag"] == "main_pipeline:probe_floor"
    assert json.loads(ctx["key_indicators_json"])["sizing_source"] == "probe_floor"


def test_probe_withheld_for_dual_momentum_zeroed_risky_asset(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch)
    monkeypatch.setattr(main_orchestrator.settings, "DUAL_MOMENTUM_SAFE_ASSET", "AGG", raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "DUAL_MOMENTUM_RISKY_ASSETS", ["SPY", "EFA"], raising=False)
    df = _probe_df([
        {"Symbol": "SPY", "Action Signal": "BUY", "Price": 500.0, "DualMomentum_Signal": "AGG"},
        {"Symbol": "AGNC", "Action Signal": "BUY", "Price": 10.0, "DualMomentum_Signal": "AGG"},
    ])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert [o.symbol for o in broker.submitted] == ["AGNC"]


@pytest.mark.parametrize("col,val", [
    ("Regime_Multiplier", 0.0), ("Regime_Multiplier", float("nan")),
    ("Meta_Label_Composite", 0.0), ("Meta_Label_Composite", None),
])
def test_probe_withheld_when_risk_logic_says_no(monkeypatch, col, val):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Price": 10.0, col: val}])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert broker.submitted == []


def test_probe_scaled_by_regime_multiplier(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Price": 10.0, "Regime_Multiplier": 0.5}])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert broker.submitted[0].qty == pytest.approx(50.0)  # 0.5% of $100k at $10


def test_probe_gross_cap_stops_probes_mid_cycle(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch, weight=0.05)
    monkeypatch.setattr(main_orchestrator.settings, "MAX_PORTFOLIO_GROSS", 0.12, raising=False)
    df = _probe_df([{"Symbol": s, "Action Signal": "BUY", "Price": 10.0} for s in ("A", "B", "C", "D")])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert [o.symbol for o in broker.submitted] == ["A", "B"]  # 0.05 + 0.05; a third would exceed 0.12


def test_probe_disabled_when_closed_count_unavailable(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.01, raising=False)
    import data.paper_account_store as pas

    def _boom(self, sid):
        raise RuntimeError("db locked")

    monkeypatch.setattr(pas.PaperAccountStore, "count_closed_trades", _boom)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Price": 10.0}])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert broker.submitted == []


# ---------------------------------------------------------------------------
# (k) decision context (execution/trade_context.py) is inert for trading:
#     builders working vs. forced to raise -> identical orders and ids
# ---------------------------------------------------------------------------

_FIXED_NOW = datetime(2026, 10, 5, 15, 0, 0)


def _freeze_orchestrator_now(monkeypatch):
    from datetime import timezone as _tz

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return _FIXED_NOW.replace(tzinfo=_tz.utc)

    monkeypatch.setattr(main_orchestrator, "datetime", _FrozenDatetime)


def _context_df() -> pd.DataFrame:
    """One Kelly-sized BUY, one probe-sized zero-Kelly BUY, one RISK REDUCE
    exit on an open pipeline position, plus a HOLD that must not trade."""
    return _df([
        {"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.05,
         "Kelly_Target_Post_Regime": 0.08, "Price": 100.0, "Score": 82,
         "Regime_Multiplier": 1.0, "Meta_Label_Composite": 1.0,
         "DualMomentum_Signal": "disabled", "Macro Status": "RISK_ON",
         "Forecast_30": 110.0, "Actionable Advice Signal": "STRONG BUY: test",
         "Advisory_Action": "BUY", "Advisory_Conviction": 0.7},
        {"Symbol": "AGNC", "Action Signal": "BUY", "Kelly Target": 0.0,
         "Kelly_Target_Post_Regime": 0.0, "Price": 10.0, "Score": 61,
         "Regime_Multiplier": 1.0, "GARCH_Vol": 0.25, "Meta_Label_Composite": 1.0,
         "DualMomentum_Signal": "disabled", "Macro Status": "RISK_ON",
         "Forecast_30": float("nan"), "Actionable Advice Signal": "BUY: test",
         "Advisory_Action": "", "Advisory_Conviction": 0.0},
        {"Symbol": "SPY", "Action Signal": "RISK REDUCE", "Kelly Target": 0.0,
         "Price": 500.0, "Score": 20, "Regime_Multiplier": 1.0,
         "Meta_Label_Composite": 1.0, "DualMomentum_Signal": "BIL",
         "Macro Status": "RISK_OFF"},
        {"Symbol": "MSFT", "Action Signal": "HOLD", "Kelly Target": 0.0, "Price": 200.0},
    ])


def _run_context_cycle(monkeypatch, *, builders_raise: bool, priority_queue: bool, macro_dto=None):
    import execution.trade_context as tc

    broker = MockBroker(
        positions=[_tagged_pos("SPY", 1.3, main_orchestrator.PIPELINE_STRATEGY_ID)],
        equity=100_000.0,
    )
    telemetry_mock = _install_fmp_paper_stack(
        monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True
    )
    _probe_on(monkeypatch, weight=0.01, closed=0)
    _freeze_orchestrator_now(monkeypatch)
    monkeypatch.setattr(main_orchestrator.settings, "EXECUTION_PRIORITY_QUEUE_ENABLED", priority_queue, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "EXECUTION_QUEUE_LEAK_RATE_PER_SEC", -1, raising=False)
    if builders_raise:
        def _boom(*a, **k):
            raise RuntimeError("context builder exploded")
        monkeypatch.setattr(tc, "build_entry_context", _boom)
        monkeypatch.setattr(tc, "build_exit_context", _boom)

    asyncio.run(main_orchestrator._execute_broker_orders(_context_df(), dry_run=False, macro_dto=macro_dto))
    return broker.submitted, telemetry_mock


def _trading_fields(intents):
    return [
        (i.strategy_id, i.symbol, i.side, i.qty, i.target_qty, i.order_type,
         i.priority, i.limit_price, i.time_in_force, i.dry_run, i.client_order_id)
        for i in intents
    ]


@pytest.mark.parametrize("priority_queue", [False, True])
def test_decision_context_never_changes_orders_or_client_order_ids(monkeypatch, priority_queue):
    # The first cycle's patches live in a nested MonkeyPatch: a bare
    # monkeypatch.undo() would also revert the conftest DB/OUTPUT_DIR
    # isolation and the features-off baseline for the second cycle.
    with monkeypatch.context() as first_mp:
        with_ctx, _ = _run_context_cycle(first_mp, builders_raise=False, priority_queue=priority_queue)
    without_ctx, telemetry_mock = _run_context_cycle(monkeypatch, builders_raise=True, priority_queue=priority_queue)

    # Same orders, same submission order, same sizes, same ids.
    assert len(with_ctx) == 3
    assert _trading_fields(with_ctx) == _trading_fields(without_ctx)
    assert all(i.client_order_id for i in with_ctx)

    # Context attached when the builders work; None (and the order still
    # submitted) when they raise.
    assert all(isinstance(i.decision_context, dict) for i in with_ctx)
    assert all(i.decision_context is None for i in without_ctx)
    warned = " ".join(str(c.args[0]) for c in telemetry_mock.warning.call_args_list if c.args)
    assert "Trade decision context unavailable" in warned


def test_decision_context_content_for_entry_probe_and_exit(monkeypatch):
    import json

    submitted, _ = _run_context_cycle(monkeypatch, builders_raise=False, priority_queue=False)
    by_symbol = {i.symbol: i.decision_context for i in submitted}

    aapl = by_symbol["AAPL"]
    assert aapl["kind"] == "entry"
    assert aapl["provenance"] == "signal_driven"
    assert aapl["provenance_tag"] == "main_pipeline:kelly"
    assert aapl["signal_score"] == 82.0
    assert aapl["conviction"] is None  # never the advisory engine's number
    ind = json.loads(aapl["key_indicators_json"])
    assert ind["advisory_conviction_same_cycle"] == 0.7
    assert ind["effective_weight"] == pytest.approx(0.05)

    agnc = by_symbol["AGNC"]
    assert agnc["provenance_tag"] == "main_pipeline:probe"
    assert agnc["raw_forecast"] is None  # NaN forecast -> None, not 0.0
    agnc_ind = json.loads(agnc["key_indicators_json"])
    assert agnc_ind["effective_weight"] == pytest.approx(0.01)
    assert agnc_ind["kelly_target_row"] == 0.0
    # Advisory 0.0 blank-fill with no Advisory_Action is a placeholder.
    assert agnc_ind["advisory_conviction_same_cycle"] is None

    spy = by_symbol["SPY"]
    assert spy["kind"] == "exit"
    assert spy["close_reason"] == "signal_risk_reduce"
    exit_ctx = json.loads(spy["exit_context_json"])
    assert exit_ctx["exit_signal"] == "RISK REDUCE"
    assert exit_ctx["dual_momentum_signal"] == "BIL"
    assert exit_ctx["held_qty"] == pytest.approx(1.3)


def test_decision_context_records_the_cycle_macro_inputs_on_entry_and_exit(monkeypatch):
    """The macro_dto handed to _execute_broker_orders (the one the risk gate's
    macro kill-switch check reads) is recorded on BUY and exit contexts, so a
    decision can be replayed against the inputs it actually used."""
    import json
    from dto_models import MacroEconomicDTO

    monkeypatch.setattr(main_orchestrator.settings, "MACRO_REGIME_GATE_ENABLED", False, raising=False)
    dto = MacroEconomicDTO(
        yield_curve_10y_2y=0.42, high_yield_oas=3.1, inflation_rate=2.5,
        sahm_rule_indicator=0.13, vix_value=16.5, data_unavailable=False,
        macro_data_as_of={"T10Y2Y": "2026-10-02", "VIXCLS": "2026-10-02"},
    )
    submitted, _ = _run_context_cycle(monkeypatch, builders_raise=False, priority_queue=False, macro_dto=dto)
    by_symbol = {i.symbol: i.decision_context for i in submitted}

    entry = json.loads(by_symbol["AAPL"]["key_indicators_json"])["macro_inputs"]
    exit_ = json.loads(by_symbol["SPY"]["exit_context_json"])["macro_inputs"]
    for recorded in (entry, exit_):
        assert recorded["yield_curve_10y2y"] == pytest.approx(0.42)
        assert recorded["vix"] == pytest.approx(16.5)
        assert recorded["sahm_rule_indicator"] == pytest.approx(0.13)
        assert recorded["kill_switch"] is dto.killSwitch
        assert recorded["market_regime"] == dto.market_regime
        assert recorded["macro_data_as_of"] == {"T10Y2Y": "2026-10-02", "VIXCLS": "2026-10-02"}


def test_decision_context_without_macro_dto_records_none(monkeypatch):
    import json

    submitted, _ = _run_context_cycle(monkeypatch, builders_raise=False, priority_queue=False)
    by_symbol = {i.symbol: i.decision_context for i in submitted}
    assert json.loads(by_symbol["AAPL"]["key_indicators_json"])["macro_inputs"] is None
    assert json.loads(by_symbol["SPY"]["exit_context_json"])["macro_inputs"] is None


# ---------------------------------------------------------------------------
# Start-of-day equity reaches the paper path's RiskContext (daily loss limit)
# ---------------------------------------------------------------------------

class _RecordingGate:
    """Pass-through gate that records each RiskContext it is handed."""

    def __init__(self):
        self.contexts = []

    def run_all(self, intent, context, **_kw):
        self.contexts.append(context)
        return True, []


def _install_recording_gate(monkeypatch, gate):
    import execution.risk_gate as risk_mod
    monkeypatch.setattr(risk_mod, "PreTradeRiskGate", lambda *a, **k: gate)


def test_paper_path_records_first_session_equity_and_passes_it(monkeypatch, tmp_path):
    # Without a start-of-day equity the daily loss limit used to pass
    # silently ("unavailable -- skipping"); the paper path now saves the
    # first equity of the ET session and hands it to the gate.
    from execution import start_of_day_equity as sod

    monkeypatch.setattr(main_orchestrator.settings, "OUTPUT_DIR", tmp_path, raising=False)
    gate = _RecordingGate()
    buy = _df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.01, "Price": 100.0}])

    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _install_recording_gate(monkeypatch, gate)
    asyncio.run(main_orchestrator._execute_broker_orders(buy, dry_run=False))
    assert gate.contexts[-1].start_of_day_equity == pytest.approx(100_000.0)
    assert (tmp_path / sod.FILENAME).exists()

    # Later in the same session equity fell to $97,000: the saved $100,000
    # start-of-day value is kept (only the first reading of a session counts).
    broker2 = MockBroker(equity=97_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker2, ts_store=_make_ts_store(), market_open=True)
    _install_recording_gate(monkeypatch, gate)
    asyncio.run(main_orchestrator._execute_broker_orders(buy, dry_run=False))
    assert gate.contexts[-1].start_of_day_equity == pytest.approx(100_000.0)


def test_paper_path_does_not_record_equity_from_an_estimated_mark_over_the_limit(monkeypatch, tmp_path):
    """$600 of $100,000 (0.6%) valued at cost is over the 0.5% default
    RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION: no start-of-day equity is
    recorded (the daily loss check then blocks the BUY, as before)."""
    from execution import start_of_day_equity as sod

    monkeypatch.setattr(main_orchestrator.settings, "OUTPUT_DIR", tmp_path, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION", 0.005,
                        raising=False)
    gate = _RecordingGate()
    unpriced = PositionSnapshot(
        symbol="MSFT", qty=6.0, avg_entry_price=100.0, market_value=600.0, unrealized_pl=0.0,
        strategy_id=main_orchestrator.PIPELINE_STRATEGY_ID, mark_is_estimated=True,
    )
    broker = MockBroker(positions=[unpriced], equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _install_recording_gate(monkeypatch, gate)
    df = _df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.01, "Price": 100.0}])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert gate.contexts[-1].start_of_day_equity is None
    assert not (tmp_path / sod.FILENAME).exists()


def test_paper_path_records_equity_with_an_estimated_mark_within_the_limit(monkeypatch, tmp_path):
    """$500 of $100,000 (exactly the 0.5% limit; equal passes) valued at cost:
    the reported equity is recorded, with the unpriced name listed
    (execution/unpriced_marks.py, 2026-11-30)."""
    import json

    from execution import start_of_day_equity as sod

    monkeypatch.setattr(main_orchestrator.settings, "OUTPUT_DIR", tmp_path, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION", 0.005,
                        raising=False)
    gate = _RecordingGate()
    unpriced = PositionSnapshot(
        symbol="MSFT", qty=5.0, avg_entry_price=100.0, market_value=500.0, unrealized_pl=0.0,
        strategy_id=main_orchestrator.PIPELINE_STRATEGY_ID, mark_is_estimated=True,
    )
    broker = MockBroker(positions=[unpriced], equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _install_recording_gate(monkeypatch, gate)
    df = _df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.01, "Price": 100.0}])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert gate.contexts[-1].start_of_day_equity == pytest.approx(100_000.0)
    doc = json.loads((tmp_path / sod.FILENAME).read_text())
    assert doc["equity"] == pytest.approx(100_000.0) and doc["unpriced_symbols"] == ["MSFT"]


def test_real_gate_blocks_paper_buy_without_start_of_day_equity_but_not_the_sell(monkeypatch):
    # The real PreTradeRiskGate.daily_loss_limit_check on the context the
    # paper path builds: missing start-of-day equity -> BUY blocked, SELL ok.
    from execution.risk_gate import PreTradeRiskGate, RiskContext
    from execution.broker_base import OrderIntent, OrderSide, OrderType

    gate = PreTradeRiskGate()
    ctx = RiskContext(account=AccountSnapshot(equity=100_000.0, cash=0.0, buying_power=0.0))
    buy = OrderIntent(strategy_id="main_pipeline", symbol="AAPL", side=OrderSide.BUY,
                      qty=1.0, order_type=OrderType.MARKET)
    sell = OrderIntent(strategy_id="main_pipeline", symbol="AAPL", side=OrderSide.SELL,
                       qty=1.0, order_type=OrderType.MARKET)
    assert not gate.daily_loss_limit_check(buy, ctx).passed
    assert gate.daily_loss_limit_check(sell, ctx).passed


# ---------------------------------------------------------------------------
# Forward-test sleeve short collateral (fix-sleeve-short-risk-gate, 2026-11-23)
# ---------------------------------------------------------------------------

def _sleeve_short(market_value: float) -> PositionSnapshot:
    return PositionSnapshot(
        symbol="SPY", qty=market_value / 500.0, avg_entry_price=500.0,
        market_value=market_value, unrealized_pl=0.0,
        strategy_id="macd-trend/MACD_LongShort",
    )


def test_buys_cannot_spend_sleeve_short_collateral(monkeypatch):
    """Cash 100k, sleeve shorts worth 95k: a 10k main_pipeline BUY would spend
    the proceeds the cover needs, so it is skipped; the SELL still goes."""
    broker = MockBroker(positions=[_pos("MSFT", 5.0), _sleeve_short(-95_000.0)],
                        equity=100_000.0)
    tel = _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=_make_ts_store({"MSFT": 5.0}),
        kill_switch=_FakeKillSwitch(active=False))
    df = _df([
        {"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "MSFT", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 200.0},
    ])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert [(i.symbol, i.side) for i in broker.submitted] == [("MSFT", OrderSide.SELL)]
    warned = " ".join(str(c.args[0]) for c in tel.warning.call_args_list if c.args)
    assert "short collateral" in warned


def test_cash_beyond_the_collateral_is_spent_once(monkeypatch):
    """Cash 100k, shorts 80k (+5% cushion = 84k kept) -> 16k spendable: the
    first 10k BUY goes, the second does not (the accepted first one already
    spent the room)."""
    broker = MockBroker(positions=[_sleeve_short(-80_000.0)], equity=100_000.0)
    _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=_make_ts_store({}),
        kill_switch=_FakeKillSwitch(active=False))
    df = _df([
        {"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "NVDA", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0},
    ])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert [i.symbol for i in broker.submitted] == ["AAPL"]


def test_no_sleeve_short_leaves_buys_unchanged(monkeypatch):
    """A sleeve LONG reserves nothing: main_pipeline's BUYs are as before."""
    long_sleeve = _sleeve_short(95_000.0)
    broker = MockBroker(positions=[long_sleeve], equity=100_000.0)
    _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=_make_ts_store({}),
        kill_switch=_FakeKillSwitch(active=False))
    df = _df([
        {"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "NVDA", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0},
    ])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert [i.symbol for i in broker.submitted] == ["AAPL", "NVDA"]


def test_spendable_cash_helpers():
    acct = AccountSnapshot(equity=100_000.0, cash=40_000.0, buying_power=40_000.0)
    f = main_orchestrator._spendable_cash_after_sleeve_shorts
    assert f([_pos("AAPL", 5.0)], acct) is None                      # no sleeve short
    # 30k short + 5% cushion = 31.5k kept back.
    assert f([_sleeve_short(-30_000.0)], acct) == pytest.approx(8_500.0)
    assert f([_sleeve_short(-50_000.0)], acct) == 0.0                # never negative
    bad = _sleeve_short(-1.0)
    bad.market_value = float("nan")
    assert f([bad], acct) == 0.0                                     # unmeasured: reserve all
    assert f([_sleeve_short(-1.0)], None) == 0.0

    d = main_orchestrator._fill_cash_delta
    buy = OrderIntent(strategy_id="main_pipeline", symbol="AAPL", side=OrderSide.BUY, qty=10)
    sell = OrderIntent(strategy_id="main_pipeline", symbol="AAPL", side=OrderSide.SELL, qty=10)
    px = {"AAPL": 100.0}
    filled = OrderResult("c", "b", OrderStatus.FILLED, filled_qty=10, filled_avg_price=101.0)
    rejected = OrderResult("c", None, OrderStatus.REJECTED)
    accepted = OrderResult("c", "b", OrderStatus.ACCEPTED)
    assert d(buy, filled, px) == pytest.approx(-1010.0)
    assert d(buy, accepted, px) == pytest.approx(-1000.0)
    assert d(buy, rejected, px) == 0.0
    assert d(sell, filled, px) == pytest.approx(1010.0)
    assert d(sell, accepted, px) == 0.0
    assert d(buy, accepted, {}) == float("-inf")


def test_probe_closed_trade_count_runs_off_the_event_loop(monkeypatch):
    # Batch review #4 (2026-11-26): the count's sync DB reads ran on the event
    # loop inside async _execute_broker_orders (CLAUDE.md: no blocking I/O in
    # async def). It now runs in a worker thread; a raise still fails closed.
    import threading

    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch, closed=0)
    seen = []

    def _count():
        seen.append(threading.current_thread() is threading.main_thread())
        return 0

    monkeypatch.setattr(main_orchestrator, "_model_paper_closed_count", _count)
    df = _probe_df([{"Symbol": "AGNC", "Action Signal": "BUY", "Price": 10.0}])
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))
    assert seen == [False]


# ---------------------------------------------------------------------------
# Free-cash pre-check (main-buy-cash-precheck, 2026-12-03): a main_pipeline BUY
# the paper store would reject for cash is skipped before the pacer, the risk
# gate and the quote fetch.
# ---------------------------------------------------------------------------

def _cash_stack(monkeypatch, broker):
    """Enabled paper stack + a counting pacer + a decision recorder spy."""
    import execution.priority_queue as pq

    waits: list = []

    class _CountingPacer(pq.RateWindowPacer):
        async def wait_for_slot(self):
            waits.append(1)
            await super().wait_for_slot()

    monkeypatch.setattr(pq, "RateWindowPacer", _CountingPacer)
    tel = _install_enabled_broker_stack(
        monkeypatch, broker=broker, ts_store=_make_ts_store({"MSFT": 5.0}),
        kill_switch=_FakeKillSwitch(active=False))
    recorders: list = []

    def _new(cycle_id, now):
        from data.entry_decision_store import EntryDecisionRecorder

        r = EntryDecisionRecorder(cycle_id or "c1", now)
        recorders.append(r)
        return r

    monkeypatch.setattr(main_orchestrator, "_new_entry_decision_recorder", _new)
    return tel, waits, recorders


def _run_cash(df):
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False))


def _reasons(recorders):
    return {d.symbol: (d.outcome, d.reason) for r in recorders for d in r.decisions()}


def test_buy_far_over_free_cash_is_skipped_before_submission(monkeypatch):
    broker = MockBroker(equity=1_000_000.0, buying_power=700.0)
    tel, waits, recorders = _cash_stack(monkeypatch, broker)
    df = _df([
        {"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "NVDA", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "AMD", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0},
    ])
    _run_cash(df)
    assert broker.submitted == []
    assert waits == []
    assert set(_reasons(recorders).values()) == {("skipped", "insufficient_cash")}
    assert len(_reasons(recorders)) == 3
    summaries = [c for c in tel.warning.call_args_list
                 if c.args and "skipped before submission" in str(c.args[0])]
    assert len(summaries) == 1
    # No per-order warning for the skips.
    assert not [c for c in tel.warning.call_args_list if c.args and str(c.args[0]).startswith("Skipping BUY")]


def test_buy_covering_an_open_short_is_left_to_the_store(monkeypatch):
    # buying_power sets short proceeds aside, but the store pays a cover from cash:
    # the pre-check must not judge a BUY of a symbol held short. (Today the pipeline
    # makes no BUY for a symbol it holds short, so this pins the guard, not a live path.)
    broker = MockBroker(positions=[_pos("AAPL", -10.0)], equity=1_000_000.0, buying_power=700.0)
    _tel, _waits, recorders = _cash_stack(monkeypatch, broker)
    _run_cash(_df([
        {"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "NVDA", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0},
    ]))
    reasons = _reasons(recorders)
    assert reasons.get("NVDA") == ("skipped", "insufficient_cash")
    assert reasons.get("AAPL") != ("skipped", "insufficient_cash")


def test_priority_queue_drain_spends_no_slot_on_a_cash_skipped_buy(monkeypatch):
    # Live runs the priority queue (EXECUTION_PRIORITY_QUEUE_ENABLED): its drain paced
    # every queued order before the cash pre-check ran, so 25 cash-skipped BUYs still
    # cost ~160 s (2026-12-03 15:15 ET). Skipped orders must spend no pacing slot.
    import execution.priority_queue as pq

    slot_waits: list = []
    orig = pq.LeakyBucketPriorityQueue.wait_for_slot

    async def _counting(self):
        slot_waits.append(1)
        await orig(self)

    monkeypatch.setattr(pq.LeakyBucketPriorityQueue, "wait_for_slot", _counting)
    monkeypatch.setattr(main_orchestrator.settings, "EXECUTION_PRIORITY_QUEUE_ENABLED", True, raising=False)
    broker = MockBroker(equity=1_000_000.0, buying_power=700.0)
    _tel, _waits, recorders = _cash_stack(monkeypatch, broker)
    _run_cash(_df([
        {"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "NVDA", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "AMD", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0},
    ]))
    assert broker.submitted == []
    assert set(_reasons(recorders).values()) == {("skipped", "insufficient_cash")}
    assert slot_waits == []


def test_priority_queue_drain_still_paces_orders_it_submits(monkeypatch):
    import execution.priority_queue as pq

    slot_waits: list = []
    orig = pq.LeakyBucketPriorityQueue.wait_for_slot

    async def _counting(self):
        slot_waits.append(1)
        await orig(self)

    monkeypatch.setattr(pq.LeakyBucketPriorityQueue, "wait_for_slot", _counting)
    monkeypatch.setattr(main_orchestrator.settings, "EXECUTION_PRIORITY_QUEUE_ENABLED", True, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "EXECUTION_QUEUE_LEAK_RATE_PER_SEC", 0.0, raising=False)
    broker = MockBroker(equity=1_000_000.0, buying_power=50_000.0)
    _cash_stack(monkeypatch, broker)
    _run_cash(_df([
        {"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.01, "Price": 100.0},
        {"Symbol": "NVDA", "Action Signal": "STRONG BUY", "Kelly Target": 0.01, "Price": 100.0},
    ]))
    assert sorted(i.symbol for i in broker.submitted) == ["AAPL", "NVDA"]
    assert len(slot_waits) == 2


def test_buy_under_free_cash_is_submitted(monkeypatch):
    broker = MockBroker(equity=1_000_000.0, buying_power=50_000.0)
    _tel, waits, _rec = _cash_stack(monkeypatch, broker)
    _run_cash(_df([{"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.01, "Price": 100.0}]))
    assert [i.symbol for i in broker.submitted] == ["AAPL"]
    assert waits == [1]


def test_buy_over_cash_by_less_than_the_margin_is_left_to_the_store(monkeypatch):
    # Cycle cost ~10,000 vs free cash 9,500: 5% over, inside the 10% margin.
    broker = MockBroker(equity=1_000_000.0, buying_power=9_500.0)
    _cash_stack(monkeypatch, broker)
    _run_cash(_df([{"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.01, "Price": 100.0}]))
    assert [i.symbol for i in broker.submitted] == ["AAPL"]


def test_sell_earlier_in_the_loop_frees_cash_for_a_later_buy(monkeypatch):
    class _FillingBroker(MockBroker):
        async def submit_order(self, intent):
            self.submitted.append(intent)
            if intent.side == OrderSide.SELL:
                return OrderResult(intent.client_order_id or "", "b", OrderStatus.FILLED,
                                   filled_qty=intent.qty, filled_avg_price=200.0)
            return OrderResult(intent.client_order_id or "", "b", OrderStatus.ACCEPTED)

    broker = _FillingBroker(positions=[_pos("MSFT", 50.0)], equity=1_000_000.0, buying_power=100.0)
    _cash_stack(monkeypatch, broker)
    _run_cash(_df([
        {"Symbol": "MSFT", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 200.0},
        {"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.005, "Price": 100.0},
    ]))
    assert [(i.symbol, i.side) for i in broker.submitted] == [
        ("MSFT", OrderSide.SELL), ("AAPL", OrderSide.BUY)]


@pytest.mark.parametrize("bp", [float("nan"), None])
def test_unmeasurable_buying_power_means_no_precheck(monkeypatch, bp):
    broker = MockBroker(equity=1_000_000.0, buying_power=50_000.0)

    async def _acct():
        return AccountSnapshot(equity=1_000_000.0, cash=1.0,
                               buying_power=bp)  # type: ignore[arg-type]

    monkeypatch.setattr(broker, "get_account", _acct)
    _cash_stack(monkeypatch, broker)
    _run_cash(_df([{"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.1, "Price": 100.0}]))
    assert [i.symbol for i in broker.submitted] == ["AAPL"]


def test_nan_price_is_not_skipped_by_the_free_cash_precheck(monkeypatch):
    broker = MockBroker(equity=1_000_000.0, buying_power=1.0)
    _tel, _waits, recorders = _cash_stack(monkeypatch, broker)
    _run_cash(_df([{"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.1,
                    "Price": float("nan")}]))
    assert ("skipped", "insufficient_cash") not in _reasons(recorders).values()
