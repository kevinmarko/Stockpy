"""
execution/broker_base.py
========================
Abstract base class (BrokerBase) defining the minimal async interface every
concrete broker adapter must satisfy.  Strategy and order-management code
should type-annotate against BrokerBase — never against a concrete adapter —
so swapping paper ↔ live ↔ mock requires only a single DI change in the
orchestrator.

Design notes
------------
* All methods are **async** so the orchestrator can await them inside an event
  loop without blocking the analysis pipeline.
* ``stream_trade_updates`` is an async generator that the caller must async-for
  over; it is the only long-running method and is expected to run in a
  background task.
* Concrete adapters MUST NOT fabricate state on error — raise or return a
  clearly typed failure result (e.g. OrderResult with status="error").
"""

from __future__ import annotations

import enum
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import AsyncIterator, Optional


class OrderSide(str, enum.Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(str, enum.Enum):
    MARKET = "market"
    LIMIT = "limit"


class OrderStatus(str, enum.Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"         # broker acknowledged
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"
    ERROR = "error"               # local error before broker contact


class OrderPriority(str, enum.Enum):
    """Submission-ordering hint for ``execution/priority_queue.py``'s opt-in
    leaky-bucket queue (``settings.EXECUTION_PRIORITY_QUEUE_ENABLED``). Purely
    a preference for WHICH intent gets submitted next when the queue is
    enabled — it carries no authorization weight and never bypasses
    ``execution/risk_gate.py`` or ``execution/kill_switch.py``, which remain
    the sole gating authority regardless of priority."""
    URGENT = "urgent"   # risk-reducing: SELL / TRIM / stop-loss / exit
    NORMAL = "normal"   # new BUY entries


@dataclass
class OrderIntent:
    """Caller-supplied order specification.

    ``client_order_id`` is deterministically derived by
    ``order_manager.make_client_order_id`` — callers should leave it ``None``
    and let the manager fill it in so idempotency is guaranteed.
    """
    strategy_id: str
    symbol: str
    side: OrderSide
    qty: float
    order_type: OrderType = OrderType.MARKET
    limit_price: Optional[float] = None
    time_in_force: str = "day"
    # Optional sizing-decision telemetry, not consumed by broker submission
    # itself: the quantity the per-name sizing decision targeted BEFORE any
    # portfolio-level derating (portfolio gross cap, Dual Momentum safe-asset
    # override) was applied. ``None`` for any caller that does not populate
    # it (today's exact prior behavior). See main_orchestrator.py's
    # ``_execute_broker_orders`` BUY/SELL branches for the one real producer.
    target_qty: Optional[float] = None
    # Populated by order_manager before submission; leave None at construction.
    client_order_id: Optional[str] = None
    # Multi-leg options support (spread / condor legs as list of dicts).
    # Each dict: {"symbol": str, "ratio_qty": float, "side": OrderSide}
    legs: list[dict] = field(default_factory=list)
    dry_run: bool = False
    # Only consulted when settings.EXECUTION_PRIORITY_QUEUE_ENABLED is True;
    # ignored otherwise (default NORMAL preserves today's plain submission
    # order for every existing caller that never sets this).
    priority: OrderPriority = OrderPriority.NORMAL
    # Optional decision context (execution/trade_context.py), telemetry only.
    # Never read by sizing, the risk gate, the kill switch, OrderManager or
    # make_client_order_id, so it cannot change an order or its id. Brokers
    # may ignore it; today only FMPPaperBroker forwards it to the paper
    # ledger (entry snapshot / close reason). ``None`` for every other caller.
    decision_context: Optional[dict] = None
    # Opening or adding to a SHORT equity position on the FMP paper ledger
    # (fully cash-collateralised). Only the forward-test sleeves
    # (execution/forward_test_sleeves.py) set it, for a variant whose
    # backtested position goes negative. Default False: every other caller's
    # sell-without-a-position is rejected as before. Not part of
    # make_client_order_id.
    allow_short: bool = False
    # A/B/C rule-testing arm tag (execution/rule_arm_ids.py, e.g.
    # ``"s2_atr_stop:B"``). Metadata only, like ``decision_context``: it is
    # never read by sizing, the risk gate, OrderManager or
    # ``make_client_order_id``, so it cannot change an order or its id.
    # FMPPaperBroker forwards it to ``apply_fill`` so the paper order,
    # position, entry snapshot and closed trade carry it. ``None`` = untagged.
    experiment_arm: Optional[str] = None
    # Paper session the order is for: ``None`` (or "regular") = regular hours,
    # exactly today's behavior; ``"pre"`` / ``"post"`` = an extended-hours paper
    # order, which FMPPaperBroker fills only as a LIMIT against the real
    # bid/ask (execution/extended_quotes.py). Only paper callers set it; the
    # Robinhood queue never does. Not part of ``make_client_order_id``.
    session: Optional[str] = None
    # Extended-hours paper ATR stop only: when its quote is too old for a
    # normal fill, FMPPaperBroker may fill it against the session's standing
    # quote (``ExtendedQuoteBook.peek_stop_exit``; PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED),
    # and only if the order reduces a held position. Not part of
    # ``make_client_order_id``; the Robinhood queue never sets it.
    ext_old_quote_exit: bool = False


@dataclass
class OrderResult:
    """Normalised result returned by every broker after a submit_order call."""
    client_order_id: str
    broker_order_id: Optional[str]       # None if dry-run or pre-submission error
    status: OrderStatus
    filled_qty: float = 0.0
    filled_avg_price: Optional[float] = None
    submitted_at: Optional[datetime] = None
    filled_at: Optional[datetime] = None
    error_message: Optional[str] = None
    # Extended-hours paper results only (FMPPaperBroker). On a fill, the
    # bid/ask the fill used -- {"session", "bid", "ask", "bid_size",
    # "ask_size", "quote_ts" (ISO UTC), "quote_age_s", "spread_bps",
    # "limit_price", "fill_side" ("ask" BUY / "bid" SELL),
    # "qty_over_touch_size"}. On a rejection, {"session", "reject_reason"
    # (a code from execution/extended_quotes.py), <the quote fields known>}.
    # None on every other result.
    quote_context: Optional[dict] = None
    # FMPPaperBroker equity fills only (paper volume-aware fills, 2026-11-25):
    # {"ordered_qty", "filled_qty", "cap_qty", "cap_basis", "adv_shares",
    # "adv_source", "daily_vol", "participation", "impact_bps", "impact_note",
    # "liquidity_tier", "market_cap_source", "notes": [...]} -- how the
    # participation cap and the market-impact cost were (or, with a reason,
    # were not) applied. None on every other result.
    fill_context: Optional[dict] = None


@dataclass
class AccountSnapshot:
    """Minimal account state; expand as needed."""
    equity: float
    cash: float
    buying_power: float
    currency: str = "USD"
    # True when ``equity`` includes at least one position valued at cost
    # basis because no real live mark was available (the account-level twin
    # of PositionSnapshot.mark_is_estimated). Set by the paper store; every
    # other source leaves the default False.
    mark_is_estimated: bool = False
    # The unpriced part of ``equity`` (execution/unpriced_marks.py). Filled
    # only by the paper store (data/paper_account_store.py), from the same
    # marking that produced ``equity``. ``unpriced_value`` is the gross
    # |qty x price| the store put into equity for the positions it valued at
    # cost, over the WHOLE ledger; None = the source does not report it, or
    # (with ``mark_is_estimated``) it could not be measured -- the risk gate
    # then fails closed for a risk-increasing order. ``unpriced_symbols``
    # names them; ``unpriced_has_short`` is True when one of them is short
    # (no bounded worst case). The defaults keep every other source (the
    # Robinhood queue, flatten proposals, tests) exactly as before.
    unpriced_value: Optional[float] = None
    unpriced_symbols: tuple[str, ...] = ()
    unpriced_has_short: bool = False


@dataclass
class PositionSnapshot:
    symbol: str
    qty: float           # positive = long, negative = short
    avg_entry_price: float
    market_value: float
    unrealized_pl: float
    strategy_id: Optional[str] = None
    pilot_id: Optional[str] = None
    experiment_arm: Optional[str] = None
    # True when market_value/unrealized_pl are a cost-basis placeholder
    # because no real live mark was available (see
    # PaperAccountStore._resolve_position_prices) -- never act on P&L then.
    mark_is_estimated: bool = False


@dataclass
class TradeUpdateEvent:
    """Single event from the broker's trade-update stream."""
    event_type: str              # "fill", "partial_fill", "canceled", "rejected", …
    broker_order_id: str
    client_order_id: Optional[str]
    symbol: str
    side: OrderSide
    filled_qty: float
    filled_avg_price: Optional[float]
    timestamp: datetime


class BrokerBase(ABC):
    """
    Async interface every broker adapter must implement.

    Concrete subclasses:
      * FMPPaperBroker — local SQLite paper ledger filling at live FMP quotes
        (execution/fmp_paper_broker.py; the only broker since Alpaca was
        removed 2026-09-30)
      * MockBroker    — shared in-memory, network-free stub for unit tests,
        defined in ``tests/conftest.py`` and exposed both as the importable
        ``MockBroker`` class and the ``mock_broker`` pytest fixture.

    NEVER call concrete broker methods directly from strategy or orchestrator
    code — always go through this interface + order_manager.
    """

    # ------------------------------------------------------------------
    # Order lifecycle
    # ------------------------------------------------------------------

    @abstractmethod
    async def submit_order(self, intent: OrderIntent) -> OrderResult:
        """Submit an order to the broker.

        Idempotency (via client_order_id) is enforced by order_manager
        before reaching this method; adapters should still propagate the
        client_order_id to the broker so duplicate detection works at the
        broker level too.

        Must NOT raise on expected broker rejections (e.g. insufficient
        funds, market closed) — encode them in OrderResult.status instead.
        MAY raise on unrecoverable local errors (network timeout after
        all retries, auth failure).
        """

    @abstractmethod
    async def cancel_order(self, broker_order_id: str) -> bool:
        """Cancel an open order by its broker-assigned ID.

        Returns True on success, False if the order was already terminal.
        Raises on auth / network errors.
        """

    # ------------------------------------------------------------------
    # State queries
    # ------------------------------------------------------------------

    @abstractmethod
    async def get_open_positions(self) -> list[PositionSnapshot]:
        """Return all currently open positions."""

    @abstractmethod
    async def get_account(self) -> AccountSnapshot:
        """Return current account equity / cash / buying power."""

    @abstractmethod
    async def get_orders(
        self,
        status: Optional[str] = None,
        limit: int = 100,
    ) -> list[OrderResult]:
        """Return recent orders.  ``status`` filters by OrderStatus value string."""

    # ------------------------------------------------------------------
    # Streaming (long-running background task)
    # ------------------------------------------------------------------

    @abstractmethod
    async def stream_trade_updates(self) -> AsyncIterator[TradeUpdateEvent]:
        """Async generator yielding TradeUpdateEvents from the broker stream.

        Callers must run this inside a background asyncio.Task and cancel it
        on shutdown.  Concrete implementations must handle reconnection and
        MUST NOT swallow errors silently — log CRITICAL and re-raise.

        Usage::

            async for event in broker.stream_trade_updates():
                handle(event)
        """
        # Make mypy happy with the generator return type.
        yield  # type: ignore[misc]
