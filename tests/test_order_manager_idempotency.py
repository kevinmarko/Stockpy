"""
tests/test_order_manager_idempotency.py
=========================================
Verifies that submitting the same OrderIntent twice via OrderManager results
in exactly ONE order at the broker (idempotency guarantee).

Uses a mock broker (no real network calls needed).

Tests
-----
- test_same_intent_submitted_once         — duplicate call → single broker call
- test_different_symbol_two_orders        — distinct intents → two broker calls
- test_dry_run_no_broker_call             — dry_run=True → zero broker calls
- test_client_order_id_deterministic      — same params → same client_order_id
- test_client_order_id_different_symbols  — different symbol → different ID
- test_retry_on_transient_error           — ERROR on first → retry → success
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from execution.broker_base import (
    BrokerBase,
    OrderIntent,
    OrderResult,
    OrderSide,
    OrderStatus,
    OrderType,
)
from execution.order_manager import OrderManager, make_client_order_id


# ---------------------------------------------------------------------------
# Mock broker
# ---------------------------------------------------------------------------

class MockBroker(BrokerBase):
    """In-memory broker stub for idempotency tests."""

    def __init__(self) -> None:
        self.submitted: list[OrderIntent] = []

    async def submit_order(self, intent: OrderIntent) -> OrderResult:
        self.submitted.append(intent)
        return OrderResult(
            client_order_id=intent.client_order_id or "",
            broker_order_id=f"mock-{len(self.submitted)}",
            status=OrderStatus.ACCEPTED,
        )

    async def cancel_order(self, broker_order_id: str) -> bool:
        return True

    async def get_open_positions(self):
        return []

    async def get_account(self):
        from execution.broker_base import AccountSnapshot
        return AccountSnapshot(equity=100_000.0, cash=100_000.0, buying_power=200_000.0)

    async def get_orders(self, status=None, limit=100):
        return []

    async def stream_trade_updates(self):
        return
        yield  # make it a generator


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _intent(symbol: str = "AAPL", qty: float = 1.0) -> OrderIntent:
    return OrderIntent(
        strategy_id="test_strategy",
        symbol=symbol,
        side=OrderSide.BUY,
        qty=qty,
        order_type=OrderType.MARKET,
    )


_FIXED_TS = datetime(2024, 1, 15, 10, 0, 0)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_same_intent_submitted_once():
    """Submitting the same intent twice → only one broker call."""
    broker = MockBroker()
    om = OrderManager(broker, dry_run=False)

    intent = _intent("AAPL")
    r1 = asyncio.run(om.submit_order_with_idempotency(intent, timestamp=_FIXED_TS))
    r2 = asyncio.run(om.submit_order_with_idempotency(intent, timestamp=_FIXED_TS))

    assert len(broker.submitted) == 1, (
        f"Expected 1 broker call, got {len(broker.submitted)}"
    )
    assert r1.status == OrderStatus.ACCEPTED
    assert r2.status == OrderStatus.ACCEPTED  # returned from local dedup cache
    # Both calls return the same client_order_id
    assert r1.client_order_id == r2.client_order_id


def test_different_symbol_two_orders():
    """Two intents for different symbols both reach the broker."""
    broker = MockBroker()
    om = OrderManager(broker, dry_run=False)

    r1 = asyncio.run(om.submit_order_with_idempotency(_intent("AAPL"), timestamp=_FIXED_TS))
    r2 = asyncio.run(om.submit_order_with_idempotency(_intent("MSFT"), timestamp=_FIXED_TS))

    assert len(broker.submitted) == 2
    assert r1.client_order_id != r2.client_order_id


def test_dry_run_no_broker_call():
    """dry_run=True → zero network calls, status=ACCEPTED returned."""
    broker = MockBroker()
    om = OrderManager(broker, dry_run=True)

    result = asyncio.run(om.submit_order_with_idempotency(_intent("SPY"), timestamp=_FIXED_TS))

    assert len(broker.submitted) == 0, "dry_run must not reach broker.submit_order"
    assert result.status == OrderStatus.ACCEPTED
    assert result.broker_order_id is None  # no broker round-trip


def test_client_order_id_deterministic():
    """Same inputs always produce the same client_order_id."""
    coid1 = make_client_order_id(
        "strat", "AAPL", "buy", 1.0, timestamp=_FIXED_TS
    )
    coid2 = make_client_order_id(
        "strat", "AAPL", "buy", 1.0, timestamp=_FIXED_TS
    )
    assert coid1 == coid2


def test_client_order_id_different_symbols():
    """Different symbols → different client_order_ids."""
    coid_aapl = make_client_order_id("strat", "AAPL", "buy", 1.0, timestamp=_FIXED_TS)
    coid_msft = make_client_order_id("strat", "MSFT", "buy", 1.0, timestamp=_FIXED_TS)
    assert coid_aapl != coid_msft


def test_client_order_id_no_delimiter_collision():
    """A literal '|' inside strategy_id/symbol must not let two genuinely
    different order tuples collide on the same client_order_id (the old
    raw '|'-joined canonicalization made ('X', 'A|B', ...) and ('X|A', 'B',
    ...) produce byte-identical ids)."""
    coid_a = make_client_order_id("X", "A|B", "buy", 1.0, timestamp=_FIXED_TS)
    coid_b = make_client_order_id("X|A", "B", "buy", 1.0, timestamp=_FIXED_TS)
    assert coid_a != coid_b


def test_concurrent_submissions_of_same_intent_reach_broker_once():
    """Two concurrent asyncio calls for the SAME client_order_id must not
    both reach the broker -- the check-then-act dedup race (Finding 19)."""

    class SlowBroker(MockBroker):
        """submit_order awaits before recording, widening the race window
        that used to let two concurrent callers both pass the dedup check
        before either registered the coid."""

        async def submit_order(self, intent: OrderIntent) -> OrderResult:
            await asyncio.sleep(0.05)
            return await super().submit_order(intent)

    broker = SlowBroker()
    om = OrderManager(broker, dry_run=False)
    intent = _intent("AAPL")

    async def main():
        results = await asyncio.gather(
            om.submit_order_with_idempotency(intent, timestamp=_FIXED_TS),
            om.submit_order_with_idempotency(intent, timestamp=_FIXED_TS),
        )
        return results

    r1, r2 = asyncio.run(main())

    assert len(broker.submitted) == 1, (
        f"Expected exactly 1 broker call for concurrent duplicate submissions, "
        f"got {len(broker.submitted)}"
    )
    assert r1.client_order_id == r2.client_order_id
    assert r1.status == OrderStatus.ACCEPTED
    assert r2.status == OrderStatus.ACCEPTED


def test_risk_gate_configured_without_context_fails_closed(caplog):
    """A risk gate configured on OrderManager but no risk_context supplied to
    a call used to skip ALL pre-trade checks and submit anyway (only a
    WARNING). Opus API audit f0571 (2026-11-30): it now fails closed -- an
    ERROR result naming ``missing_context``, no broker call, and the coid is
    NOT registered, so a later call that does pass a context can still submit.
    """
    import logging
    from execution.risk_gate import PreTradeRiskGate, RiskContext

    class _PassingGate(PreTradeRiskGate):
        def run_all(self, intent, context, *, skip=()):
            return True, []

    broker = MockBroker()
    om = OrderManager(broker, dry_run=False, risk_gate=_PassingGate())

    with caplog.at_level(logging.WARNING, logger="execution.order_manager"):
        result = asyncio.run(
            om.submit_order_with_idempotency(_intent("AAPL"), timestamp=_FIXED_TS)
        )

    assert result.status == OrderStatus.ERROR
    assert result.error_message.startswith("PRE-TRADE GATE [missing_context]")
    assert broker.submitted == []
    assert result.client_order_id not in om._submitted
    errors = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("risk_context" in msg.lower() for msg in errors), errors

    # Not registered: the same order with a context goes through.
    ok = asyncio.run(
        om.submit_order_with_idempotency(
            _intent("AAPL"), timestamp=_FIXED_TS, risk_context=RiskContext()
        )
    )
    assert ok.status == OrderStatus.ACCEPTED
    assert len(broker.submitted) == 1


def test_no_risk_gate_without_context_still_submits():
    """The gate-less path (risk_gate=None) is unchanged: no context needed."""
    broker = MockBroker()
    om = OrderManager(broker, dry_run=False)
    result = asyncio.run(
        om.submit_order_with_idempotency(_intent("AAPL"), timestamp=_FIXED_TS)
    )
    assert result.status == OrderStatus.ACCEPTED
    assert len(broker.submitted) == 1


def test_risk_gate_configured_with_context_logs_no_warning(caplog):
    """When risk_context IS supplied, no 'skipped' warning should fire."""
    import logging
    from execution.risk_gate import PreTradeRiskGate, RiskContext

    broker = MockBroker()
    om = OrderManager(broker, dry_run=False, risk_gate=PreTradeRiskGate())

    with caplog.at_level(logging.WARNING, logger="execution.order_manager"):
        asyncio.run(
            om.submit_order_with_idempotency(
                _intent("AAPL"), timestamp=_FIXED_TS, risk_context=RiskContext()
            )
        )

    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert not any("risk_context" in msg.lower() for msg in warnings)


def test_retry_on_transient_error():
    """First submission returns ERROR → retry → second attempt succeeds."""

    class FlakyBroker(MockBroker):
        def __init__(self):
            super().__init__()
            self._call_count = 0

        async def submit_order(self, intent: OrderIntent) -> OrderResult:
            self._call_count += 1
            if self._call_count == 1:
                return OrderResult(
                    client_order_id=intent.client_order_id or "",
                    broker_order_id=None,
                    status=OrderStatus.ERROR,
                    error_message="transient network hiccup",
                )
            return await super().submit_order(intent)

    broker = FlakyBroker()
    om = OrderManager(broker, dry_run=False, max_retries=1, retry_delay_seconds=0.0)

    result = asyncio.run(om.submit_order_with_idempotency(_intent("AAPL"), timestamp=_FIXED_TS))

    assert result.status == OrderStatus.ACCEPTED
    assert broker._call_count == 2, "Should have attempted exactly 2 times"


# ---------------------------------------------------------------------------
# Agentic dry-run refusal (execution/dryrun_markers.py)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("om_dry_run", [False, True])
def test_dry_run_strategy_intent_is_refused_before_any_broker_call(om_dry_run):
    """A synthetic /rh-agentic-dryrun intent never reaches a broker (or the dedup set)."""
    from execution.dryrun_markers import DRY_RUN_STRATEGY_ID
    broker = MockBroker()
    om = OrderManager(broker, dry_run=om_dry_run)
    intent = _intent("F")
    intent.strategy_id = DRY_RUN_STRATEGY_ID
    result = asyncio.run(om.submit_order_with_idempotency(intent, timestamp=_FIXED_TS))
    assert broker.submitted == []
    assert result.status == OrderStatus.ERROR
    assert "DRY-RUN REFUSED" in (result.error_message or "")
    assert om._submitted == set()


def test_marked_decision_context_is_refused():
    broker = MockBroker()
    om = OrderManager(broker, dry_run=False)
    intent = _intent("F")
    intent.decision_context = {"synthetic": True}
    result = asyncio.run(om.submit_order_with_idempotency(intent, timestamp=_FIXED_TS))
    assert broker.submitted == [] and result.status == OrderStatus.ERROR


def test_dry_run_coid_prefix_intent_is_refused():
    broker = MockBroker()
    om = OrderManager(broker, dry_run=False)
    intent = _intent("F")
    intent.client_order_id = "dryrun-" + "a" * 48
    result = asyncio.run(om.submit_order_with_idempotency(intent, timestamp=_FIXED_TS))
    assert broker.submitted == [] and result.status == OrderStatus.ERROR
    assert "dry_run_client_order_id" in (result.error_message or "")


def test_intent_simulate_flag_is_not_a_dry_run_refusal():
    """``OrderIntent.dry_run`` is the manager's simulate flag, never a dry-run marker:
    with the manager live it is overwritten and the order takes the normal path."""
    broker = MockBroker()
    om = OrderManager(broker, dry_run=False)
    intent = _intent("F")
    intent.dry_run = True
    result = asyncio.run(om.submit_order_with_idempotency(intent, timestamp=_FIXED_TS))
    assert len(broker.submitted) == 1 and result.status == OrderStatus.ACCEPTED
    assert "DRY-RUN REFUSED" not in (result.error_message or "")


def test_ordinary_intent_with_unrelated_context_still_submits():
    """``synthetic_inputs`` (a real queue-context key) is not a dry-run marker."""
    broker = MockBroker()
    om = OrderManager(broker, dry_run=False)
    intent = _intent("F")
    intent.decision_context = {"synthetic_inputs": True, "regime": "neutral"}
    result = asyncio.run(om.submit_order_with_idempotency(intent, timestamp=_FIXED_TS))
    assert len(broker.submitted) == 1 and result.status == OrderStatus.ACCEPTED


class _RejectThenAcceptBroker(MockBroker):
    """First call REJECTED (e.g. stale quote), later calls ACCEPTED."""

    async def submit_order(self, intent: OrderIntent) -> OrderResult:
        self.submitted.append(intent)
        if len(self.submitted) == 1:
            return OrderResult(
                client_order_id=intent.client_order_id or "",
                broker_order_id=None,
                status=OrderStatus.REJECTED,
                error_message="stale quote",
            )
        return OrderResult(
            client_order_id=intent.client_order_id or "",
            broker_order_id=f"mock-{len(self.submitted)}",
            status=OrderStatus.ACCEPTED,
        )


def test_rejected_order_stays_retryable():
    """Codebase review 2026-11-22: a REJECTED result used to register the coid,
    so the retry got a synthetic ACCEPTED and never reached the broker."""
    broker = _RejectThenAcceptBroker()
    om = OrderManager(broker, dry_run=False, max_retries=0)
    intent = _intent("AAPL")
    r1 = asyncio.run(om.submit_order_with_idempotency(intent, timestamp=_FIXED_TS))
    assert r1.status == OrderStatus.REJECTED
    assert om._submitted == set()
    r2 = asyncio.run(om.submit_order_with_idempotency(intent, timestamp=_FIXED_TS))
    assert r2.status == OrderStatus.ACCEPTED
    assert r2.broker_order_id == "mock-2"
    assert len(broker.submitted) == 2


def test_duplicate_returns_the_original_broker_result():
    broker = MockBroker()
    om = OrderManager(broker, dry_run=False)
    intent = _intent("AAPL")
    r1 = asyncio.run(om.submit_order_with_idempotency(intent, timestamp=_FIXED_TS))
    r2 = asyncio.run(om.submit_order_with_idempotency(intent, timestamp=_FIXED_TS))
    assert r2 is r1
    assert r2.broker_order_id == "mock-1"


# ---------------------------------------------------------------------------
# risk_skip (forward-test-sleeve-regime-exemption, 2026-11-23)
# ---------------------------------------------------------------------------

class TestRiskSkip:
    def _intent(self):
        from execution.broker_base import OrderIntent, OrderSide, OrderType

        return OrderIntent(symbol="SPY", side=OrderSide.BUY, qty=1.0,
                           order_type=OrderType.MARKET, strategy_id="t/skip")

    def test_unknown_name_raises_at_construction(self):
        with pytest.raises(ValueError, match="hmm_regim"):
            OrderManager(MagicMock(), risk_skip={"hmm_regim"})

    @pytest.mark.parametrize("skip,expected", [
        ((), frozenset()),
        (("hmm_regime", "macro_kill_switch"), frozenset({"hmm_regime", "macro_kill_switch"})),
    ])
    def test_skip_reaches_run_all(self, skip, expected, monkeypatch):
        from execution.broker_base import OrderResult, OrderStatus
        from execution.risk_gate import RiskContext

        monkeypatch.setattr("execution.kill_switch.GlobalKillSwitch.is_active",
                            lambda self, *a, **k: False, raising=False)
        gate = MagicMock()
        gate.run_all.return_value = (True, [])
        broker = MagicMock()
        broker.submit_order = AsyncMock(side_effect=lambda i: OrderResult(
            i.client_order_id, "b1", OrderStatus.FILLED))
        om = OrderManager(broker, risk_gate=gate, risk_skip=skip)
        asyncio.run(om.submit_order_with_idempotency(self._intent(), risk_context=RiskContext()))
        assert gate.run_all.call_count == 1
        assert gate.run_all.call_args.kwargs["skip"] == expected
