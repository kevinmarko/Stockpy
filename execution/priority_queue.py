"""
execution/priority_queue.py
============================
Opt-in leaky-bucket priority queue for order SUBMISSION ORDERING/PACING only
(``settings.EXECUTION_PRIORITY_QUEUE_ENABLED``, default False).

This module controls **which OrderIntent goes to
OrderManager.submit_order_with_idempotency next**, and paces submissions to a
configurable rate. It does NOT duplicate, replace, or bypass:

* ``execution/risk_gate.py``'s ``PreTradeRiskGate.max_order_rate_check`` — the
  hard cap on order submissions per minute. That remains the sole
  authorization gate; this queue can only ever slow submissions down or
  reorder them, never let more through than the risk gate would otherwise
  allow.
* ``execution/kill_switch.py`` — the global halt authority.

URGENT-priority intents (risk-reducing: SELL/TRIM/stop-loss/exit) always
drain before NORMAL-priority intents (new BUY entries), regardless of
insertion order — the intent behind "prioritizes risk-reducing executions
... during heavy load" from the original roadmap item. Within the same
priority tier, ordering is FIFO by insertion sequence.

Disabled (default) mode is a pure FIFO pass-through with zero pacing delay,
so the queue is a behavior-preserving no-op unless explicitly enabled.
"""

from __future__ import annotations

import heapq
import itertools
import time
from typing import Awaitable, Callable, Generic, List, Optional, TypeVar

from execution.broker_base import OrderIntent, OrderPriority

T = TypeVar("T")

# URGENT must sort before NORMAL in the heap (lower value = higher priority).
_PRIORITY_RANK = {
    OrderPriority.URGENT: 0,
    OrderPriority.NORMAL: 1,
}


class LeakyBucketPriorityQueue(Generic[T]):
    """Sync, in-process priority queue with a leaky-bucket admission pace.

    Not thread-safe by design — intended to be drained sequentially inside a
    single caller's existing loop (e.g.
    ``main_orchestrator._execute_broker_orders``), not shared across threads
    or a separate event loop.

    Parameters
    ----------
    leak_rate_per_sec:
        Maximum admissions per second when draining via ``wait_for_slot``.
        ``<= 0`` disables pacing entirely (every ``wait_for_slot`` call
        returns immediately) — used for the disabled/pass-through mode.
    """

    def __init__(
        self,
        leak_rate_per_sec: float = 2.0,
        *,
        clock: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], Awaitable[None]]] = None,
    ) -> None:
        self._leak_rate = leak_rate_per_sec
        # Injectable for tests; default to the monotonic clock / asyncio.sleep.
        self._clock = clock or time.monotonic
        self._sleep = sleep
        self._heap: List[tuple] = []
        self._counter = itertools.count()  # stable FIFO tiebreaker within a tier
        self._last_admitted_at: Optional[float] = None

    def push(self, item: T, priority: OrderPriority) -> None:
        """Enqueue ``item`` under ``priority``. FIFO within the same tier."""
        rank = _PRIORITY_RANK.get(priority, _PRIORITY_RANK[OrderPriority.NORMAL])
        heapq.heappush(self._heap, (rank, next(self._counter), item))

    def __len__(self) -> int:
        return len(self._heap)

    def pop(self) -> T:
        """Pop and return the highest-priority (then oldest) item. Raises
        ``IndexError`` on an empty queue, matching ``heapq``/list semantics."""
        _, _, item = heapq.heappop(self._heap)
        return item

    async def wait_for_slot(self) -> None:
        """Block (via ``asyncio.sleep``) until the leaky bucket has capacity
        for one more admission. A non-positive ``leak_rate_per_sec`` disables
        pacing — returns immediately every time."""
        import asyncio

        if self._leak_rate <= 0:
            return
        min_interval = 1.0 / self._leak_rate
        now = self._clock()
        if self._last_admitted_at is not None:
            elapsed = now - self._last_admitted_at
            remaining = min_interval - elapsed
            if remaining > 0:
                await (self._sleep or asyncio.sleep)(remaining)
        self._last_admitted_at = self._clock()

    async def drain_one(self) -> T:
        """Wait for a pacing slot, then pop and return the next item.
        Convenience combinator for the common "pace then submit" loop shape."""
        await self.wait_for_slot()
        return self.pop()


