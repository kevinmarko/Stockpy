"""
InvestYo Quant Platform - Fractional Kelly Sizing
====================================================
Estimates win probability (p) and payoff ratio (b) from realized closed
trades, and computes a fractional-Kelly allocation from them. Replaces the
two divergent score-derived win-probability formulas previously hardcoded
in strategy_engine.py and main_orchestrator.py.

Per-strategy bootstrap path (Stage 1.7)
-----------------------------------------
``kelly_sizing_for_strategy(transactions_store, strategy_id, realized_vol)``
is the high-level entry point for per-strategy, bootstrap-conservative sizing:
  1. Filters closed trades to ``strategy_id`` via
     ``estimate_win_rate_and_payoff_per_strategy()``, keeping only model
     evidence by the aggregate path's rule (``execution/model_trade_policy.py``
     allowlist, no option contracts, no ``EXCLUDED_TRADES``, entered on or
     after ``settings.KELLY_SAMPLE_START_DATE``; since 2026-11-25). A strategy
     id outside ``MODEL_TRADE_STRATEGIES`` therefore always has 0 trades.
  2. If fewer than ``min_trades`` (default 30) exist for that strategy
     (cold start), falls back to ``volatility_target_weight(realized_vol)``
     -- no Kelly multiplier, ramped in and capped at ``KELLY_CAP``
     (``sizing.vol_target.cold_start_vol_target_weight``) -- and returns the string tag
     ``"vol_target_fallback"`` so callers can log clearly.
  3. Otherwise bootstraps (n=1_000 default) the per-strategy return
     distribution, takes the **5th-percentile** Kelly fraction
     (``kelly_low`` from ``bootstrap_kelly_confidence()``) as the actual
     sizing weight -- the "epistemic humility" version that stays
     conservative until the edge estimate is stable.
  4. Returns ``(kelly_weight, sizing_path_tag)`` so StrategyEngine can
     surface the sizing path in its verbose notes.

Aggregate path (production, 2026-11-23)
----------------------------------------
``aggregate_kelly_lower_bound(closed_df, fraction=, cap=)`` is the ONE helper
both production copies call -- ``StrategyEngine._raw_kelly_or_vol_target_sizing``
(paper pipeline) and ``engine/advisory.py::_compute_kelly_sizing_detailed``
(advisory / live Robinhood queue). It samples only model trades
(``execution/model_trade_policy.py``: the ``MODEL_TRADE_STRATEGIES`` allowlist,
no option contracts, no ``EXCLUDED_TRADES``) entered on or after
``settings.KELLY_SAMPLE_START_DATE``, and returns the bootstrap 5th-percentile
Kelly (NaN below 30 sample trades) plus the uncut model-trade count that the
vol-target cold-start scale-in uses. No floor is applied here; the paper-only
probe floor lives in ``main_orchestrator._execute_broker_orders``.

Breakeven convention: a trade whose return is exactly 0 counts in ``n`` (so
``p = wins / n`` treats it as a non-win) but is not a loss sample for ``b``,
which averages strictly negative returns only (here, in the per-strategy
estimate and in every bootstrap resample).

The 5th-percentile convention was chosen over the point estimate because:
  - With 30–100 trades, confidence intervals on p and b are wide.
  - Using the 5th percentile ensures we never over-bet on an edge that may
    be sampling noise; only with >~200 trades does the 5th percentile
    approach the point estimate.
  - The median (50th percentile) is also returned in ``kelly_mean`` from
    ``bootstrap_kelly_confidence()`` in case callers want a richer signal.
"""

import contextlib
import logging
import math
import threading
from typing import Any, Callable, Dict, Iterator, Optional, Tuple, Union

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# A Kelly estimate from fewer than this many trades is statistically
# meaningless -- returned as NaN so callers fall back to volatility-target-only
# sizing rather than sizing off noise.
MIN_TRADES_REQUIRED = 30
# Below this count the estimate is returned but flagged as low-confidence.
MIN_TRADES_FOR_CONFIDENCE = 50


def _clean_trade_returns(df: pd.DataFrame) -> Tuple[pd.DataFrame, pd.Series]:
    """Side-aware per-trade returns, with unusable rows dropped.

    A row whose ``entry_price`` is not a finite number > 0 cannot yield a
    return (a 0.0 entry price divides to +/-inf, and one inf average win
    made ``b`` inf, which ``fractional_kelly`` then turned into the full
    Kelly cap). Such rows are dropped, as is any row whose computed return
    is not finite (e.g. a non-finite exit price). Returns the surviving
    rows and their returns (same index), so callers count ``n`` from the
    CLEAN sample and the MIN_TRADES gate never counts a poisoned row.
    """
    if df is None or df.empty:
        return df, pd.Series(dtype=float)
    entry = pd.to_numeric(df["entry_price"], errors="coerce").astype(float)
    exit_ = pd.to_numeric(df["exit_price"], errors="coerce").astype(float)
    valid_entry = np.isfinite(entry) & (entry > 0)
    is_long = df["side"].astype(str).str.lower() == "long"
    with np.errstate(divide="ignore", invalid="ignore"):
        raw = np.where(is_long, (exit_ - entry) / entry, (entry - exit_) / entry)
    ret = pd.Series(raw, index=df.index, dtype=float)
    keep = valid_entry & np.isfinite(ret)
    n_dropped = int((~keep).sum())
    if n_dropped:
        logger.warning(
            "kelly: dropped %d closed trade(s) with a non-finite/non-positive entry "
            "price or a non-finite return before estimating p and b.", n_dropped,
        )
    return df[keep], ret[keep]


def _finite_or_nan(x: float) -> float:
    """``x`` when finite, else NaN (an inf payoff ratio is undefined, not huge).

    Lenient like ``numeric_utils.safe_float`` (a bool coerces to 1.0/0.0, as
    this copy always did); only the None -> NaN mapping is local."""
    from numeric_utils import safe_float

    f = safe_float(x)
    return float("nan") if f is None else f


def _recent_clean_returns(df: pd.DataFrame, lookback_trades: int) -> pd.Series:
    """Clean side-aware returns of the last ``lookback_trades`` trades by exit time.

    Unusable rows are dropped BEFORE the lookback truncation and the
    MIN_TRADES gate (see ``_clean_trade_returns``), so the count is the clean
    count. Index-aligned with the surviving rows of ``df``.
    """
    clean = df.dropna(subset=["entry_price", "exit_price", "side"]).copy()
    clean, ret = _clean_trade_returns(clean)
    clean = clean.sort_values("exit_ts").tail(lookback_trades)
    return ret.loc[clean.index]


