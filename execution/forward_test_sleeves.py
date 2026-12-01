"""Paper forward-test sleeves: every SPY timing strategy variant, on the paper ledger.

Operator, 2026-11-22: "we should be using the paper trading as way to test all
our strategies." Phase 1 covers the SPY timing strategies of
``scripts/refresh_validations.py::STRATEGY_REGISTRY`` (see
:data:`FORWARD_TEST_STRATEGIES`). Every variant each adapter backtests becomes
its own sleeve in the main FMP paper account, ``strategy_id`` =
``"<pilot>/<variant>"`` (``execution/forward_test_ids.py``).

One code path with the backtest
    The target exposure is the adapter's own position series
    (``_build_*_adapter(spy_close, return_positions=True)``), the exact series
    the backtest multiplies, ``.shift(1)``-ed, by the next day's return. Its
    value at the last COMPLETED daily bar is traded during the next session.
    Today's partial bar is dropped, so nothing after that close is read
    (lookahead-free). Disclosed: the backtest earns close-to-close; the sleeve
    fills at the FMP quote whenever the cycle runs.

Sizing
    sleeve equity = ``FORWARD_TEST_SLEEVE_CASH`` + the sleeve's realized P&L
    (net of costs) + unrealized P&L. Target qty = exposure x sleeve equity /
    last completed close (6 dp), a negative exposure = a short (cash
    collateralised, ``OrderIntent.allow_short``). A sleeve trades only when
    the change is worth more than ``FORWARD_TEST_REBALANCE_BAND`` of its
    equity; going flat or flipping side always trades. New exposure is capped
    so all sleeves together stay within ``FORWARD_TEST_MAX_ACCOUNT_FRACTION``
    of account equity. A sleeve trades at most once per session, except one
    left flat while its target is not (a flip whose open was rejected),
    which retries.

Gates
    The same as main_pipeline's paper orders (``main_orchestrator.
    _execute_broker_orders``): ``FORWARD_TEST_ENABLED``, ``ADVISORY_ONLY``
    off, ``resolve_broker_backend()`` (None when going live: nothing is
    placed), regular US hours, then OrderManager + kill switch +
    PreTradeRiskGate per order, minus the regime vetoes (``hmm_regime``,
    ``macro_kill_switch``) while ``FORWARD_TEST_SKIP_REGIME_GATES`` is on:
    no sleeve's backtest has one (operator, 2026-11-23). The global kill
    switch, daily-loss limit, market hours and order rate still apply.
    The sleeves skip the macro *regime veto* only
    (``sleeve_risk_skip_keeping_missing_macro``): missing macro *data*
    (``MacroEconomicDTO.data_unavailable``) keeps ``macro_kill_switch`` on and
    refuses BUYs, a fail-closed case (CONSTRAINT #6) like every other paper
    family. The pipeline step checks the synthetic /
    abandoned-cycle gate. NaN exposure (too little history, no position on the
    last bar) means no trade, never a guess (CONSTRAINT #4). One failing sleeve
    never stops the others (CONSTRAINT #6).

Isolation from main_pipeline
    Sleeve trades never count toward the feature freeze (only
    ``main_pipeline``), are never bridged into ``transactions_store``
    (``PaperAccountStore._bridge_exclusion_reason``: production Kelly and the
    scoring Edge Ratio stay main_pipeline's), and never enter main_pipeline's
    risk context. They share the account's cash and the account-level
    daily-loss check.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import math
import os
import tempfile
import threading
import time as _time
from dataclasses import asdict, dataclass, field
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import pandas as pd

from execution.forward_test_ids import FORWARD_TEST_LABELS, FORWARD_TEST_VARIANTS, sleeve_id
from settings import settings

logger = logging.getLogger("StrategyForwardTest")

SLEEVE_SYMBOL = "SPY"


def _monotonic() -> float:
    """Monotonic seconds (tests patch this to advance a run past a session end)."""
    return _time.monotonic()

#: Bars needed for every phase-1 adapter to measure its last bar (Sortino's
#: 504-day window plus SMA-200 warm-up). Fewer cycle bars -> one top-up fetch.
MIN_HISTORY_BARS = 760
#: Calendar days fetched for the top-up (~830 sessions).
TOPUP_LOOKBACK_DAYS = 1200

TARGETS_FILENAME = "forward_test_targets.json"  # also pilots/forward_tests.py

#: Risk-gate checks the sleeves skip while ``FORWARD_TEST_SKIP_REGIME_GATES``
#: is on: the regime vetoes. No sleeve's backtest has one, so with them the
#: paper record would measure the veto, not the strategy. Everything else
#: (global kill switch, daily loss, market hours, order rate) still runs.
SLEEVE_SKIPPED_RISK_CHECKS = frozenset({"hmm_regime", "macro_kill_switch"})


def sleeve_risk_skip() -> frozenset:
    """The risk checks sleeve orders skip under the current settings."""
    if bool(getattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", True)):
        return SLEEVE_SKIPPED_RISK_CHECKS
    return frozenset()


def sleeve_risk_skip_keeping_missing_macro(macro_dto: Any) -> frozenset:
    """:func:`sleeve_risk_skip`, except that ``macro_kill_switch`` stays ON
    when the cycle's macro data is unavailable
    (``MacroEconomicDTO.data_unavailable``): that block is a missing-data
    fail-closed, not a regime veto (CONSTRAINT #6), the same carve-out
    main_pipeline (``main_orchestrator._paper_regime_skip``) and the rule-arm
    sleeves (``rule_arm_sleeves.regime_risk_skip``) already make. Used by the
    forward-test, module and lab sleeves (sw111): they may skip the macro
    regime veto, but missing macro data is a fail-closed case. An unreadable DTO
    counts as unavailable; no DTO at all does not (the risk gate's own
    macro check already passes on ``macro=None``)."""
    skip = sleeve_risk_skip()
    if "macro_kill_switch" not in skip:
        return skip
    try:
        unavailable = getattr(macro_dto, "data_unavailable", False) is True
    except Exception:  # noqa: BLE001 -- unreadable: treat as unavailable (fail closed)
        unavailable = True
    if unavailable:
        return frozenset(skip - {"macro_kill_switch"})
    return skip

#: Cash kept back per $1 of a sleeve short's market value, on top of the $1
#: that buys it back: room for the cover's commission and for SPY moving
#: against the short before the next cycle covers it. Neither main_pipeline's
#: BUYs nor a sleeve's new long may spend it (the cover would then fail
#: "Insufficient funds to close short").
SHORT_COLLATERAL_CUSHION = 0.05

#: Order statuses that mean a closing order did not (and will not) fill.
_DEAD_STATUSES = frozenset({"rejected", "canceled", "error"})


def sleeve_short_reserve(positions: Any) -> Tuple[bool, float]:
    """``(any_short, cash to keep back)`` for the forward-test sleeves' short
    positions in ``positions``: ``|market value| x (1 + cushion)`` summed.
    An unreadable, non-finite or cost-marked (``mark_is_estimated``) sleeve
    short, or a non-finite qty, makes the reserve ``inf``
    (nothing may be spent), never a guess (CONSTRAINT #4/#6)."""
    from execution.forward_test_ids import is_forward_test_strategy

    any_short, reserve = False, 0.0
    for p in positions or []:
        try:
            if not is_forward_test_strategy(p.strategy_id):
                continue
            q = float(p.qty)
            if math.isfinite(q) and q >= 0:
                continue
            any_short = True  # a short, or a qty that can't be read as long/flat
            mv = abs(float(p.market_value)) if math.isfinite(q) else float("nan")
            if bool(getattr(p, "mark_is_estimated", False)):
                mv = float("nan")  # valued at cost: the buy-back cost is unknown
        except Exception:  # noqa: BLE001 -- unreadable sleeve row
            any_short, mv = True, float("nan")
        if not math.isfinite(mv):
            return True, float("inf")
        reserve += mv * (1.0 + SHORT_COLLATERAL_CUSHION)
    return any_short, reserve


@dataclass(frozen=True)
class ForwardTestStrategy:
    """One STRATEGY_REGISTRY entry paper-traded variant by variant."""

    key: str                      # STRATEGY_REGISTRY name
    adapter: str                  # scripts.refresh_validations function name

    @property
    def label(self) -> str:
        return FORWARD_TEST_LABELS[self.key]

    @property
    def variants(self) -> Tuple[str, ...]:
        return FORWARD_TEST_VARIANTS[self.key]

    def sleeve_ids(self) -> Tuple[str, ...]:
        return tuple(sleeve_id(self.label, v) for v in self.variants)


FORWARD_TEST_STRATEGIES: Tuple[ForwardTestStrategy, ...] = (
    ForwardTestStrategy("rsi2_mean_reversion", "_build_rsi2_adapter"),
    ForwardTestStrategy("timeseries_momentum", "_build_tsmom_adapter"),
    ForwardTestStrategy("macd_trend", "_build_macd_adapter"),
    ForwardTestStrategy("coppock_momentum", "_build_coppock_adapter"),
    ForwardTestStrategy("garch_vol_target", "_build_garch_voltarget_adapter"),
    ForwardTestStrategy("rsi14_extremes", "_build_rsi14_extremes_adapter"),
    ForwardTestStrategy("sortino_drawdown", "_build_sortino_drawdown_adapter"),
    ForwardTestStrategy("aroon_trend", "_build_aroon_trend_adapter"),
)


def all_sleeve_ids() -> List[str]:
    return [sid for s in FORWARD_TEST_STRATEGIES for sid in s.sleeve_ids()]


# ---------------------------------------------------------------------------
# Targets (pure)
# ---------------------------------------------------------------------------

@dataclass
class SleeveTarget:
    strategy_id: str
    strategy: str
    variant: str
    exposure: float               # NaN = not measured
    as_of: Optional[str]          # last completed bar used (YYYY-MM-DD)
    reason: Optional[str] = None  # why exposure is NaN


def completed_closes(bars: Optional[pd.DataFrame], session_date) -> pd.Series:
    """Daily ``Close`` strictly before ``session_date`` (today's partial bar,
    if any, is dropped), sorted, non-finite values removed. Empty when
    unavailable. Never raises."""
    try:
        if bars is None or bars.empty or "Close" not in bars.columns:
            return pd.Series(dtype=float)
        close = pd.to_numeric(bars["Close"], errors="coerce")
        idx = pd.to_datetime(close.index)
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_convert("America/New_York").tz_localize(None)
        close.index = idx.normalize()
        close = close[~close.index.duplicated(keep="last")].sort_index()
        close = close[close.index < pd.Timestamp(session_date)]
        close = close[close.map(lambda v: math.isfinite(v) and v > 0)]
        close.name = "Close"
        return close.astype(float)
    except Exception as exc:  # noqa: BLE001
        logger.debug("forward test: bad SPY bars (%s)", exc)
        return pd.Series(dtype=float)


def _adapters() -> Any:
    import scripts.refresh_validations as rv  # lazy: ~1s import, no ML libraries

    return rv


def target_exposures(closes: pd.Series, *, adapters: Any = None) -> List[SleeveTarget]:
    """One :class:`SleeveTarget` per sleeve from the adapters' own position
    series at the last bar of ``closes``. A variant whose position series does
    not reach that bar (warm-up, too little history) or is non-finite is NaN
    with a reason. Never raises."""
    out: List[SleeveTarget] = []
    as_of = closes.index[-1].date().isoformat() if len(closes) else None
    try:
        rv = adapters if adapters is not None else _adapters()
    except Exception as exc:  # noqa: BLE001
        rv = None
        import_error = f"strategy adapters unavailable: {exc}"
    for strat in FORWARD_TEST_STRATEGIES:
        positions: Dict[str, pd.Series] = {}
        reason: Optional[str] = None
        if not len(closes):
            reason = "no completed SPY bars"
        elif rv is None:
            reason = import_error
        else:
            try:
                res = getattr(rv, strat.adapter)(closes.copy(), return_positions=True)
                positions = res if isinstance(res, dict) else {}
                if not positions:
                    reason = "too little SPY history for this strategy"
            except Exception as exc:  # noqa: BLE001 - one strategy never stops the rest
                reason = f"position computation failed: {type(exc).__name__}"
                logger.warning("forward test %s: %s", strat.key, exc)
        for variant in strat.variants:
            sid = sleeve_id(strat.label, variant)
            exposure, why = float("nan"), reason
            pos = positions.get(variant)
            if why is None:
                if pos is None or not len(pos):
                    why = "variant missing from the adapter's positions"
                elif pd.Timestamp(pos.index[-1]).normalize() != closes.index[-1]:
                    why = "no position on the last completed bar (warm-up)"
                else:
                    val = float(pos.iloc[-1])
                    if math.isfinite(val):
                        exposure = val
                    else:
                        why = "position is not finite on the last completed bar"
            out.append(SleeveTarget(sid, strat.key, variant, exposure, as_of, why))
    return out


# ---------------------------------------------------------------------------
# Order planning (pure)
# ---------------------------------------------------------------------------

@dataclass
class SleeveState:
    held_qty: float = 0.0
    avg_entry_price: float = float("nan")
    market_value: float = 0.0
    unrealized_pl: float = 0.0
    realized_pnl: float = 0.0
    #: Paper dividend income (corporate actions) booked for this sleeve:
    #: part of its equity, never a trade (kept apart from realized_pnl).
    income_pnl: float = 0.0
    mark_is_estimated: bool = False


@dataclass
class PlannedOrder:
    strategy_id: str
    side: str            # "buy" | "sell"
    qty: float
    allow_short: bool
    closing: bool        # reduces |position| toward 0
    target_qty: float
    #: The instrument; the SPY timing sleeves always trade SPY. The signal-
    #: module sleeves (execution/module_sleeves.py) trade single names.
    symbol: str = SLEEVE_SYMBOL
    #: Planner metadata the runner records with the order (module sleeves:
    #: rank, raw score, close reason). None for the SPY sleeves.
    meta: Optional[Dict[str, Any]] = None


@dataclass
class SleevePlan:
    strategy_id: str
    sleeve_equity: float
    target_qty: float
    orders: List[PlannedOrder] = field(default_factory=list)
    skip: Optional[str] = None


def _qty(x: float) -> float:
    return math.trunc(x * 1e6) / 1e6


def sleeve_income_by_strategy(store: Any, ids: Any) -> Dict[str, float]:
    """``{strategy_id: dividend income}`` from the paper corporate-actions
    ledger (``PaperAccountStore.corporate_action_income_by_strategy``), {} when
    the store has no such read. A failed read logs and returns {}: the sleeve
    then sizes on trades only, as before the ledger existed (never a made-up
    number). Shared by the forward-test, module and rule-arm sleeves."""
    fn = getattr(store, "corporate_action_income_by_strategy", None)
    if not callable(fn):
        return {}
    try:
        return {str(k): float(v) for k, v in (fn(list(ids)) or {}).items()}
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("sleeves: dividend income unreadable (%s); equity uses trades only", exc)
        return {}


def sleeve_equity(sleeve_cash: float, realized_pnl: float, unrealized_pl: float) -> float:
    """A sleeve's equity: its starting notional plus its own realized P&L (net
    of costs; callers add the sleeve's paper dividend income, reported apart
    as ``income_pnl``) and the unrealized P&L of what it holds now. Shared by the SPY
    forward-test sleeves and the signal-module sleeves. NaN in -> NaN out
    (callers skip a sleeve whose equity is not finite and positive)."""
    return float(sleeve_cash) + float(realized_pnl) + float(unrealized_pl)


def plan_sleeve(
    target: SleeveTarget,
    state: SleeveState,
    *,
    price: float,
    sleeve_cash: float,
    band: float,
) -> SleevePlan:
    """What one sleeve should trade to reach its target. Pure."""
    sid = target.strategy_id
    nan = float("nan")
    if not math.isfinite(target.exposure):
        return SleevePlan(sid, nan, nan, skip=target.reason or "exposure not measured")
    if not (math.isfinite(price) and price > 0):
        return SleevePlan(sid, nan, nan, skip="no usable SPY price")
    if state.held_qty and state.mark_is_estimated:
        return SleevePlan(sid, nan, nan, skip="position mark is estimated (no live quote)")
    equity = sleeve_equity(sleeve_cash, state.realized_pnl + state.income_pnl,
                           state.unrealized_pl if state.held_qty else 0.0)
    if not (math.isfinite(equity) and equity > 0):
        return SleevePlan(sid, equity, nan, skip="sleeve equity is not positive")
    target_qty = _qty(target.exposure * equity / price)
    held = state.held_qty
    plan = SleevePlan(sid, equity, target_qty)
    if target_qty == held:
        plan.skip = "at target"
        return plan
    flip = held != 0 and target_qty != 0 and (held > 0) != (target_qty > 0)
    to_flat = target_qty == 0 and held != 0
    if not (flip or to_flat) and abs(target_qty - held) * price <= band * equity:
        plan.skip = "within rebalance band"
        return plan
    if flip or to_flat:
        plan.orders.append(PlannedOrder(sid, "sell" if held > 0 else "buy", abs(held),
                                        False, True, target_qty))
        if to_flat:
            return plan
        held = 0.0
    delta = _qty(target_qty - held)
    if delta == 0:
        return plan
    closing = held != 0 and abs(target_qty) < abs(held)
    side = "buy" if delta > 0 else "sell"
    allow_short = side == "sell" and target_qty < 0 and not closing
    plan.orders.append(PlannedOrder(sid, side, abs(delta), allow_short, closing, target_qty))
    return plan


def apply_gross_cap(
    plans: List[SleevePlan], *, current_gross: float, cap: float,
    price: "float | Callable[[PlannedOrder], float]",
    cap_name: str = "FORWARD_TEST_MAX_ACCOUNT_FRACTION",
    round_robin: bool = False,
) -> None:
    """Drop orders that would push all sleeves' gross above ``cap`` (in place).
    Closing orders always pass and free room first.

    New exposure is admitted plan by plan (default), or with ``round_robin``
    one order per plan at a time (each plan's first new order, then each
    plan's second, ...) so a tight cap trims every plan's tail instead of
    starving the plans listed last (the module sleeves).

    ``price`` is one price for every order (the SPY sleeves) or a function of
    the order (the module sleeves' per-symbol quotes). A non-finite price for
    a new-exposure order drops it (its cost is unknown); for a closing order
    it frees no room (conservative)."""
    price_of = price if callable(price) else (lambda _o, _px=float(price): _px)
    gross = current_gross
    for p in plans:
        for o in p.orders:
            if o.closing:
                freed = o.qty * price_of(o)
                if math.isfinite(freed):
                    gross -= freed
    if round_robin:
        new = [[o for o in p.orders if not o.closing] for p in plans]
        admitted: set = set()
        for i in range(max((len(n) for n in new), default=0)):
            for p, n in zip(plans, new):
                if i >= len(n):
                    continue
                add = n[i].qty * price_of(n[i])
                if not math.isfinite(add) or gross + add > cap + 1e-9:
                    p.skip = f"sleeve gross cap ({cap_name})"
                    continue
                gross += add
                admitted.add(id(n[i]))
        for p in plans:
            p.orders = [o for o in p.orders if o.closing or id(o) in admitted]
        return
    for p in plans:
        kept = []
        for o in p.orders:
            if o.closing:
                kept.append(o)
                continue
            add = o.qty * price_of(o)
            if not math.isfinite(add) or gross + add > cap + 1e-9:
                p.skip = f"sleeve gross cap ({cap_name})"
                continue
            gross += add
            kept.append(o)
        p.orders = kept


# ---------------------------------------------------------------------------
# Running against the paper broker
# ---------------------------------------------------------------------------

@dataclass
class ForwardTestReport:
    ran: bool
    reason: Optional[str]
    generated_at: str
    session_date: Optional[str] = None
    #: SPY price the sleeves were SIZED at: the live quote the broker fills at.
    price: Optional[float] = None
    #: Last COMPLETED SPY close, used only for the strategies' signals.
    signal_close: Optional[float] = None
    #: Risk-gate checks the sleeve orders skipped (sorted names).
    skipped_risk_checks: List[str] = field(default_factory=list)
    sleeves: List[Dict[str, Any]] = field(default_factory=list)
    #: Paper session the orders were for: "regular" / "pre" / "post".
    paper_session: Optional[str] = None
    #: Extended sessions: the quote book's reason when SPY had no usable quote.
    ext_quote_reason: Optional[str] = None


def _session_bounds_utc(session_date) -> Tuple[datetime, datetime]:
    import zoneinfo

    ny = zoneinfo.ZoneInfo("America/New_York")
    start = datetime.combine(session_date, time(0, 0), tzinfo=ny).astimezone(timezone.utc)
    return start.replace(tzinfo=None), (start + timedelta(days=1)).replace(tzinfo=None)


#: SPY top-up per ET session date: the completed closes only change once a
#: day, so the ~1200-day fetch runs once a session, not every cycle. Only a
#: fetch with the full ``MIN_HISTORY_BARS`` that is at least as recent as the
#: cycle's own bars is cached (anything else retries next cycle). Keyed
#: by the fetch callable too, so a test's stub never sees a real fetch's data.
_TOPUP_CACHE: Dict[Tuple[Any, Any], pd.Series] = {}
_TOPUP_LOCK = threading.Lock()


def _spy_closes(bars_by_symbol: Optional[Mapping[str, pd.DataFrame]], session_date,
                fetch: Optional[Callable[[], Optional[pd.DataFrame]]]) -> pd.Series:
    closes = completed_closes((bars_by_symbol or {}).get(SLEEVE_SYMBOL), session_date)
    if len(closes) >= MIN_HISTORY_BARS or fetch is None:
        return closes
    key = (session_date, fetch)
    with _TOPUP_LOCK:
        longer = _TOPUP_CACHE.get(key)
    if longer is not None and len(closes) and (
            not len(longer) or longer.index[-1] < closes.index[-1]):
        longer = None  # the cycle's bars are newer than the cached fetch: refetch
    if longer is None:
        try:
            longer = completed_closes(fetch(), session_date)
        except Exception as exc:  # noqa: BLE001
            logger.warning("forward test: SPY history top-up failed (%s)", exc)
            return closes
        # Cache only a fetch at least as recent as the cycle's own bars (a
        # vendor still missing yesterday's close is retried next cycle).
        if len(longer) >= MIN_HISTORY_BARS and not (
                len(closes) and longer.index[-1] < closes.index[-1]):
            with _TOPUP_LOCK:
                # One session at a time: drop older days' entries.
                for k in [k for k in _TOPUP_CACHE if k[0] != session_date]:
                    _TOPUP_CACHE.pop(k, None)
                _TOPUP_CACHE[key] = longer
    return longer if len(longer) > len(closes) else closes


def off_target_side(target_qty: float, held_qty: float) -> bool:
    """True when a sleeve is flat while its measured target is not: the only
    state a half-failed flip (close filled, open rejected) can leave. Holding
    the opposite side is NOT a retry case -- a target whose sign changed within
    the session would otherwise get a second full flip. Same-side drift keeps
    the once-per-session rule."""
    if not (math.isfinite(target_qty) and math.isfinite(held_qty)):
        return False
    return held_qty == 0 and target_qty != 0


def _default_fetch() -> Optional[pd.DataFrame]:
    """SPY's long daily history for the sleeves' signals.

    FMP PR 4: the FMP bar store first (``data.eod_bar_store.daemon_read``:
    an offline read when the store already holds the window, else one small
    admitted top-up, then the read), so a daemon restart or a new session no
    longer re-downloads ~1,200 bars. The provider fetch runs only when the
    store cannot serve ``MIN_HISTORY_BARS`` (store off, a refusal, an outage);
    :func:`_spy_closes` keeps that once per session."""
    from data import eod_bar_store
    from data.market_data import get_provider

    try:
        end = eod_bar_store._now_et().date()
        start = end - timedelta(days=int(math.ceil(TOPUP_LOOKBACK_DAYS * 1.45)))
        stored = eod_bar_store.daemon_read("forward_test_sleeves", SLEEVE_SYMBOL, start, end)
    except Exception as exc:  # noqa: BLE001 - the provider below
        logger.debug("forward test: bar store read for SPY failed (%s)", exc)
        stored = None
    if stored is not None and int(stored["Close"].notna().sum()) >= MIN_HISTORY_BARS:
        return stored
    return get_provider().get_intraday_bars(SLEEVE_SYMBOL, lookback_days=TOPUP_LOOKBACK_DAYS)


def write_targets_file(report: ForwardTestReport, output_dir: Path) -> None:
    """Atomic write of the latest report (read by ``pilots/forward_tests.py``)."""
    out = Path(output_dir) / "forward_tests"
    out.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out, prefix=".fwd_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(asdict(report), fh, indent=2, default=str, allow_nan=False)
        os.replace(tmp, out / TARGETS_FILENAME)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _json_num(x: Any) -> Optional[float]:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


async def run_forward_tests(
    *,
    bars_by_symbol: Optional[Mapping[str, pd.DataFrame]] = None,
    macro_dto: Any = None,
    now: Optional[datetime] = None,
    dry_run: bool = False,
    broker: Any = None,
    fetch_history: Optional[Callable[[], Optional[pd.DataFrame]]] = _default_fetch,
    market_open: Optional[Callable[[datetime], bool]] = None,
    may_persist: Optional[Callable[[], bool]] = None,
    quote_book: Any = None,
) -> ForwardTestReport:
    """Compute every sleeve's target and place the paper orders. Never raises.

    Sessions: the paper session clock (``shared.market_hours.paper_session``
    with ``market_open(now)`` as the regular reading when given) opens the
    regular session and the pre/post extended sessions. In pre/post the SPY
    price is the shared ``quote_book``'s bid/ask (execution/extended_quotes.py;
    the broker step's book, or one made here): plans are sized off the mid,
    each order is a LIMIT with ``session`` set (BUY at the ask, SELL at the
    bid); no usable quote -> every sleeve skips ("no live SPY quote"). The
    once-per-session rule stays keyed by the ET date, so the day's first
    tradable cycle (often 04:00 ET pre-market) may use a sleeve's one trade.

    ``may_persist`` (the step passes ``should_persist(ctx)``) is re-checked in
    the worker thread right before the start-of-day equity write and before
    every order, so a thread left running after a step timeout never writes or
    trades for an abandoned cycle."""
    now = now or datetime.now(timezone.utc)
    t_start = _monotonic()

    def _wall_now() -> datetime:
        """The time now: the run's ``now`` plus the monotonic time elapsed
        since it began (the real wall clock when ``now`` was not injected)."""
        return now + timedelta(seconds=max(0.0, _monotonic() - t_start))

    report = ForwardTestReport(False, None, now.isoformat())
    try:
        if not getattr(settings, "FORWARD_TEST_ENABLED", True):
            report.reason = "FORWARD_TEST_ENABLED is off"
            return report
        if getattr(settings, "ADVISORY_ONLY", True):
            report.reason = "ADVISORY_ONLY: paper order submission is quarantined"
            return report
        from execution.broker_selection import resolve_broker_backend

        if resolve_broker_backend() is None:
            report.reason = "going live: the automated paper path places no orders"
            return report
        from execution import extended_quotes as eq
        from shared.market_hours import et_session_date

        # paper_session may call FMP market hours: off the event loop. A clock
        # failure falls back to the regular reading (open -> regular, else closed).
        paper_sess = await asyncio.to_thread(
            eq.paper_session_or_regular, now, market_open, label="forward test")
        if paper_sess is None:
            report.reason = "US market closed"
            return report
        ext = paper_sess if eq.is_extended(paper_sess) else None
        report.paper_session = paper_sess
        session = et_session_date(now)
        report.session_date = session.isoformat()

        # Synchronous work (the SPY top-up fetch, the 8 adapters, the store
        # reads below) runs in a worker thread so the step's asyncio.wait_for
        # can bound it; nothing it does places an order.
        closes = await asyncio.to_thread(_spy_closes, bars_by_symbol, session, fetch_history)
        targets = await asyncio.to_thread(target_exposures, closes)
        # The completed closes feed the strategies' signals only. Sizing, the
        # rebalance band and the gross cap use the live quote the broker fills at.
        signal_close = float(closes.iloc[-1]) if len(closes) else float("nan")
        report.signal_close = _json_num(signal_close)

        from execution.broker_base import OrderIntent, OrderPriority, OrderSide, OrderType
        from execution.kill_switch import KillSwitchActiveError
        from execution.order_manager import OrderManager
        from execution.risk_gate import PreTradeRiskGate, RiskContext
        from execution import start_of_day_equity as sod

        if ext is not None and quote_book is None:
            quote_book = eq.ExtendedQuoteBook()
        if broker is None:
            from execution.fmp_paper_broker import FMPPaperBroker

            broker = FMPPaperBroker(quote_book=quote_book)
        price = float("nan")
        buy_px = sell_px = float("nan")
        if ext is not None:
            # Extended session: the shared book's bid/ask, never /quote.
            try:
                got = await asyncio.to_thread(
                    eq.prefetch_then_peek, quote_book, [SLEEVE_SYMBOL],
                    not_before=eq.session_not_before(now, ext), may_continue=may_persist)
                q, why = got[SLEEVE_SYMBOL]
            except Exception as exc:  # noqa: BLE001 - no quote -> skip
                q, why = None, eq.EXT_FETCH_FAILED
                logger.warning("forward test: extended SPY quote failed (%s)", exc)
            if q is not None:
                price, buy_px, sell_px = q.mid, q.ask, q.bid
            else:
                report.ext_quote_reason = why
                logger.info("forward test: no usable %s-market SPY quote (%s)", ext, why)
        else:
            quote_fn = getattr(broker, "get_live_quote_price", None)
            if quote_fn is not None:
                try:
                    price = float(await quote_fn(SLEEVE_SYMBOL))
                except Exception as exc:  # noqa: BLE001 - no quote -> skip, never the stale close
                    logger.warning("forward test: live SPY quote failed (%s)", exc)
        if not (math.isfinite(price) and price > 0):
            price = float("nan")
        if ext is None:
            buy_px = sell_px = price
        report.price = _json_num(price)
        ids = all_sleeve_ids()
        open_pos = await broker.get_open_positions()
        sleeve_pos = [p for p in open_pos if p.strategy_id in set(ids)]
        account = await broker.get_account()
        store = broker.store
        stats = await asyncio.to_thread(store.closed_trade_stats_by_strategy, ids)
        start, end = _session_bounds_utc(session)
        traded_today = await asyncio.to_thread(
            store.strategies_with_orders_between, ids, start, end)
        # Sleeves with an order the paper participation cap cut short this
        # session (status partially_filled): they may finish it this session.
        try:
            capped_today = await asyncio.to_thread(
                store.strategies_with_partial_orders_between, ids, start, end)
        except Exception as exc:  # noqa: BLE001 - unknown: keep once-per-session
            logger.warning("forward-test sleeves: partial-order lookup failed: %s", exc)
            capped_today = set()

        states: Dict[str, SleeveState] = {}
        for p in sleeve_pos:
            if p.symbol.upper() != SLEEVE_SYMBOL:
                continue
            states[p.strategy_id] = SleeveState(
                held_qty=float(p.qty), avg_entry_price=float(p.avg_entry_price),
                market_value=float(p.market_value), unrealized_pl=float(p.unrealized_pl),
                mark_is_estimated=bool(getattr(p, "mark_is_estimated", False)),
            )
        for sid, st in stats.items():
            states.setdefault(sid, SleeveState()).realized_pnl = float(st["realized_pnl"])
        income = await asyncio.to_thread(sleeve_income_by_strategy, store, ids)
        for sid, amt in income.items():
            states.setdefault(sid, SleeveState()).income_pnl = amt

        sleeve_cash = float(settings.FORWARD_TEST_SLEEVE_CASH)
        band = float(settings.FORWARD_TEST_REBALANCE_BAND)
        plans: List[SleevePlan] = []
        for t in targets:
            st = states.get(t.strategy_id, SleeveState())
            if not math.isfinite(price):
                plan = SleevePlan(t.strategy_id, float("nan"), float("nan"),
                                  skip="no live SPY quote")
            else:
                plan = plan_sleeve(t, st, price=price, sleeve_cash=sleeve_cash, band=band)
                if t.strategy_id in traded_today:
                    # Once per session, except a sleeve left on the wrong side of
                    # its target (a flip whose close filled and whose open was
                    # rejected): it may retry this session.
                    if plan.orders and off_target_side(plan.target_qty, st.held_qty):
                        plan.skip = "retry: off target after an earlier order this session"
                    elif plan.orders and t.strategy_id in capped_today:
                        # The remainder of a capped (partially filled) order:
                        # planned from the CURRENT position, so it re-sends only
                        # what is still missing. The broker's per-day cap bounds
                        # how much more can fill today.
                        plan.skip = "retry: remainder of a capped order this session"
                    else:
                        plan = SleevePlan(t.strategy_id, float("nan"), float("nan"),
                                          skip="already traded this session")
            plans.append(plan)

        equity = float(getattr(account, "equity", float("nan")))
        current_gross = sum(abs(float(p.market_value)) for p in sleeve_pos)
        if not math.isfinite(price):
            pass  # every plan is already skipped: "no live SPY quote"
        elif math.isfinite(equity) and equity > 0:
            apply_gross_cap(plans, current_gross=current_gross, price=price,
                            cap=float(settings.FORWARD_TEST_MAX_ACCOUNT_FRACTION) * equity)
        else:
            for p in plans:
                if any(not o.closing for o in p.orders):
                    p.orders = [o for o in p.orders if o.closing]
                    p.skip = "account equity unknown: no new sleeve exposure"

        # Same start-of-day rule as main_pipeline (usually already recorded
        # by its order step earlier in this cycle; execution/unpriced_marks.py
        # for a book with cost-basis marks).
        def _record_sod():
            return sod.for_risk_gate(account, open_pos, now,
                                     record=may_persist is None or bool(may_persist()))

        start_of_day_equity = await asyncio.to_thread(_record_sod)
        # The sleeves' own risk context: only sleeve positions (the gate's
        # 10-orders-a-minute limit is per gate, so a busy day's last few
        # rebalances wait for the next cycle).
        risk_ctx = RiskContext(
            macro=macro_dto,
            open_positions=sleeve_pos,
            account=account,
            current_prices={SLEEVE_SYMBOL: price} if math.isfinite(price) else {},
            start_of_day_equity=start_of_day_equity,
            timestamp=now,
            is_premium_sell_strategy=False,
            paper_session=ext,
        )
        risk_skip = sleeve_risk_skip_keeping_missing_macro(macro_dto)
        report.skipped_risk_checks = sorted(risk_skip)
        if risk_skip:
            logger.info("forward test: sleeve orders skip the risk checks %s "
                        "(FORWARD_TEST_SKIP_REGIME_GATES)", ", ".join(sorted(risk_skip)))
        om = OrderManager(broker, dry_run=dry_run, risk_gate=PreTradeRiskGate(),
                          risk_skip=risk_skip)
        results: Dict[str, List[Dict[str, Any]]] = {}
        # Short collateral: a new long BUY may spend only the cash beyond
        # every sleeve short's buy-back reserve, tracked through this run's
        # fills (a filled cover releases its reserve, a filled short adds one).
        try:
            cash_now = float(getattr(account, "cash", float("nan")))
        except (TypeError, ValueError):
            cash_now = float("nan")
        reserves: Dict[str, float] = {}
        held_short: Dict[str, float] = {}
        for p in sleeve_pos:
            if p.symbol.upper() == SLEEVE_SYMBOL:
                _any, r = sleeve_short_reserve([p])
                if _any:
                    reserves[p.strategy_id] = reserves.get(p.strategy_id, 0.0) + r
                    try:
                        held_short[p.strategy_id] = held_short.get(p.strategy_id, 0.0) + abs(float(p.qty))
                    except (TypeError, ValueError):
                        pass
        for plan in plans:
            flipped = False
            for o in plan.orders:
                if may_persist is not None and not may_persist():
                    # An abandoned cycle (step timeout, cycle ended) places
                    # nothing more: a paper order is a durable write too.
                    results.setdefault(o.strategy_id, []).append(
                        {"side": o.side, "qty": o.qty, "status": "skipped",
                         "error": "cycle abandoned"})
                    continue
                try:
                    # The cycle's session was read at the start; a long run can
                    # outlast it (15:59:58 -> 16:00). Re-read the clock right
                    # before each order: a changed session skips the order
                    # (never a regular MARKET after the close).
                    wall = _wall_now()
                    cur_sess = await asyncio.to_thread(
                        eq.paper_session_or_regular, wall, market_open, label="forward test")
                    if cur_sess != paper_sess:
                        results.setdefault(o.strategy_id, []).append(
                            {"side": o.side, "qty": o.qty, "status": "skipped",
                             "error": eq.EXT_SESSION_ENDED})
                        break
                    intent = OrderIntent(
                        strategy_id=o.strategy_id,
                        symbol=SLEEVE_SYMBOL,
                        side=OrderSide.BUY if o.side == "buy" else OrderSide.SELL,
                        qty=o.qty,
                        order_type=OrderType.MARKET,
                        priority=OrderPriority.NORMAL,
                        target_qty=abs(o.target_qty),
                        allow_short=o.allow_short,
                    )
                    if ext is not None:
                        # LIMIT a buffer through the touch; filled at the ask
                        # (BUY) / bid (SELL) while marketable. A closing
                        # order re-reads the quote right before submission
                        # and uses the wider exit buffer.
                        intent.order_type = OrderType.LIMIT
                        if o.closing:
                            lim, _touch, why = await asyncio.to_thread(
                                eq.fresh_exit_limit, quote_book, SLEEVE_SYMBOL,
                                not_before=eq.session_not_before(now, ext), side=o.side.upper())
                            if lim is None:
                                results.setdefault(o.strategy_id, []).append(
                                    {"side": o.side, "qty": o.qty, "status": "skipped",
                                     "error": why})
                                break
                            intent.limit_price = lim
                        else:
                            intent.limit_price = eq.ext_limit_price(
                                o.side.upper(), buy_px if o.side == "buy" else sell_px)
                    # The known session (the fill is tagged with it).
                    intent.session = ext or "regular"
                    intent.decision_context = (
                        {"kind": "exit", "close_reason": "rebalance"} if o.closing else
                        {"kind": "entry", "provenance": "signal_driven",
                         "provenance_tag": f"forward_test:{o.strategy_id}"[:100],
                         "decision_rationale": (
                             f"forward test {o.strategy_id}: target exposure "
                             f"{plan.target_qty * price / plan.sleeve_equity:+.3f} of sleeve equity"
                         )[:500]}
                    )
                    ctx = dataclasses.replace(risk_ctx, timestamp=wall)
                    if not o.closing and flipped:
                        # The flip's close filled: judge the open against the
                        # book without that position. With the stale snapshot
                        # a short->long open would look like a buy-to-cover
                        # and skip every risk-increasing check.
                        ctx = dataclasses.replace(ctx, open_positions=[
                            p for p in risk_ctx.open_positions
                            if not (p.strategy_id == o.strategy_id
                                    and p.symbol.upper() == SLEEVE_SYMBOL)])
                    if o.side == "buy" and not o.closing:
                        need = o.qty * buy_px * (1.0 + SHORT_COLLATERAL_CUSHION)
                        free = cash_now - sum(reserves.values())
                        if not (math.isfinite(need) and math.isfinite(free) and need <= free):
                            results.setdefault(o.strategy_id, []).append(
                                {"side": o.side, "qty": o.qty, "status": "skipped",
                                 "error": "cash beyond the sleeves' short collateral "
                                          "is too small (or unknown)"})
                            break
                    # The flip's open gets its own client_order_id bucket: with
                    # |held| == target its (strategy, symbol, side, qty) equal
                    # the close's, and the shared id would dedup it away.
                    coid_ts = now + timedelta(seconds=60) if (not o.closing and flipped) else now
                    # Re-checked after the awaited session / exit-bid reads,
                    # right before submission: a cycle abandoned during them
                    # places nothing more.
                    if may_persist is not None and not may_persist():
                        results.setdefault(o.strategy_id, []).append(
                            {"side": o.side, "qty": o.qty, "status": "skipped",
                             "error": "cycle abandoned"})
                        continue
                    res = await om.submit_order_with_idempotency(
                        intent, timestamp=coid_ts, risk_context=ctx)
                    results.setdefault(o.strategy_id, []).append(
                        {"side": o.side, "qty": o.qty, "status": res.status.value,
                         "error": res.error_message})
                    status = str(res.status.value).lower()
                    try:
                        filled = float(res.filled_qty or 0.0)
                    except (TypeError, ValueError):
                        filled = float("nan")
                    try:
                        fpx = float(res.filled_avg_price) if res.filled_avg_price else price
                    except (TypeError, ValueError):
                        fpx = price
                    ok = status in ("accepted", "filled", "partially_filled", "pending")
                    has_fill = math.isfinite(filled) and filled > 0
                    if o.side == "buy" and (ok or has_fill):
                        # An accepted/pending BUY can still fill: charge the
                        # larger of its filled value and its intended cost.
                        spent = max(o.qty * buy_px, (filled if has_fill else 0.0) * fpx)
                        cash_now -= spent if math.isfinite(spent) else float("inf")
                    elif o.side == "sell" and has_fill:
                        cash_now += filled * fpx
                    if has_fill and o.side == "buy" and o.closing and o.strategy_id in reserves:
                        # A cover releases its share of the reserve it set
                        # (by quantity, not by the fill's value).
                        held = held_short.get(o.strategy_id, 0.0)
                        frac = min(1.0, filled / held) if held > 0 else 1.0
                        left = reserves[o.strategy_id] * (1.0 - frac)
                        reserves[o.strategy_id] = 0.0 if frac >= 1.0 else left
                        held_short[o.strategy_id] = max(0.0, held - filled)
                    elif has_fill and o.allow_short:
                        reserves[o.strategy_id] = reserves.get(o.strategy_id, 0.0) + (
                            filled * fpx * (1.0 + SHORT_COLLATERAL_CUSHION))
                        held_short[o.strategy_id] = held_short.get(o.strategy_id, 0.0) + filled
                    if o.closing:
                        if status in _DEAD_STATUSES:
                            # Never open the new side over a position the
                            # close failed to remove.
                            break
                        flipped = True
                except KillSwitchActiveError as exc:
                    logger.critical("forward test %s: kill switch active (%s)", o.strategy_id, exc)
                    results.setdefault(o.strategy_id, []).append(
                        {"side": o.side, "qty": o.qty, "status": "kill_switch", "error": str(exc)})
                    break
                except Exception as exc:  # noqa: BLE001 - one sleeve never stops the rest
                    logger.error("forward test %s: order failed: %s", o.strategy_id, exc)
                    results.setdefault(o.strategy_id, []).append(
                        {"side": o.side, "qty": o.qty, "status": "error", "error": str(exc)})
                    break

        by_id = {p.strategy_id: p for p in plans}
        for t in targets:
            p = by_id[t.strategy_id]
            st = states.get(t.strategy_id, SleeveState())
            report.sleeves.append({
                "strategy_id": t.strategy_id, "strategy": t.strategy, "variant": t.variant,
                "exposure": _json_num(t.exposure), "as_of": t.as_of,
                "target_reason": t.reason, "held_qty": _json_num(st.held_qty),
                "sleeve_equity": _json_num(p.sleeve_equity),
                "income_pnl": _json_num(st.income_pnl),
                "target_qty": _json_num(p.target_qty), "skip": p.skip,
                "orders": results.get(t.strategy_id, []),
            })
        report.ran = True
        n_orders = sum(len(v) for v in results.values())
        logger.info("forward test: %d sleeves, %d orders (session %s, SPY quote %.2f, signal close %.2f)",
                    len(targets), n_orders, session, price, signal_close)
        return report
    except Exception as exc:  # noqa: BLE001 - never crash the cycle
        logger.error("forward test failed: %s", exc)
        report.reason = f"failed: {type(exc).__name__}: {exc}"
        return report