#: Share of MAX_ORDER_RATE_PER_MIN the drain paces to. Below 1.0 so the
#: risk gate's wall-clock 60 s window (stamped at check time, after the
#: pacing slot and any per-order work) never sees an 11th order inside 60 s.
RATE_CAP_HEADROOM = 0.9


def effective_leak_rate(leak_rate_per_sec: float, max_order_rate_per_min: Optional[float]) -> float:
    """The drain rate actually used: ``leak_rate_per_sec``, but never faster
    than ``RATE_CAP_HEADROOM x MAX_ORDER_RATE_PER_MIN / 60``.

    ``PreTradeRiskGate.max_order_rate_check`` hard-refuses (drops) any order
    past ``MAX_ORDER_RATE_PER_MIN`` in 60 s. Draining at the configured 2/s
    against a 10/min cap meant the 11th+ order of a busy cycle was refused
    and lost (2026-10-09). Pacing under the cap lets every order through; the
    gate itself is unchanged and still authoritative.

    A non-positive or NaN ``leak_rate_per_sec`` keeps its meaning (pacing
    disabled, returned as 0.0); +inf is paced to the cap; a missing, non-finite or non-positive rate cap leaves
    the configured rate as is (the gate then decides alone).
    """
    import math

    try:
        leak = float(leak_rate_per_sec)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(leak) or leak <= 0:
        return 0.0  # pacing disabled, as a non-positive rate always meant
    try:
        cap = float(max_order_rate_per_min) if max_order_rate_per_min is not None else float("nan")
    except (TypeError, ValueError):
        cap = float("nan")
    if not math.isfinite(cap) or cap <= 0:
        return leak
    return min(leak, RATE_CAP_HEADROOM * cap / 60.0)


def classify_priority(intent: OrderIntent) -> OrderPriority:
    """Default classification: SELL/TRIM-flavored intents are URGENT
    (risk-reducing), everything else is NORMAL. Callers that already know an
    intent's semantic role (e.g. main_orchestrator's existing SELL/TRIM/BUY
    branching) should set ``OrderIntent.priority`` directly rather than
    relying on this heuristic, which only inspects ``side``."""
    from execution.broker_base import OrderSide

    if intent.side == OrderSide.SELL:
        return OrderPriority.URGENT
    return OrderPriority.NORMAL


class RateWindowPacer:
    """Sliding-window pacer for the INLINE submission path (queue disabled).

    Admits at most ``max_per_window`` submissions in any ``window_s`` seconds
    and sleeps only when the next one would exceed that, so a cycle with a
    handful of orders is never delayed, and a busy one waits instead of having
    orders 11+ refused (and dropped) by ``PreTradeRiskGate.max_order_rate_check``.
    ``max_per_window`` is ``MAX_ORDER_RATE_PER_MIN - 1`` and the window
    ``60 s + margin``: the gate stamps an order a little after its admission,
    so one slot and the margin absorb that gap. The gate is unchanged and
    still authoritative. A missing/non-positive cap disables pacing.
    """

    def __init__(
        self,
        max_order_rate_per_min: Optional[float],
        *,
        margin_s: float = 1.0,
        clock: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], Awaitable[None]]] = None,
    ) -> None:
        import math
        from collections import deque

        try:
            cap = float(max_order_rate_per_min) if max_order_rate_per_min is not None else float("nan")
        except (TypeError, ValueError):
            cap = float("nan")
        self._limit = max(1, int(cap) - 1) if math.isfinite(cap) and cap >= 1 else None
        self._window = 60.0 + max(0.0, float(margin_s))
        self._clock = clock or time.monotonic
        self._sleep = sleep
        self._admitted: "deque[float]" = deque()

    async def wait_for_slot(self) -> None:
        import asyncio

        if self._limit is None:
            return
        now = self._clock()
        while self._admitted and self._admitted[0] <= now - self._window:
            self._admitted.popleft()
        if len(self._admitted) >= self._limit:
            wait = self._admitted[0] + self._window - now
            if wait > 0:
                await (self._sleep or asyncio.sleep)(wait)
            now = self._clock()
            while self._admitted and self._admitted[0] <= now - self._window:
                self._admitted.popleft()
        self._admitted.append(self._clock())