def estimate_win_rate_and_payoff(
    closed_trades_df: pd.DataFrame,
    lookback_trades: int = 100,
) -> Tuple[float, float, int]:
    """Estimates (p, b) from the most recent closed trades.

    Uses at most the last ``lookback_trades`` closed trades (by exit
    timestamp) so the estimate tracks the strategy's current edge rather than
    averaging over its entire history. ``p`` is the empirical win rate;
    ``b`` is the win/loss payoff ratio (mean winning return / mean absolute
    losing return).

    Parameters
    ----------
    closed_trades_df : pd.DataFrame
        Must contain ``entry_price``, ``exit_price``, ``side``, ``exit_ts``
        columns (the schema produced by ``transactions_store.TransactionsStore
        .closed_trades_df()``).
    lookback_trades : int
        Maximum number of most-recent closed trades to use for the estimate.

    Returns
    -------
    tuple[float, float, int]
        ``(p, b, n_trades)``. ``n_trades`` is the number of trades the
        estimate was actually computed from (after lookback truncation).
        Returns ``(NaN, NaN, n_trades)`` if fewer than
        ``MIN_TRADES_REQUIRED`` trades are available (logged as an error),
        or if there are no losing trades in the sample (b is undefined,
        logged as a warning). Logs a warning (but still returns real
        estimates) if ``MIN_TRADES_REQUIRED <= n_trades < MIN_TRADES_FOR_CONFIDENCE``.
    """
    if closed_trades_df is None or closed_trades_df.empty:
        logger.info("estimate_win_rate_and_payoff: no closed trades available (n=0).")
        return float("nan"), float("nan"), 0

    required_cols = {"entry_price", "exit_price", "side", "exit_ts"}
    missing_cols = required_cols - set(closed_trades_df.columns)
    if missing_cols:
        raise ValueError(f"closed_trades_df missing required columns: {sorted(missing_cols)}")

    ret = _recent_clean_returns(closed_trades_df, lookback_trades)
    n_trades = len(ret)

    if n_trades < MIN_TRADES_REQUIRED:
        warn_once_per_cycle(
            logger,
            "estimate_win_rate_and_payoff: only %d closed trades available "
            "(< %d required). Kelly estimate disabled.", n_trades, MIN_TRADES_REQUIRED
        )
        return float("nan"), float("nan"), n_trades

    if n_trades < MIN_TRADES_FOR_CONFIDENCE:
        warn_once_per_cycle(
            logger,
            "estimate_win_rate_and_payoff: only %d closed trades available "
            "(< %d for a stable estimate). Proceeding with caution.",
            n_trades, MIN_TRADES_FOR_CONFIDENCE
        )

    # Breakeven convention (2026-11-23): a trade with return exactly 0 counts
    # in n (so p = wins / n treats it as a non-win) but is NOT a loss sample
    # for b -- averaging zeros into the losses shrank avg_loss and inflated
    # the payoff ratio b.
    wins = ret[ret > 0]
    losses = ret[ret < 0]
    p = float(len(wins)) / n_trades

    if losses.empty:
        logger.warning(
            "estimate_win_rate_and_payoff: no losing trades in sample (n=%d); "
            "payoff ratio b is undefined.", n_trades
        )
        return p, float("nan"), n_trades

    avg_loss = float(abs(losses.mean()))
    if avg_loss < 1e-12:
        logger.warning(
            "estimate_win_rate_and_payoff: average loss is exactly 0; payoff ratio b is undefined."
        )
        return p, float("nan"), n_trades

    avg_win = float(wins.mean()) if not wins.empty else 0.0
    b = _finite_or_nan(avg_win / avg_loss)
    return p, b, n_trades


def fractional_kelly(p: float, b: float, fraction: float = 0.5, cap: float = 0.20) -> float:
    """Fractional-Kelly position size.

    f* = (p*b - (1-p)) / b
    sized = fraction * f*
    return max(0.0, min(cap, sized))

    Parameters
    ----------
    p : float
        Estimated win probability.
    b : float
        Estimated payoff ratio (average win / average loss).
    fraction : float
        Kelly fraction to apply (0.5 = half-Kelly).
    cap : float
        Hard upper bound on the returned allocation.

    Returns
    -------
    float
        NaN if ``p`` or ``b`` is None/NaN/inf (undefined -- e.g. insufficient
        trade history or a poisoned sample), or if the Kelly fraction itself
        comes out non-finite, so callers can detect this and fall back to
        volatility-targeting-only sizing rather than sizing off a
        meaningless estimate. 0.0 if ``b`` is non-positive (a non-positive
        payoff ratio makes full Kelly undefined/negative-definite).
    """
    if p is None or b is None:
        return float("nan")
    try:
        p = float(p)
        b = float(b)
    except (TypeError, ValueError):
        return float("nan")
    # A non-finite p or b (NaN, or an inf payoff ratio from a poisoned
    # sample) is undefined, never a sizing input.
    if not (math.isfinite(p) and math.isfinite(b)):
        return float("nan")

    # Degenerate-divisor guard (matches this codebase's std/drawdown-divisor
    # convention -- see CLAUDE.md's "Degenerate-std guard convention"):
    # b this close to zero is floating-point noise, not a meaningful payoff
    # ratio, and `-1/b`-scale terms in full_kelly below can overflow to +/-inf,
    # which then poisons `fraction * full_kelly` into NaN (0.0 * inf is NaN)
    # for fraction=0.0 -- and NaN silently survives `max(0.0, min(cap, NaN))`
    # as `cap` rather than the correct 0.0, since Python's min/max treat NaN
    # comparisons as always-False. Guarding with < 1e-12 (not just <= 0)
    # prevents ever entering that unstable arithmetic in the first place.
    if b < 1e-12:
        logger.warning("fractional_kelly: non-positive payoff ratio b=%.4f; returning 0.0.", b)
        return 0.0

    full_kelly = (p * b - (1.0 - p)) / b
    sized = fraction * full_kelly
    # NaN would survive max(0.0, min(cap, NaN)) as `cap` (Python's min/max
    # treat every NaN comparison as False) -- an unknown size must never
    # read as the full Kelly cap.
    if not (math.isfinite(full_kelly) and math.isfinite(sized)):
        return float("nan")
    return max(0.0, min(cap, sized))


