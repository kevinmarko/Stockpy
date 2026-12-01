"""
InvestYo Quant Platform - Antonacci Dual Momentum Allocator
============================================================
Reference: Gary Antonacci (2012, 2014), "Dual Momentum Investing."
Portfolio: http://www.optimalmomentum.com/

STRATEGY OVERVIEW
-----------------
Dual Momentum uses *two* momentum filters applied sequentially each month:

  1. Absolute (Time-Series) Momentum  –  Is SPY's 12-month total return
     above T-Bill yield?  If not → go defensive (BIL / AGG).

  2. Relative (Cross-Sectional) Momentum – Among risky assets (SPY vs VEU),
     which had the better 12-month return?  Rotate there.

The canonical implementation (Antonacci 2014) uses:
  - SPY  : S&P 500 (US equities)
  - VEU  : Vanguard FTSE All-World ex-US (International equities)
  - BIL  : SPDR Bloomberg 1-3 Month T-Bill (cash proxy)

LOOKAHEAD PREVENTION
--------------------
Every return is calculated using `.shift(lookback)` BEFORE the comparison so
that the *decision* on day T is based on information available through day T-1.
This matches real-world end-of-month rebalancing on the next open.

CONSTRAINTS
-----------
- Prices come from the caller's ``price_data`` (the pipeline passes its own
  bars) or, when none is given, from ``data.market_data.get_provider()``
  (FMP first, yfinance only as that provider's logged fallback).
- No iterrows() or inplace DataFrame mutation over price series.
- Returns NaN, not a fabricated value, when history is insufficient.
- The allocator produces a dict of {ticker: weight} whose weights sum to 1.0,
  or an EMPTY dict when no decision can be made (see "UNAVAILABLE" below).

UNAVAILABLE IS NOT "SAFE ASSET"
-------------------------------
A proxy that ``price_data`` lacks (the pipeline's bars hold the universe plus
SPY only, so VEU and BIL are usually absent) is fetched through
``_provider_daily_bars``. When the 12-month return of the safe asset or of
ANY risky asset still can't be computed, ``decide_detailed()`` returns
``available=False`` with a reason naming the missing tickers and an empty
allocation. Until 2026-11 this case returned ``{BIL: 1.0}``, a fabricated
"go defensive" decision indistinguishable from the real one (and the rule
read a missing T-bill return as 0.0%). The real safe-asset outcome --
absolute momentum <= the safe asset's return -- is unchanged.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple

import pandas as pd

logger = logging.getLogger(__name__)

#: Provider fallback answers, ``(TICKER, start, end, ET date) -> frame``: when
#: the FMP bar store cannot serve a proxy, its provider window is fetched once
#: per ET day, not once per hourly cycle (FMP PR 4). Older days are dropped on
#: write. RESETTABLE in tests/_process_global_caches.py.
_PROVIDER_FALLBACK_CACHE: Dict[Tuple[str, str, str, str], pd.DataFrame] = {}
_PROVIDER_FALLBACK_LOCK = threading.Lock()


def _provider_daily_bars(ticker: str, start: date, end: date) -> pd.DataFrame:
    """Daily OHLCV for ``ticker`` over ``[start, end]`` (inclusive, tz-naive
    index).

    FMP PR 4: the FMP bar store first (``data.eod_bar_store.daemon_read``,
    dividend-adjusted, final bars only: an offline read once the store holds
    the window, else one small admitted top-up), so the pipeline's every-cycle
    call no longer re-downloads ~430 days of VEU/BIL. The decision cuts at
    ``as_of - 1 BDay``, so serving final bars only changes no decision.

    Fallback when the store cannot serve: ``data.market_data.get_provider()
    .get_daily_bars_between()`` -- the shared ``CompositeProvider`` (FMP
    first, yfinance only as its logged fallback), memoised per ET day.
    Raises on provider failure (``MarketDataError``); the callers isolate
    each ticker.
    """
    from data import eod_bar_store
    from data.market_data import get_provider

    stored = eod_bar_store.daemon_read("dual_momentum", ticker, start, end)
    if stored is not None and not stored.empty:
        return stored

    try:
        day = eod_bar_store._now_et().date().isoformat()
    except Exception:  # noqa: BLE001
        day = date.today().isoformat()
    key = (str(ticker).upper(), str(start), str(end), day)
    with _PROVIDER_FALLBACK_LOCK:
        hit = _PROVIDER_FALLBACK_CACHE.get(key)
    if hit is not None:
        return hit.copy()
    df = get_provider().get_daily_bars_between(ticker, start, end)
    if df is None or df.empty:
        return pd.DataFrame()
    with _PROVIDER_FALLBACK_LOCK:
        for stale in [k for k in _PROVIDER_FALLBACK_CACHE if k[3] != day]:
            _PROVIDER_FALLBACK_CACHE.pop(stale, None)
        _PROVIDER_FALLBACK_CACHE[key] = df.copy()
    return df


@dataclass(frozen=True)
class DualMomentumDecision:
    """One Dual Momentum decision.

    ``available`` False means NO decision could be made (missing data): the
    ``allocation`` is empty and callers must skip anything that acts on it.
    It is never the safe asset. ``reason`` explains the outcome
    (``"absolute_momentum_negative"``, ``"relative_momentum_winner"``, or why
    it is unavailable). ``missing_tickers`` lists proxies with no usable
    12-month return. An available decision always has every proxy's return,
    so it is empty then.
    """

    allocation: Dict[str, float]
    available: bool
    reason: str
    missing_tickers: Tuple[str, ...] = field(default_factory=tuple)


# ---------------------------------------------------------------------------
# Module-level defaults
# ---------------------------------------------------------------------------
_PROXY_US        = "SPY"
_PROXY_INTL      = "VEU"
_PROXY_SAFE      = "BIL"
_LOOKBACK_MONTHS = 12


class DualMomentumAllocator:
    """
    Portfolio-level allocator implementing Antonacci's Dual Momentum.

    Parameters
    ----------
    risky_assets : list[str]
        The two competing risky ETFs. Default: ["SPY", "VEU"].
    safe_asset : str
        The defensive holding when absolute momentum is negative. Default: "BIL".
    lookback_months : int
        Rolling return window in calendar months. Default: 12.
    min_history_days : int
        Minimum trading-day history required before a decision is made.
    """

    def __init__(
        self,
        risky_assets: Optional[List[str]] = None,
        safe_asset: str = _PROXY_SAFE,
        lookback_months: int = _LOOKBACK_MONTHS,
        min_history_days: int = 252,
    ) -> None:
        self.risky_assets: List[str] = risky_assets or [_PROXY_US, _PROXY_INTL]
        self.safe_asset: str = safe_asset
        self.lookback_months: int = lookback_months
        self.min_history_days: int = min_history_days
        self._all_tickers: List[str] = list(set(self.risky_assets + [self.safe_asset]))

    # ------------------------------------------------------------------
    # PUBLIC API
    # ------------------------------------------------------------------

    def decide(
        self,
        as_of_date: date,
        price_data: Optional[Dict[str, pd.DataFrame]] = None,
    ) -> Dict[str, float]:
        """
        Return the portfolio allocation as of ``as_of_date``.

        Decision logic (strictly lookahead-free):
          - Prices through ``as_of_date - 1 business day`` are used.
          - 12-month (~252 trading-day) total return is computed per proxy.
          - Absolute momentum filter: if best risky return <= safe return -> safe.
          - Relative momentum filter: 100% to whichever risky asset won.

        Parameters
        ----------
        as_of_date : date
            The calendar date on which the allocation decision is made.
        price_data : dict[str, pd.DataFrame], optional
            Pre-loaded OHLCV DataFrames keyed by ticker. Fetched if None; a
            proxy missing from it is fetched through the provider.

        Returns
        -------
        dict[str, float]
            A weight dictionary summing to 1.0, e.g. ``{"SPY": 1.0}``, or an
            EMPTY dict when the decision is unavailable (missing data -- see
            :meth:`decide_detailed` for the reason). Never a fabricated
            safe-asset allocation.
        """
        return self.decide_detailed(as_of_date, price_data).allocation

    def decide_detailed(
        self,
        as_of_date: date,
        price_data: Optional[Dict[str, pd.DataFrame]] = None,
    ) -> DualMomentumDecision:
        """Like :meth:`decide`, but returns a :class:`DualMomentumDecision`
        that keeps "unavailable" (missing data, ``available=False``, reason
        naming the missing tickers) distinct from the real safe-asset
        outcome."""
        prices = self._get_close_series(as_of_date, price_data)
        returns_12m = (
            self._compute_lookback_returns(prices, as_of_date) if prices else None
        ) or {}
        missing = tuple(sorted(t for t in self._all_tickers if t not in returns_12m))

        if self.safe_asset not in returns_12m:
            reason = (
                f"no 12-month return for the safe asset {self.safe_asset} "
                f"(missing or insufficient history: {', '.join(missing)})"
            )
            logger.warning(
                "DualMomentumAllocator: decision UNAVAILABLE for %s -- %s.",
                as_of_date, reason,
            )
            return DualMomentumDecision({}, False, reason, missing)

        missing_risky = [t for t in self.risky_assets if t not in returns_12m]
        if missing_risky:
            # Every risky return is required: deciding on a subset could pick
            # the safe asset (and zero Kelly for ALL risky assets) only because
            # the missing one was never compared.
            reason = (
                f"no 12-month return for risky asset(s) {', '.join(missing_risky)} "
                f"(missing or insufficient history: {', '.join(missing)})"
            )
            logger.warning(
                "DualMomentumAllocator: decision UNAVAILABLE for %s -- %s.",
                as_of_date, reason,
            )
            return DualMomentumDecision({}, False, reason, missing)

        allocation, reason = self._apply_dual_momentum_rule(returns_12m)
        return DualMomentumDecision(allocation, True, reason, missing)

    def backtest(
        self,
        start: date,
        end: date,
        price_data: Optional[Dict[str, pd.DataFrame]] = None,
    ) -> pd.DataFrame:
        """
        Walk-forward monthly backtester.

        Generates end-of-month allocation decisions between ``start`` and
        ``end`` and returns a DataFrame of monthly returns, allocations, and
        cumulative wealth.

        Parameters
        ----------
        start, end : date
            Inclusive date range for the simulation.
        price_data : dict[str, pd.DataFrame], optional
            Pre-loaded price history. Fetched if not provided.

        Returns
        -------
        pd.DataFrame
            Columns: date, allocation, return, cumulative_return.
        """
        if price_data is None:
            price_data = self._fetch_history(start, end)

        # Build {ticker: Close Series} for return computation
        close_series: Dict[str, pd.Series] = {}
        for ticker, df in price_data.items():
            if "Close" in df.columns and not df.empty:
                close_series[ticker] = df["Close"].sort_index()

        rebalance_dates = self._monthly_eom_dates(start, end)
        records = []
        prev_date: Optional[date] = None
        # No position until the first real decision: a month the allocator
        # cannot decide (too little history) is not a month in the safe asset.
        current_alloc: Dict[str, float] = {}

        for rebal_date in rebalance_dates:
            try:
                alloc = self.decide(rebal_date, price_data=price_data)
            except Exception as exc:
                logger.warning(
                    "Error computing allocation for %s: %s; holding previous.",
                    rebal_date, exc,
                )
                alloc = current_alloc
            if not alloc:
                # Unavailable: keep holding the last real decision (none yet
                # -> no position, no record).
                alloc = current_alloc

            if prev_date is not None and current_alloc:
                port_ret = self._portfolio_return(
                    current_alloc, close_series, prev_date, rebal_date
                )
                records.append({
                    "date": rebal_date,
                    "allocation": _alloc_label(current_alloc),
                    "return": port_ret,
                })

            current_alloc = alloc
            prev_date = rebal_date

        if not records:
            return pd.DataFrame(columns=["date", "allocation", "return", "cumulative_return"])

        result = pd.DataFrame(records)
        # skipna=False (audit f0170): an unmeasured (NaN) month makes every later
        # cumulative value NaN instead of compounding the gap as a flat 0%.
        result["cumulative_return"] = (1.0 + result["return"]).cumprod(skipna=False) - 1.0
        return result

    # ------------------------------------------------------------------
    # PRIVATE HELPERS
    # ------------------------------------------------------------------

    def _get_close_series(
        self,
        as_of_date: date,
        price_data: Optional[Dict[str, pd.DataFrame]],
    ) -> Dict[str, pd.Series]:
        """Return ``{ticker: Close series up to as_of_date - 1 bday}`` for every
        proxy with at least ``min_history_days`` bars by then (possibly empty).

        A proxy that ``price_data`` lacks (or no ``price_data`` at all) is
        fetched through ``_provider_daily_bars`` (FMP first, yfinance only as
        its logged fallback); each ticker's fetch is isolated. Tickers that
        still lack data are simply absent -- :meth:`decide_detailed` turns
        that into an explicit "unavailable" decision.
        """
        cutoff = pd.Timestamp(as_of_date) - pd.offsets.BDay(1)
        fetch_start = as_of_date - timedelta(days=self.lookback_months * 31 + 60)
        result: Dict[str, pd.Series] = {}
        for ticker in self._all_tickers:
            df = price_data.get(ticker) if price_data is not None else None
            if df is None:
                try:
                    df = _provider_daily_bars(ticker, fetch_start, as_of_date)
                except Exception as exc:  # noqa: BLE001 - per-ticker isolation
                    logger.error("Failed to fetch %s: %s", ticker, exc)
                    continue
            if df is None or df.empty or "Close" not in df.columns:
                continue
            s = df["Close"].sort_index()
            # Normalise timezone so slicing works uniformly
            if getattr(s.index, "tz", None) is not None:
                s.index = s.index.tz_localize(None)
            s = s[s.index <= cutoff]
            if len(s) >= self.min_history_days:
                result[ticker] = s
        return result

    def _fetch_history(self, start: date, end: date) -> Dict[str, pd.DataFrame]:
        """Batch-fetch full OHLCV history for backtesting (provider layer)."""
        fetch_start = start - timedelta(days=self.lookback_months * 31 + 60)
        result: Dict[str, pd.DataFrame] = {}
        for ticker in self._all_tickers:
            try:
                df = _provider_daily_bars(ticker, fetch_start, end)
                if not df.empty:
                    if df.index.tz is not None:
                        df.index = df.index.tz_localize(None)
                    result[ticker] = df
            except Exception as exc:
                logger.error("Failed to fetch history for %s: %s", ticker, exc)
        return result

    def _compute_lookback_returns(
        self,
        prices: Dict[str, pd.Series],
        as_of_date: date,
    ) -> Optional[Dict[str, float]]:
        """
        Compute rolling lookback return for each ticker, strictly lookahead-free.

        Vectorized: uses pd.Series.shift(lookback) so that at position i the
        reference price is prices[i - lookback].  The decision date uses only
        the last index value at or before as_of_date - 1 business day.
        """
        cutoff = pd.Timestamp(as_of_date) - pd.offsets.BDay(1)
        # Convert to ~trading days (21 trading days per calendar month)
        lookback = self.lookback_months * 21
        results: Dict[str, float] = {}

        for ticker, s in prices.items():
            s_sorted = s.sort_index()
            if len(s_sorted) <= lookback:
                continue
            # Fully vectorized rate-of-change: no iterrows
            shifted = s_sorted.shift(lookback)
            roc = (s_sorted - shifted) / shifted
            roc_sliced = roc[roc.index <= cutoff].dropna()
            if roc_sliced.empty:
                continue
            results[ticker] = float(roc_sliced.iloc[-1])

        return results if results else None

    def _apply_dual_momentum_rule(
        self, returns_12m: Dict[str, float]
    ) -> Tuple[Dict[str, float], str]:
        """
        Core Antonacci logic:
          Step 1 – Absolute momentum: best risky return vs. safe return.
          Step 2 – Relative momentum: which risky asset had the higher return?

        Precondition (checked by :meth:`decide_detailed`): ``returns_12m``
        holds the safe asset and at least one risky asset. A missing safe
        return is never read as 0.0% -- it raises ``KeyError`` here.
        Returns ``(allocation, reason)``.
        """
        safe_ret = returns_12m[self.safe_asset]

        risky_rets = {
            t: returns_12m[t]
            for t in self.risky_assets
            if t in returns_12m
        }
        if not risky_rets:
            raise KeyError("no risky asset return (checked by decide_detailed)")

        best_risky_ticker = max(risky_rets, key=lambda t: risky_rets[t])
        best_risky_ret = risky_rets[best_risky_ticker]

        # Absolute momentum filter
        if best_risky_ret <= safe_ret:
            logger.info(
                "Absolute momentum NEGATIVE (best risky=%.4f <= safe=%.4f) -> %s",
                best_risky_ret, safe_ret, self.safe_asset,
            )
            return {self.safe_asset: 1.0}, "absolute_momentum_negative"

        # Relative momentum filter
        logger.info(
            "Absolute momentum POSITIVE -> Relative winner: %s (%.4f)",
            best_risky_ticker, best_risky_ret,
        )
        return {best_risky_ticker: 1.0}, "relative_momentum_winner"

    @staticmethod
    def _monthly_eom_dates(start: date, end: date) -> List[date]:
        """Generate end-of-month business dates between start and end inclusive."""
        rng = pd.date_range(start=start, end=end, freq="BME")
        return [ts.date() for ts in rng if start <= ts.date() <= end]

    @staticmethod
    def _portfolio_return(
        alloc: Dict[str, float],
        close_series: Dict[str, pd.Series],
        from_date: date,
        to_date: date,
    ) -> float:
        """
        Compute weighted portfolio return between two calendar dates.

        Uses the last available price on or before each boundary date.
        Returns NaN when data is unavailable.
        """
        from_ts = pd.Timestamp(from_date)
        to_ts = pd.Timestamp(to_date)
        total_ret = 0.0

        for ticker, weight in alloc.items():
            if weight == 0.0:
                continue
            s = close_series.get(ticker)
            if s is None or s.empty:
                return float("nan")
            before = s[s.index <= from_ts]
            after = s[s.index <= to_ts]
            if before.empty or after.empty:
                return float("nan")
            p_from = float(before.iloc[-1])
            p_to = float(after.iloc[-1])
            if p_from <= 0.0:
                return float("nan")
            total_ret += weight * ((p_to - p_from) / p_from)

        return total_ret


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def _alloc_label(alloc: Dict[str, float]) -> str:
    """Human-readable allocation label, e.g. 'SPY(100%)'."""
    parts = [f"{t}({w * 100:.0f}%)" for t, w in alloc.items() if w > 0]
    return ", ".join(parts) if parts else "NONE"
