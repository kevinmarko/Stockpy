"""tests/test_priority_queue_rate_pacing.py

Regression for the 2026-10-09 dropped orders: the priority queue drained at
EXECUTION_QUEUE_LEAK_RATE_PER_SEC (2/s) while PreTradeRiskGate's
max_order_rate_check hard-refuses any order past MAX_ORDER_RATE_PER_MIN (10)
in a 60 s window, so the 11th+ order of a busy cycle was refused and lost.
The drain is now paced by ``effective_leak_rate`` under the cap; the gate is
unchanged.
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone

import pytest

from execution.broker_base import OrderIntent, OrderPriority, OrderSide
from execution.priority_queue import (
    RATE_CAP_HEADROOM,
    LeakyBucketPriorityQueue,
    effective_leak_rate,
)
from execution.risk_gate import PreTradeRiskGate, RiskContext

T0 = datetime(2026, 10, 9, 15, 0, tzinfo=timezone.utc)


class _FakeClock:
    """One clock for both the queue (monotonic seconds) and the gate (UTC)."""

    def __init__(self) -> None:
        self.t = 0.0

    def monotonic(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)

    def utc(self) -> datetime:
        return T0 + timedelta(seconds=self.t)


def _drain(n_orders: int, leak_rate: float, rate_cap: int, work_s: float = 0.0):
    """Drain ``n_orders`` SELL intents through the queue into the real rate
    check; return (passed, refused). ``work_s`` is per-order time spent
    between the pacing slot and the gate's check (submission overhead)."""
    clock = _FakeClock()
    gate = PreTradeRiskGate(max_order_rate_per_min=rate_cap)
    q = LeakyBucketPriorityQueue(leak_rate_per_sec=leak_rate, clock=clock.monotonic, sleep=clock.sleep)
    for i in range(n_orders):
        q.push(OrderIntent(strategy_id="main_pipeline", symbol=f"S{i:02d}", side=OrderSide.SELL, qty=1.0),
               OrderPriority.URGENT)

    async def run():
        passed = refused = 0
        while len(q) > 0:
            intent = await q.drain_one()
            clock.t += work_s
            res = gate.max_order_rate_check(intent, RiskContext(timestamp=clock.utc()))
            if res.passed:
                passed += 1
            else:
                refused += 1
        return passed, refused

    return asyncio.run(run())


def test_old_pacing_drops_orders_past_the_cap():
    """The bug: 2/s against 10/min refuses 2 of 12 sells."""
    assert _drain(12, leak_rate=2.0, rate_cap=10) == (10, 2)


@pytest.mark.parametrize("work_s", [0.0, 0.4, 0.6])
def test_twelve_sells_in_one_cycle_all_submit(work_s):
    rate = effective_leak_rate(2.0, 10)
    assert rate == pytest.approx(RATE_CAP_HEADROOM * 10 / 60)
    assert _drain(12, leak_rate=rate, rate_cap=10, work_s=work_s) == (12, 0)


def test_twenty_five_orders_all_submit():
    assert _drain(25, leak_rate=effective_leak_rate(2.0, 10), rate_cap=10) == (25, 0)


def test_slower_configured_rate_is_kept():
    assert effective_leak_rate(0.05, 10) == 0.05


@pytest.mark.parametrize("leak", [0.0, -1.0, float("nan"), "x"])
def test_disabled_pacing_stays_disabled(leak):
    assert effective_leak_rate(leak, 10) == 0.0


@pytest.mark.parametrize("cap", [None, 0, -5, float("nan"), "x"])
def test_unusable_rate_cap_leaves_the_configured_rate(cap):
    assert effective_leak_rate(2.0, cap) == 2.0


def test_infinite_leak_is_paced_to_the_cap():
    assert math.isclose(effective_leak_rate(float("inf"), 10), RATE_CAP_HEADROOM * 10 / 60)