# ---------------------------------------------------------------------------
# Per-cycle closed-trades cache (codebase review 2026-11-22)
# ---------------------------------------------------------------------------
# Sizing used to read the WHOLE closed-trades table once per symbol (twice on
# the per-strategy path), although the result is the same for every symbol in
# a cycle. Inside ``sizing_cycle_cache()`` the first read per store is kept and
# reused; outside it every call reads the store, exactly as before. The steps
# that score the whole universe (StrategyEvalStep, AdvisoryOverlayStep) open it
# around their per-symbol loops; nothing in those loops writes trades.
_CYCLE_LOCK = threading.Lock()
_CYCLE_DEPTH = 0
_CYCLE_TRADES: Dict[int, Tuple[Any, pd.DataFrame]] = {}
_CYCLE_WARNED: set = set()
# Per-cycle memo of values derived from one store's trades (see
# ``cached_cycle_value``); cleared with the other cycle state.
_CYCLE_MEMO: Dict[Tuple[int, Any], Tuple[Any, Any]] = {}
# Bumped on EVERY scope entry (batch review 22 br003). ``_CYCLE_DEPTH`` is
# process-wide, so a step thread abandoned on a timeout that never leaves its
# scope would otherwise keep the depth above zero forever, and every later
# cycle would reuse its closed-trades frame and Kelly memo (the advisory path
# sizes the real-money queue). Each entry clears the data caches, and a reader
# stores only if the epoch it started under is still current, so a leftover
# thread can neither serve nor plant an old cycle's data. Nested scopes cost at
# most one extra read. The warn-once set is log de-duplication only and
# is reset with them (batch review 23 br002).
_CYCLE_EPOCH = 0
# The scopes still open (batch review 23 br001). The depth counter alone could
# not tell a leftover thread's scope that never closes from a live one, so
# after a cycle ended under a leaked depth its closed-trades frame and Kelly
# memo stayed readable by callers outside any cycle (an MCP
# ``get_recommendation`` sizing from the last cycle's sample). Now the caches
# are cleared whenever the scope they serve closes.
_CYCLE_OPEN: Dict[int, int] = {}   # scope token -> thread ident that opened it
# The open scope whose epoch the caches currently serve (None: no caching).
# When the owning scope closes and other scopes are still open, the MOST
# RECENTLY OPENED of them becomes the owner under a fresh epoch and keeps
# caching (batch review 24 br007). That covers a legitimately nested ``with``
# (review 22) and a leftover thread that entered its scope after the live one
# and closed first, which used to drop ownership to None under the live scope.
# Which open scope is live and which is a leak cannot be told from order or
# thread (an older scope on another thread looks the same either way), so the
# runner says so: ``abandon_open_scopes()`` (called by
# ``pipeline/cycle_abandon.py::mark_cycle_abandoned`` when a step times out, and
# by ``close_cycle`` when a cycle ends any other way, e.g. cancelled: batch review
# 25 br001) drops every scope still open from the cache's books at once. A dropped scope
# can neither own nor inherit, so the abandoned cycle's data is not served after
# it (review 23 br001, batch review 24 br002).
_CYCLE_OWNER: Optional[int] = None
# Single-flight for ``cached_cycle_value`` (br002): one compute per epoch at a
# time, so the advisory thread pool runs the bootstrap (and logs its line)
# once. A new lock per epoch: a leftover thread stuck in an old cycle's compute
# never blocks a new cycle.
_CYCLE_COMPUTE_LOCK: threading.RLock = threading.RLock()


def warn_once_per_cycle(log: logging.Logger, msg: str, *args: Any) -> None:
    """``log.warning(msg, *args)``, once per distinct message per sizing cycle.

    Inside ``sizing_cycle_cache()`` a repeat of an already-logged message goes
    to DEBUG (every symbol in the loop would otherwise log the same warning);
    outside the cache every call warns, exactly as before. The seen-set resets
    when a thread opens its outermost scope and when that scope ends.
    """
    try:
        text = msg % args if args else msg
    except Exception:  # noqa: BLE001 - never let logging formatting raise
        text = str(msg)
    with _CYCLE_LOCK:
        repeat = False
        if _cycle_active_locked():
            key = (log.name, text)
            repeat = key in _CYCLE_WARNED
            _CYCLE_WARNED.add(key)
    if repeat:
        log.debug("%s (repeat this cycle)", text)
    else:
        log.warning("%s", text)


@contextlib.contextmanager
def sizing_cycle_cache() -> Iterator[None]:
    """Reuse one closed-trades read per store for the duration of the block.

    Every entry starts a fresh epoch (empty data caches), so data read before
    this block began, including by a thread a timed-out step left running, is
    never reused inside it."""
    global _CYCLE_DEPTH, _CYCLE_EPOCH, _CYCLE_COMPUTE_LOCK, _CYCLE_OWNER
    me = threading.get_ident()
    with _CYCLE_LOCK:
        _CYCLE_DEPTH += 1
        _CYCLE_EPOCH += 1
        token = _CYCLE_EPOCH
        outermost_here = me not in _CYCLE_OPEN.values()
        _CYCLE_OPEN[token] = me
        _CYCLE_OWNER = token
        _CYCLE_TRADES.clear()
        _CYCLE_MEMO.clear()
        if outermost_here:
            # Log de-dup spans this thread's whole (possibly nested) cycle, but
            # never another thread's leaked scope (br002).
            _CYCLE_WARNED.clear()
        _CYCLE_COMPUTE_LOCK = threading.RLock()
    try:
        yield
    finally:
        with _CYCLE_LOCK:
            _CYCLE_DEPTH -= 1
            _CYCLE_OPEN.pop(token, None)
            if _CYCLE_OWNER == token or not _cycle_active_locked():
                _CYCLE_TRADES.clear()
                _CYCLE_MEMO.clear()
                if _CYCLE_OPEN:
                    # Hand over to the most recently opened remaining scope (any
                    # thread), under a fresh epoch: a reader that started under
                    # the closing scope's epoch can no longer plant (br007).
                    _CYCLE_EPOCH += 1
                    _CYCLE_OWNER = max(_CYCLE_OPEN)
                    _CYCLE_COMPUTE_LOCK = threading.RLock()
                else:
                    _CYCLE_OWNER = None
                    _CYCLE_WARNED.clear()


def abandon_open_scopes() -> int:
    """Forget every scope that is open right now; returns how many it dropped.

    Called when the runner abandons a cycle (a step timed out). The step's worker
    thread cannot be stopped, so it stays inside its ``sizing_cycle_cache()`` scope;
    without this the leaked scope stayed the owner and every caller outside a cycle
    (an MCP ``get_recommendation``, any out-of-cycle advisory sizing) was served
    that cycle's closed-trades frame and Kelly memo until some later scope opened
    (batch review 24 br002).

    Everything open at the moment of a timeout is a leftover of the abandoned cycle
    (steps run one at a time and no code outside a cycle opens a scope), so all are
    dropped. A dropped scope is not in ``_CYCLE_OPEN`` any more: it cannot own the
    caches or inherit them from a closing scope, and its own later exit is a no-op
    (``pop(token, None)``). The epoch moves on and the compute lock is replaced, so a
    reader still inside the old epoch cannot plant and a leftover stuck in a compute
    blocks nobody. A scope opened afterwards is a normal new scope.
    """
    global _CYCLE_EPOCH, _CYCLE_COMPUTE_LOCK, _CYCLE_OWNER
    with _CYCLE_LOCK:
        dropped = len(_CYCLE_OPEN)
        _CYCLE_OPEN.clear()
        _CYCLE_OWNER = None
        _CYCLE_TRADES.clear()
        _CYCLE_MEMO.clear()
        _CYCLE_WARNED.clear()
        _CYCLE_EPOCH += 1
        _CYCLE_COMPUTE_LOCK = threading.RLock()
    return dropped


def _cycle_active_locked() -> bool:
    """True while the scope the caches serve is open (see ``_CYCLE_OWNER``).
    Call with ``_CYCLE_LOCK`` held."""
    return _CYCLE_OWNER is not None and _CYCLE_OWNER in _CYCLE_OPEN


def cached_closed_trades(transactions_store) -> pd.DataFrame:
    """``transactions_store.closed_trades_df()``, reused within a sizing cycle.

    Raises whatever the store raises (callers keep their own try/except); a
    failed read is never cached. Returns a copy so a caller cannot mutate the
    shared frame. A read that started before the current scope entry is
    returned to its caller but never cached.
    """
    with _CYCLE_LOCK:
        active = _cycle_active_locked()
        epoch = _CYCLE_EPOCH
        hit = _CYCLE_TRADES.get(id(transactions_store)) if active else None
    if hit is not None and hit[0] is transactions_store:
        return hit[1].copy()
    df = transactions_store.closed_trades_df()
    if active and isinstance(df, pd.DataFrame):
        with _CYCLE_LOCK:
            if _cycle_active_locked() and _CYCLE_EPOCH == epoch:
                _CYCLE_TRADES[id(transactions_store)] = (transactions_store, df)
        return df.copy()
    return df


def cached_cycle_value(transactions_store, key: Any, compute: Callable[[], Any]) -> Any:
    """``compute()``, memoized per ``(store, key)`` within a sizing cycle.

    Outside ``sizing_cycle_cache()`` it just calls ``compute()`` every time.
    A ``compute`` that raises is never cached. The cached value is shared, so
    it must be immutable (tuples of numbers). Inside a cycle concurrent callers
    of the same epoch compute once (the rest wait, then hit); a value computed
    under an epoch that has since ended is returned but never cached.
    """
    with _CYCLE_LOCK:
        active = _cycle_active_locked()
        epoch = _CYCLE_EPOCH
        compute_lock = _CYCLE_COMPUTE_LOCK
        hit = _CYCLE_MEMO.get((id(transactions_store), key)) if active else None
    if hit is not None and hit[0] is transactions_store:
        return hit[1]
    if not active:
        return compute()
    with compute_lock:
        with _CYCLE_LOCK:
            current = _cycle_active_locked() and _CYCLE_EPOCH == epoch
            hit = _CYCLE_MEMO.get((id(transactions_store), key)) if current else None
        if hit is not None and hit[0] is transactions_store:
            return hit[1]
        value = compute()
        with _CYCLE_LOCK:
            if _cycle_active_locked() and _CYCLE_EPOCH == epoch:
                _CYCLE_MEMO[(id(transactions_store), key)] = (transactions_store, value)
    return value


def _kelly_sample_since() -> Optional[str]:
    """``settings.KELLY_SAMPLE_START_DATE`` stripped, or None (empty = no cut,
    or settings unreadable). One reader for the aggregate and per-strategy paths."""
    try:
        from settings import settings as _settings

        return str(getattr(_settings, "KELLY_SAMPLE_START_DATE", "") or "").strip() or None
    except Exception as exc:  # noqa: BLE001 - a settings read never blocks sizing
        logger.debug("Kelly sample start date: settings unavailable (%s)", exc)
        return None


def _per_strategy_model_sample(closed_trades_df: pd.DataFrame, strategy_id: str) -> pd.DataFrame:
    """The rows of ``strategy_id`` that are Kelly evidence.

    The same rule as :func:`aggregate_kelly_lower_bound`'s sample
    (``execution.model_trade_policy.filter_model_trades``): the id must be in
    the ``MODEL_TRADE_STRATEGIES`` allowlist, option contracts and
    ``EXCLUDED_TRADES`` never count, and only trades entered on or after
    ``KELLY_SAMPLE_START_DATE`` do. Before 2026-11-25 this path kept every row
    tagged ``strategy_id``
    (docs/known_issues/per_strategy_kelly_sample_bypassed_model_policy_2026_11.md).
    The partial closes of one position are one trade (``group_round_trips_df``).
    Rows missing a price or side are dropped. Never raises: an unusable frame
    is an empty sample (CONSTRAINT #6).
    """
    from execution.model_trade_policy import filter_model_trades, group_round_trips_df

    if closed_trades_df is None or closed_trades_df.empty or "strategy" not in closed_trades_df.columns:
        return pd.DataFrame()
    own = closed_trades_df[closed_trades_df["strategy"] == strategy_id]
    # One position round trip = one sample, as in aggregate_kelly_lower_bound.
    sample = group_round_trips_df(
        filter_model_trades(own, strategy_col="strategy", since=_kelly_sample_since())
    )
    return sample.dropna(subset=["entry_price", "exit_price", "side"]).copy()


def estimate_win_rate_and_payoff_per_strategy(
    transactions_store,
    strategy_id: str,
    min_trades: int = 30,
) -> Tuple[float, float, int]:
    """Estimates (p, b) strictly for a specific strategy_id from transactions history."""
    try:
        closed_trades_df = cached_closed_trades(transactions_store)
    except Exception as e:
        logger.error(f"estimate_win_rate_and_payoff_per_strategy: failed to read transactions store: {e}")
        return float("nan"), float("nan"), 0

    if closed_trades_df is None or closed_trades_df.empty:
        return float("nan"), float("nan"), 0

    if "strategy" not in closed_trades_df.columns:
        logger.warning("estimate_win_rate_and_payoff_per_strategy: 'strategy' column not in trades table.")
        return float("nan"), float("nan"), 0

    # Model evidence only, since the Kelly cut-over (same rule as the aggregate path).
    strategy_trades = _per_strategy_model_sample(closed_trades_df, strategy_id)
    # Clean BEFORE counting: a row with a bad entry price or a non-finite
    # return is not a trade the MIN_TRADES gate may count.
    strategy_trades, ret = _clean_trade_returns(strategy_trades)
    n_trades = len(strategy_trades)

    if n_trades < min_trades:
        warn_once_per_cycle(
            logger,
            "estimate_win_rate_and_payoff_per_strategy: only %d trades for '%s' "
            "(< %d required).", n_trades, strategy_id, min_trades
        )
        return float("nan"), float("nan"), n_trades

    # Breakeven (ret == 0) counts in n but is not a loss sample for b --
    # same convention as estimate_win_rate_and_payoff.
    wins = ret[ret > 0]
    losses = ret[ret < 0]
    p = float(len(wins)) / n_trades

    if losses.empty:
        return p, float("nan"), n_trades

    avg_loss = float(abs(losses.mean()))
    if avg_loss < 1e-12:
        return p, float("nan"), n_trades

    # Losses but no wins: avg_win = 0, so b = 0 and Kelly is 0 -- the
    # aggregate path's convention (sw076, 2026-11). This used to return
    # b = NaN, which kelly_sizing_for_strategy read as "cold start" and
    # answered with a full vol-target weight for a strategy that had lost
    # on every one of its >= min_trades trades.
    avg_win = float(wins.mean()) if not wins.empty else 0.0
    b = _finite_or_nan(avg_win / avg_loss)
    return p, b, n_trades


_BOOTSTRAP_LOCK = threading.Lock()
_BOOTSTRAP_MEMO: Dict[tuple, Tuple[float, float, float]] = {}
_BOOTSTRAP_MEMO_MAX = 64


def _resample_kelly(sample: np.ndarray, fraction: float, cap: float) -> float:
    """Fractional Kelly of one bootstrap resample; always a finite number in [0, cap].

    A resample that drew no loss has no payoff ratio, but Kelly has a limit
    there: ``f* = p - (1 - p) / b`` tends to ``p`` as the average loss tends to
    0. Scoring such a draw 0 instead (as before 2026-12) put the luckiest draws
    at the bottom of the distribution, so a record of 28 wins and 2 losses got a
    5th percentile of 0. See
    docs/known_issues/kelly_lower_bound_rare_losses_2026_12.md.
    """
    wins = sample[sample > 0]
    if len(wins) == 0:
        return 0.0
    # Breakeven (== 0) counts in n, never as a loss sample for b.
    losses = sample[sample < 0]
    p_boot = len(wins) / len(sample)
    avg_loss = abs(float(losses.mean())) if len(losses) else 0.0
    if avg_loss < 1e-12:
        # Finite first: max(0, min(cap, nan)) is cap, not nan.
        limit = fraction * p_boot
        k_val = max(0.0, min(cap, limit)) if math.isfinite(limit) and math.isfinite(cap) else 0.0
    else:
        k_val = fractional_kelly(p_boot, wins.mean() / avg_loss, fraction=fraction, cap=cap)
    return k_val if math.isfinite(k_val) else 0.0


def bootstrap_kelly_confidence(
    closed_trades: Union[pd.DataFrame, pd.Series, np.ndarray],
    n_bootstraps: int = 1000,
    fraction: float = 0.5,
    cap: float = 0.20,
) -> Tuple[float, float, float]:
    """Resample trades with replacement; compute fractional Kelly on each; return 5th/50th/95th percentiles.

    A resample without a loss uses Kelly's no-loss limit (:func:`_resample_kelly`).
    A record that itself holds no loss returns zeros: its payoff ratio is
    undefined, which is not evidence of an edge.
    """
    if isinstance(closed_trades, pd.DataFrame):
        if closed_trades.empty:
            return float("nan"), float("nan"), float("nan")
        # Extract returns (unusable rows dropped -- see _clean_trade_returns)
        _, ret = _clean_trade_returns(closed_trades)
        returns = ret.to_numpy(dtype=float)
    elif isinstance(closed_trades, pd.Series):
        returns = closed_trades.dropna().values
    else:
        returns = np.asarray(closed_trades)
    returns = np.asarray(returns, dtype=float)
    returns = returns[np.isfinite(returns)]

    n = len(returns)
    if n == 0:
        return float("nan"), float("nan"), float("nan")

    # The generator is seeded (42), so the result depends only on these
    # inputs: memoize it instead of re-running 1000 resamples for every
    # symbol of a cycle (codebase review 2026-11-22).
    memo_key = (returns.tobytes(), int(n_bootstraps), float(fraction), float(cap))
    with _BOOTSTRAP_LOCK:
        memo = _BOOTSTRAP_MEMO.get(memo_key)
    if memo is not None:
        return memo

    # Payoff undefined on the WHOLE record (no loss, or only a rounding-size
    # one): no evidence about losses to resample, so no Kelly size.
    record_losses = returns[returns < 0]
    has_payoff = len(record_losses) > 0 and abs(float(record_losses.mean())) >= 1e-12

    kelly_results = []
    # Seed generator for determinism
    rng = np.random.default_rng(42)

    for _ in range(n_bootstraps):
        sample = rng.choice(returns, size=n, replace=True)
        kelly_results.append(_resample_kelly(sample, fraction, cap) if has_payoff else 0.0)

    kelly_results = np.array(kelly_results)
    kelly_low = float(np.percentile(kelly_results, 5))
    kelly_mean = float(np.percentile(kelly_results, 50))
    kelly_high = float(np.percentile(kelly_results, 95))

    result = (kelly_low, kelly_mean, kelly_high)
    with _BOOTSTRAP_LOCK:
        if len(_BOOTSTRAP_MEMO) >= _BOOTSTRAP_MEMO_MAX:
            _BOOTSTRAP_MEMO.clear()
        _BOOTSTRAP_MEMO[memo_key] = result
    return result


# =============================================================================
# AGGREGATE (MODEL-TRADE) PATH: BOOTSTRAP LOWER BOUND
# =============================================================================

def aggregate_kelly_lower_bound(
    closed_df: Optional[pd.DataFrame],
    *,
    fraction: float,
    cap: float,
    n_bootstraps: int = 1000,
    lookback_trades: int = 100,
) -> Tuple[float, int, int, str]:
    """Production aggregate Kelly weight: the bootstrap 5th-percentile Kelly
    over the MODEL trades of the transactions ``trades`` ledger.

    The one helper both production copies call -- the paper pipeline's
    aggregate path (``StrategyEngine._raw_kelly_or_vol_target_sizing``) and
    the advisory / live-queue path (``engine/advisory.py``). Operator
    decision 2026-11-23 (option b): the point estimate on the whole ledger
    let a 23-trade, mostly pre-cutover sample with a negative measured edge
    zero every BUY for good.

    * **Sample.** ``execution.model_trade_policy.filter_model_trades`` with
      ``since=settings.KELLY_SAMPLE_START_DATE`` (empty = no cut): allowlisted
      model strategies only (``MODEL_TRADE_STRATEGIES``), no option
      contracts, no ``EXCLUDED_TRADES``, entered on or after the cut-over.
      Then the usual ``_clean_trade_returns`` cleaning and the last
      ``lookback_trades`` trades by exit time.
    * **Estimate.** Fewer than ``MIN_TRADES_REQUIRED`` sample trades -> NaN.
      An undefined payoff ratio on the sample (no strictly losing trade, or
      a zero average loss) -> NaN, as the point-estimate path always did.
      Otherwise the 5th percentile of ``bootstrap_kelly_confidence`` -- a
      lower confidence bound, not the point estimate (deterministic seed,
      memoized). A measured non-positive edge is 0.0, not NaN.
    * **History depth.** ``n_model_all`` counts every clean model trade with
      NO date cut. Callers use it to tell a true cold start (vol-target
      scale-in ``min(1, n_model_all/30)``) from set-aside history, where
      :func:`post_cutover_scale_in` ramps on the fresh sample instead.

    Returns ``(weight_or_nan, n_sample, n_model_all, tag)``; the tag is
    auditable, e.g. ``aggregate_kelly_5th_pct(n=30,k5=0.0000,k50=0.0123)``.
    Never raises: an unusable frame is "no trades" (CONSTRAINT #6).
    """
    nan = float("nan")
    try:
        from execution.model_trade_policy import filter_model_trades, group_round_trips_df

        since = _kelly_sample_since()

        if closed_df is None or not isinstance(closed_df, pd.DataFrame) or closed_df.empty:
            return nan, 0, 0, "aggregate_kelly_insufficient(n=0,n_all=0)"
        required = {"entry_price", "exit_price", "side", "exit_ts"}
        if required - set(closed_df.columns):
            logger.warning(
                "aggregate_kelly_lower_bound: closed trades missing columns %s; no Kelly estimate.",
                sorted(required - set(closed_df.columns)),
            )
            return nan, 0, 0, "aggregate_kelly_insufficient(n=0,n_all=0)"

        # One position round trip is ONE Kelly sample: the partial closes a
        # participation-capped exit spreads over several cycles (one bridged
        # row each, same entry_ts) are merged, qty-weighted, after the model
        # filter (execution/model_trade_policy.py::group_round_trips_df). A
        # ledger of single-row closes comes back unchanged.
        model_all = group_round_trips_df(filter_model_trades(closed_df, strategy_col="strategy"))
        n_model_all = len(_recent_clean_returns(model_all, len(model_all))) if not model_all.empty else 0
        sample = group_round_trips_df(
            filter_model_trades(closed_df, strategy_col="strategy", since=since)
        )
        returns = (
            _recent_clean_returns(sample, lookback_trades) if not sample.empty
            else pd.Series(dtype=float)
        )
        n_sample = len(returns)

        if n_sample < MIN_TRADES_REQUIRED:
            warn_once_per_cycle(
                logger,
                "aggregate Kelly: only %d model trades entered since %s (< %d required; "
                "%d model trades in all). Kelly estimate disabled.",
                n_sample, since or "the start", MIN_TRADES_REQUIRED, n_model_all,
            )
            return nan, n_sample, n_model_all, (
                f"aggregate_kelly_insufficient(n={n_sample},n_all={n_model_all})"
            )

        losses = returns[returns < 0]  # breakeven is not a loss sample
        if losses.empty or float(abs(losses.mean())) < 1e-12:
            warn_once_per_cycle(
                logger,
                "aggregate Kelly: no losing model trade among the last %d; payoff ratio "
                "undefined, Kelly estimate disabled.", n_sample,
            )
            return nan, n_sample, n_model_all, (
                f"aggregate_kelly_undefined_payoff(n={n_sample},n_all={n_model_all})"
            )
        k5, k50, _k95 = bootstrap_kelly_confidence(
            returns.to_numpy(dtype=float),
            n_bootstraps=n_bootstraps,
            fraction=fraction,
            cap=cap,
        )
        if not math.isfinite(k5):
            return nan, n_sample, n_model_all, (
                f"aggregate_kelly_undefined_payoff(n={n_sample},n_all={n_model_all})"
            )
        tag = f"aggregate_kelly_5th_pct(n={n_sample},k5={k5:.4f},k50={k50:.4f})"
        logger.info(
            "aggregate Kelly: %d model trades since %s -> bootstrap 5th pct %.4f (median %.4f).",
            n_sample, since or "the start", k5, k50,
        )
        return k5, n_sample, n_model_all, tag
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6: degrade to "no estimate"
        logger.warning("aggregate_kelly_lower_bound failed (%s); no Kelly estimate.", exc)
        return nan, 0, 0, "aggregate_kelly_insufficient(n=0,n_all=0)"


def aggregate_kelly_memo_key(
    *, fraction: float, cap: float, n_bootstraps: int = 1000, lookback_trades: int = 100
) -> Tuple[Any, ...]:
    """The ``cached_cycle_value`` key for one ``aggregate_kelly_lower_bound`` call.

    The result is a pure function of the store's closed trades (the store is
    the other half of the memo key), the sample cut-over date read from
    settings, and these arguments, so every one of them is in the key: the
    advisory path (CONFIG fraction/cap) and StrategyEngine (settings) never
    share an entry unless their inputs are equal. Callers wrap the call as
    ``cached_cycle_value(store, aggregate_kelly_memo_key(...), lambda: aggregate_kelly_lower_bound(...))``
    so the 1000-resample bootstrap runs once per cycle, not once per symbol.
    """
    return (
        "aggregate_kelly_lower_bound",
        float(fraction),
        float(cap),
        _kelly_sample_since(),
        int(lookback_trades),
        int(n_bootstraps),
    )


def post_cutover_scale_in(n_sample: int, n_model_all: int) -> Optional[float]:
    """Vol-target ramp when Kelly has no estimate but model history EXISTS.

    ``aggregate_kelly_lower_bound`` returns NaN with fewer than
    ``MIN_TRADES_REQUIRED`` trades in its post-``KELLY_SAMPLE_START_DATE``
    sample. If the ledger already holds ``MIN_TRADES_REQUIRED`` or more model
    trades in all, that NaN is not a cold start: the old evidence was set
    aside, not absent. Falling back to a FULL vol-target weight then would
    size larger than the measured evidence ever allowed (40 losing pre-cut
    trades measured Kelly 0.0; with the cut they must not become full size --
    2026-11-23 review). The ramp is ``n_sample / MIN_TRADES_REQUIRED`` -- fresh
    evidence earns size -- so with no post-cut trade it is 0.0.

    Returns that ramp, or ``None`` -- the caller keeps its own fallback rule --
    while the ledger is still in its true cold start (``n_model_all <
    MIN_TRADES_REQUIRED``) or when the sample itself is full (``n_sample >=
    MIN_TRADES_REQUIRED``: Kelly declined for another reason, e.g. an undefined
    payoff ratio, and the fresh evidence is complete). Pure; never raises.
    """
    try:
        n_s = max(0, int(n_sample))
        n_a = max(0, int(n_model_all))
    except (TypeError, ValueError):
        return 0.0
    if n_a < MIN_TRADES_REQUIRED or n_s >= MIN_TRADES_REQUIRED:
        return None
    return n_s / MIN_TRADES_REQUIRED


# =============================================================================
# PER-STRATEGY HELPER: RAW RETURN EXTRACTION
# =============================================================================

def _get_per_strategy_returns(
    closed_trades_df: pd.DataFrame,
    strategy_id: str,
) -> Optional[np.ndarray]:
    """Extract a numpy array of per-trade returns for a specific strategy_id.

    Side-aware: long trades earn (exit - entry)/entry; short trades earn
    (entry - exit)/entry. Returns None if the DataFrame has no matching rows
    after filtering, or if the ``strategy`` column is absent.

    This is a pure helper reused by both ``kelly_sizing_for_strategy()`` and
    tests so the side-aware return formula lives in exactly one place.

    Parameters
    ----------
    closed_trades_df : pd.DataFrame
        As produced by ``TransactionsStore.closed_trades_df()``. Must contain
        ``entry_price``, ``exit_price``, ``side``, ``strategy`` columns.
    strategy_id : str
        The strategy tag to filter on (matches the ``strategy`` column).

    Returns
    -------
    numpy.ndarray or None
        1-D float array of per-trade returns, or None when no matching rows
        exist. An empty array (0 elements) is also returned as None so callers
        don't need to check both conditions.
    """
    if closed_trades_df is None or closed_trades_df.empty:
        return None
    if "strategy" not in closed_trades_df.columns:
        logger.warning(
            "_get_per_strategy_returns: 'strategy' column absent from trades table; "
            "cannot filter by strategy_id='%s'.", strategy_id
        )
        return None

    # The same model-evidence sample as estimate_win_rate_and_payoff_per_strategy.
    df = _per_strategy_model_sample(closed_trades_df, strategy_id)
    if df.empty:
        return None

    _, ret = _clean_trade_returns(df)
    returns = ret.to_numpy(dtype=float)
    if len(returns) == 0:
        return None
    return returns


# =============================================================================
# STAGE 1.7 ENTRY POINT: PER-STRATEGY BOOTSTRAP-CONSERVATIVE SIZING
# =============================================================================

def kelly_sizing_for_strategy(
    transactions_store,
    strategy_id: str,
    realized_vol: Optional[float],
    min_trades: int = MIN_TRADES_REQUIRED,
    n_bootstraps: int = 1_000,
    fraction: float = 0.5,
    cap: float = 0.20,
    target_vol: float = 0.10,
    max_leverage: float = 2.0,
) -> Tuple[float, str]:
    """Conservative per-strategy Kelly sizing using bootstrap 5th percentile.

    This is the Stage 1.7 high-level entry point that wires together
    ``estimate_win_rate_and_payoff_per_strategy()``,
    ``_get_per_strategy_returns()``, and ``bootstrap_kelly_confidence()``
    into a single call. StrategyEngine calls this when a ``strategy_id``
    is provided, replacing the global-pool aggregate path.

    Epistemic humility convention
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
    We take the **5th-percentile** Kelly fraction from the bootstrap
    distribution rather than the point estimate. With only 30–100 trades
    the sampling uncertainty in (p, b) is large; the 5th percentile
    produces a fraction that, in expectation, under-sizes a real edge
    rather than over-sizing a sampling artefact. The median and 95th
    percentile are returned in the sizing tag for diagnostic logging.

    Cold-start fallback
    ~~~~~~~~~~~~~~~~~~~~
    When fewer than ``min_trades`` closed trades exist for ``strategy_id``,
    or when ``realized_vol`` is unavailable, the function falls back to
    ``volatility_target_weight(realized_vol)`` (no Kelly multiplier), ramped
    in by ``n / min_trades`` and capped at ``cap`` (``KELLY_CAP``), and
    tags the path as ``"vol_target_fallback"``. This matches the behavior
    of ``StrategyEngine._raw_kelly_or_vol_target_sizing()`` for the global
    aggregate case, keeping the fallback logic symmetric.

    Parameters
    ----------
    transactions_store :
        A ``TransactionsStore`` instance (or any object with a
        ``closed_trades_df() -> pd.DataFrame`` method).
    strategy_id : str
        Strategy tag to filter on (matches the ``strategy`` column in the
        trades table). Case-sensitive.
    realized_vol : float or None
        Annualized realized volatility for the instrument, used by the
        vol-target fallback. Pass ``None`` when unavailable; the fallback
        will return ``0.0`` (logged) rather than a meaningless division.
    min_trades : int
        Minimum number of per-strategy closed trades required before the
        Kelly path activates. Default: ``MIN_TRADES_REQUIRED`` (30).
    n_bootstraps : int
        Number of bootstrap resamples. 1_000 is sufficient for a stable
        5th-percentile estimate; increase to 5_000 for publication-quality
        confidence intervals at the cost of ~5x runtime.
    fraction : float
        Kelly fraction applied inside ``fractional_kelly()``.
        Default: 0.5 (half-Kelly).
    cap : float
        Hard ceiling on the fractional Kelly output before the
        MAX_POSITION_WEIGHT clamp in ``StrategyEngine``. Default: 0.20.
    target_vol : float
        Target annualized volatility for the vol-target fallback.
        Default: 0.10.
    max_leverage : float
        Maximum leverage cap for the vol-target fallback. Default: 2.0.

    Returns
    -------
    tuple[float, str]
        ``(weight, path_tag)`` where:
        - ``weight`` is the raw (pre-MAX_POSITION_WEIGHT-clamp) sizing
          weight in ``[0.0, max_leverage]``. NaN if no vol is available
          and no Kelly history exists (safe: StrategyEngine clamps to 0.0).
        - ``path_tag`` is a human-readable string describing the path taken,
          e.g. ``"bootstrap_kelly_5th_pct(n=30,k5=0.08,k50=0.11,k95=0.19)"``,
          ``"vol_target_fallback"``, or ``"cold_start_no_vol"``.
    """
    from sizing.vol_target import cold_start_vol_target_weight  # avoid circular at module level

    def _vol_fallback(reason: str, n_trades_for_scalein: int = 0) -> Tuple[float, str]:
        """Shared vol-target fallback branch.

        Cold-start scale-in (WS3): the vol-target fallback weight is ramped in
        by ``min(1.0, n_trades / MIN_TRADES_REQUIRED)`` so sizing does not jump
        discontinuously from the Kelly-capped path (<= ``KELLY_CAP``) to a full
        vol-target weight (up to ``MAX_POSITION_WEIGHT``) the instant a strategy
        is new or its trade history is wiped. The factor is 1.0 once enough
        trades exist (>= ``MIN_TRADES_REQUIRED``), so warm behaviour is
        unchanged; it only ever REDUCES sizing on cold start (never inflates),
        keeping it honesty-safe. It is reflected in the returned path tag so the
        sizing decision stays auditable. The result is then capped at ``cap``
        (``KELLY_CAP``), like the Kelly path.
        """
        # One implementation shared with StrategyEngine's aggregate fallback
        # (sizing/vol_target.py::cold_start_vol_target_weight): ramp against the
        # caller-supplied `min_trades` (not the module constant), and cap at
        # `cap` -- the same per-asset KELLY_CAP ceiling the Kelly path uses
        # (2026-11-23: the fallback used to be bounded only by max_leverage).
        weight, tag = cold_start_vol_target_weight(
            realized_vol, n_trades_for_scalein,
            min_trades=min_trades, target_vol=target_vol,
            max_leverage=max_leverage, kelly_cap=cap,
        )
        if tag == "cold_start_no_vol":
            logger.warning(
                "kelly_sizing_for_strategy: %s AND realized_vol unavailable/non-positive; "
                "weight = 0.0.", reason
            )
            return weight, tag
        logger.warning(
            "kelly_sizing_for_strategy: %s. Falling back to vol-target weight=%.4f [%s].",
            reason, weight, tag,
        )
        return weight, tag

    # 1. Attempt to read from the transactions store
    try:
        closed_df = cached_closed_trades(transactions_store)
    except Exception as e:
        logger.error(
            "kelly_sizing_for_strategy: failed to read transactions store: %s", e
        )
        return _vol_fallback(f"transactions store read error: {e}", 0)

    # 2. Check per-strategy trade count; gate Kelly on min_trades
    p, b, n_trades = estimate_win_rate_and_payoff_per_strategy(
        transactions_store, strategy_id, min_trades=min_trades
    )
    if math.isnan(p) or math.isnan(b):
        return _vol_fallback(
            f"cold start: only {n_trades} trades for strategy='{strategy_id}' (< {min_trades} required)",
            n_trades,
        )

    # 3. Extract per-strategy returns for the bootstrap
    returns = _get_per_strategy_returns(closed_df, strategy_id)
    if returns is None or len(returns) == 0:
        # Shouldn't happen if estimate_win_rate_and_payoff_per_strategy passed,
        # but guard defensively.
        return _vol_fallback(
            f"no returns extractable for strategy='{strategy_id}' despite n_trades={n_trades}",
            n_trades,
        )

    # 4. Bootstrap the return distribution and take the 5th-percentile Kelly
    # Convert the raw returns numpy array to a Series so bootstrap_kelly_confidence
    # can accept it via the np.ndarray branch.
    kelly_low, kelly_mean, kelly_high = bootstrap_kelly_confidence(
        returns,
        n_bootstraps=n_bootstraps,
        fraction=fraction,
        cap=cap,
    )

    if math.isnan(kelly_low):
        # Edge case: all bootstrap samples produced all-win / all-loss or zero-loss
        # distributions where b is undefined; fall back to vol-target.
        return _vol_fallback(
            f"bootstrap produced NaN kelly_5th for strategy='{strategy_id}' "
            f"(n_trades={n_trades}; likely degenerate sample)",
            n_trades,
        )

    path_tag = (
        f"bootstrap_kelly_5th_pct("
        f"n={n_trades},"
        f"k5={kelly_low:.4f},"
        f"k50={kelly_mean:.4f},"
        f"k95={kelly_high:.4f})"
    )
    logger.info(
        "kelly_sizing_for_strategy: strategy='%s' n_trades=%d "
        "kelly_5th=%.4f kelly_50th=%.4f kelly_95th=%.4f -> using kelly_5th as weight.",
        strategy_id, n_trades, kelly_low, kelly_mean, kelly_high,
    )
    return kelly_low, path_tag
