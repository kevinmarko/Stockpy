"""Strategy performance evaluation. Provides calibration_curve (conviction vs. realized win rate from closed trades) and calculate_equity_curve_metrics (Sharpe, Calmar, max drawdown, max-DD duration, CAGR) from an account equity curve, plus portfolio heat / edge / attribution helpers. Undefined statistics degrade to NaN, never a fabricated 0.0."""

# =============================================================================
# MODULE: EVALUATION ENGINE
# File: evaluation_engine.py
# Description: Implements post-trade evaluation (MFE/MAE/Edge Ratio) and
#              Brinson-Fachler sector attribution. Position sizing ("Kelly Target")
#              is sizing/kelly.py + StrategyEngine._calculate_kelly_sizing — see CLAUDE.md.
# =============================================================================

import json
import logging
import math
import threading
import numpy as np
import pandas as pd
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple, TYPE_CHECKING
from diagnostics_and_visuals import telemetry

if TYPE_CHECKING:
    # Type-checking-only import so the `transactions_store: Optional[
    # "TransactionsStore"]` annotation on evaluate_portfolio() below resolves
    # under static analysis (ruff's F821 "undefined name" check flags a
    # quoted forward reference to a name that is never bound anywhere in the
    # module, TYPE_CHECKING-guarded or not) -- the real import stays
    # function-local inside evaluate_portfolio() itself so this module keeps
    # its existing lazy-import discipline for the heavy transactions_store
    # dependency at runtime.
    from transactions_store import TransactionsStore

# Configure module logger
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("EvaluationEngine")

# Degenerate-denominator guard (CLAUDE.md convention: `< 1e-12`, never an exact
# `== 0`/`> 0` check) for MAE as the Edge Ratio denominator and for the entry
# price as the MFE/MAE denominator.
_DEGENERATE_EXCURSION = 1e-12

# Exchange timezone: daily bars carry the exchange-local session date.
_EXCHANGE_TZ = "America/New_York"
# Median bar spacing at/above which a history is treated as daily bars.
_DAILY_MIN_SPACING = pd.Timedelta(hours=20)
# How far (relative) a raw fill may sit outside its entry bar's [Low, High]
# before the bars are treated as inconsistent with the fill (2026-11-23).
# Bars are split- AND dividend-adjusted (FMP_BARS_ADJUSTMENT) while ledger
# fills are raw prices; a later split rescales the entry bar by its ratio
# (>= 1.5x for any real split), a later dividend by ~1%. 2% keeps recent
# dividend drift measurable and rejects every split.
_ENTRY_BAR_TOLERANCE = 0.02

# "Entry price not measurable" is re-evaluated every cycle for the same closed
# trade; it warns once per process per (symbol, entry stamp, price, reason) and
# repeats go to DEBUG. Registered in tests/_process_global_caches.py.
_ENTRY_UNMEASURABLE_WARNED: set = set()
_ENTRY_UNMEASURABLE_LOCK = threading.Lock()

# Try importing QuantFAA library for Brinson-Fachler attribution
try:
    import quantfaa  # type: ignore
    QUANTFAA_AVAILABLE = True
except ImportError:
    QUANTFAA_AVAILABLE = False



def _heat_halted_advice(advice):
    """Robinhood advice for a row the portfolio heat limit halted: no fresh
    capital. ``N/A`` (no Robinhood position) stays as it is."""
    if not isinstance(advice, str) or advice == "N/A":
        return advice
    if advice.startswith("No current position"):
        return "No current position. Entry halted by the portfolio heat limit."
    return "Fresh capital halted (portfolio heat limit): do not add; maintain the existing position."

class EvaluationEngine:
    """
    Handles post-trade analytics, asset allocation optimization,
    and performance attribution modeling.
    """
    def __init__(self, max_portfolio_heat: float = 0.06):
        # 6% total institutional open risk threshold
        self.max_portfolio_heat = max_portfolio_heat

    @staticmethod
    def _maybe_fetch_intraday_hold_period(
        symbol: Optional[str],
        intraday_provider: Optional[Any],
        entry_ts: pd.Timestamp,
        exit_ts: pd.Timestamp,
    ) -> Optional[pd.DataFrame]:
        """Opt-in hourly-bar hold-period fetch for calculate_edge_ratio (B2).

        Returns the hourly-bar slice over [entry_ts, exit_ts], or None when
        the feature is off, inputs are missing, or the fetch/slice fails or
        comes back empty -- callers must treat None as "fall back to the
        existing daily history_df", never as an error.

        A closed hold's hourly bars never change, so they are fetched once
        and kept (FMP PR 4, ``data/hold_window_bars.py``): a stored hold is
        served with no request; a hold is stored only once it is final (the
        exit's ET session is over); an entry older than the vendor's bounded
        hourly window (``FMP_HOURLY_HISTORY_DAYS``) with nothing stored has
        no hourly bars (None, no request: the old trailing-30-day window
        would have sliced a TRUNCATED hold whose first bar is not the entry
        bar); a fetched frame that does not span entry..exit
        (``hold_window_bars.frame_covers_hold``) is neither used nor stored;
        a failed fetch is not retried for that trade until the next ET day.
        The request covers entry..today, not a fixed 30 days.
        """
        if symbol is None or intraday_provider is None:
            return None
        try:
            from settings import settings as _settings
            if not bool(getattr(_settings, "EXCURSION_INTRADAY_ENABLED", False)):
                return None
        except Exception:  # noqa: BLE001 - never let a settings read block MFE/MAE
            return None

        try:
            from data import hold_window_bars as _hwb
        except Exception:  # noqa: BLE001 - degrade to daily bars
            return None
        sym = str(symbol).strip().upper()
        stored = _hwb.load(sym, entry_ts, exit_ts)
        if stored is not None:
            return None if stored.empty else stored
        try:
            now = _hwb.now_et()
        except Exception:  # noqa: BLE001
            return None
        if not _hwb.within_hourly_window(entry_ts, now):
            telemetry.debug(json.dumps({
                "event": "intraday_excursion_unavailable",
                "symbol": sym,
                "reason": "entry_before_hourly_window",
            }))
            return None
        if _hwb.fetch_failed_today(sym, entry_ts, exit_ts, now):
            return None

        try:
            lookback_days = _hwb.lookback_days_for(entry_ts, now)
            hourly_df = intraday_provider.get_intraday_bars(
                symbol, lookback_days=lookback_days, interval="1h"
            )
            if hourly_df is None or hourly_df.empty:
                _hwb.mark_fetch_failed(sym, entry_ts, exit_ts, now)
                return None
            source = (getattr(hourly_df, "attrs", None) or {}).get("source")
            if not isinstance(hourly_df.index, pd.DatetimeIndex):
                hourly_df = hourly_df.copy()
                hourly_df.index = pd.to_datetime(hourly_df.index)
            # Naive hourly stamps are exchange-local (America/New_York) wall
            # time: both providers return them that way (FMP's chart dates;
            # yfinance after tz_localize(None)). The hold is sliced on naive
            # UTC, so localize to ET and convert (a repeated DST hour is
            # dropped, a nonexistent one never occurs on exchange bars).
            hourly_df = hourly_df.copy()
            if hourly_df.index.tz is not None:
                hourly_df.index = hourly_df.index.tz_convert("UTC").tz_localize(None)
            else:
                et_idx = hourly_df.index.tz_localize(
                    "America/New_York", ambiguous="NaT", nonexistent="NaT"
                )
                hourly_df = hourly_df[~et_idx.isna()]
                hourly_df.index = et_idx[~et_idx.isna()].tz_convert("UTC").tz_localize(None)

            if not _hwb.frame_covers_hold(hourly_df.index, entry_ts, exit_ts, now):
                # A frame that does not span the hold (it starts after the
                # entry or ends before the exit's session) would slice a
                # truncated hold: neither stored nor used (daily bars), and
                # latched like a failed fetch.
                _hwb.mark_fetch_failed(sym, entry_ts, exit_ts, now)
                telemetry.debug(json.dumps({
                    "event": "intraday_excursion_unavailable",
                    "symbol": sym,
                    "reason": "hourly_frame_does_not_cover_hold",
                }))
                return None
            hourly_hold = hourly_df.loc[entry_ts:exit_ts]
            if _hwb.hold_is_final(exit_ts, now):
                _hwb.save(sym, entry_ts, exit_ts, hourly_hold,
                          source=source if isinstance(source, str) else None)
            if hourly_hold.empty:
                return None
            return hourly_hold
        except Exception as exc:  # noqa: BLE001 - degrade to daily bars, never raise
            _hwb.mark_fetch_failed(sym, entry_ts, exit_ts, now)
            telemetry.debug(json.dumps({
                "event": "intraday_excursion_fetch_failed",
                "symbol": symbol,
                "error": str(exc),
            }))
            return None

    # ------------------------------------------------------------------
    # Shared excursion helpers (used by calculate_edge_ratio AND
    # evaluate_portfolio so the two paths can never drift apart).
    # ------------------------------------------------------------------

    @staticmethod
    def _edge_ratio_from(mfe: Any, mae: Any) -> float:
        """Edge Ratio = MFE / MAE, or NaN when it is not measurable.

        NaN (CONSTRAINT #4 -- never a fabricated proxy) when either input is
        missing/non-finite, or when MAE is below ``_DEGENERATE_EXCURSION``
        (1e-12): a trade that never moved against its entry has no finite
        favorable/adverse ratio. The old ``mfe / 1e-6`` stand-in turned a
        0-MAE trade with a 5% MFE into 50,000 (and float-noise MAE into ~1e14),
        and a flat trade into a fabricated 0.0.
        """
        try:
            mfe_f = float(mfe)
            mae_f = float(mae)
        except (TypeError, ValueError):
            return float("nan")
        if not (math.isfinite(mfe_f) and math.isfinite(mae_f)):
            return float("nan")
        if mae_f < _DEGENERATE_EXCURSION:
            return float("nan")
        return mfe_f / mae_f

    @staticmethod
    def _normalize_trade_side(side: Any) -> Optional[str]:
        """``'long'`` / ``'short'`` from a ledger side, None when unrecognized.

        ``None`` means "not supplied" and keeps the historical long default.
        TransactionsStore rows use ``long``/``short``; paper/broker rows use
        ``BUY``/``SELL`` (the paper bridge maps a SELL entry to ``short``).
        Delegates to the shared ``shared.trade_side.normalize_trade_side``;
        the inline mapping below is the identical fallback for when that
        module cannot be imported.
        """
        try:
            from shared.trade_side import normalize_trade_side
        except ImportError:
            normalize_trade_side = None
        if normalize_trade_side is not None:
            # none_means_long only for a literal None: the shared helper also
            # maps blank strings to "no side", which must stay unrecognized
            # (None) here, as before.
            return normalize_trade_side(side, none_means_long=side is None)
        if side is None:
            return "long"
        s = str(side).strip().lower()
        if s in ("long", "buy"):
            return "long"
        if s in ("short", "sell", "sell_short"):
            return "short"
        return None

    @staticmethod
    def _excursions(entry_price: Any, high_price: Any, low_price: Any, side: Optional[str]) -> tuple:
        """UNROUNDED ``(mae, mfe)`` as positive fractions of the entry price.

        Long: MAE = (entry - low)/entry, MFE = (high - entry)/entry. Short: the
        two swap. Both are clamped at 0. ``(nan, nan)`` (CONSTRAINT #4) when
        the side is not ``'long'``/``'short'``, the entry price is missing,
        non-finite or below ``_DEGENERATE_EXCURSION``, or either extreme is
        missing/non-finite. Single source of excursion math for
        ``calculate_edge_ratio``, ``evaluate_portfolio`` and the (rounded,
        public) ``calculate_excursion_metrics``.
        """
        nan = float("nan")
        if side not in ("long", "short"):
            return nan, nan
        try:
            entry_px = float(entry_price)
            hi = float(high_price)
            lo = float(low_price)
        except (TypeError, ValueError):
            return nan, nan
        if not (math.isfinite(entry_px) and math.isfinite(hi) and math.isfinite(lo)):
            return nan, nan
        if entry_px < _DEGENERATE_EXCURSION:
            return nan, nan
        up = (hi - entry_px) / entry_px
        down = (entry_px - lo) / entry_px
        if side == "long":
            return max(0.0, down), max(0.0, up)
        return max(0.0, up), max(0.0, down)

    #: Reasons ``_entry_unmeasurable_reason`` returns (skip-count keys).
    SKIP_FILL_OUTSIDE_ENTRY_BAR = "fill_outside_entry_bar"
    SKIP_ENTRY_BAR_MISSING = "entry_bar_missing"

    @classmethod
    def _entry_unmeasurable_reason(
        cls, entry_price: Any, hold_period: pd.DataFrame, entry_ts: Any = None
    ) -> Optional[str]:
        """None when the raw fill can be measured against these bars, else why not.

        Ledger fills are raw prices; the bars are split- and dividend-adjusted.
        A split after entry rescales every pre-split bar (a 4:1 split turns a
        $100 entry bar into ~$25), and comparing the raw $100 fill with those
        bars would score a ~75% adverse excursion that never happened. So the
        fill must lie within the hold's FIRST bar's [Low, High] +/-
        ``_ENTRY_BAR_TOLERANCE`` (``SKIP_FILL_OUTSIDE_ENTRY_BAR`` otherwise).
        The first bar, not the whole hold: a split DURING the hold leaves
        post-split bars at the fill's scale, so the whole range would still
        contain the fill.

        Daily bars: that first bar must BE the entry session (America/New_York
        date of ``entry_ts``). When the entry-day bar is missing, a later
        session's bar would be tested instead, and the trades that moved most
        would be skipped as if split: ``SKIP_ENTRY_BAR_MISSING`` instead.
        Intraday bars: the slice starts at the first bar stamped at/after the
        fill (a disclosed limit: a > 2% move before that bar skips the trade).

        Callers skip the trade or leave MFE/MAE NaN (CONSTRAINT #4), never
        rescale by a guessed factor. Missing/non-finite price or range ->
        ``SKIP_FILL_OUTSIDE_ENTRY_BAR``.
        """
        try:
            px = float(entry_price)
            first = hold_period.iloc[0]
            lo = float(first["Low"])
            hi = float(first["High"])
        except (TypeError, ValueError, KeyError, IndexError):
            return cls.SKIP_FILL_OUTSIDE_ENTRY_BAR
        if not (math.isfinite(px) and math.isfinite(lo) and math.isfinite(hi)):
            return cls.SKIP_FILL_OUTSIDE_ENTRY_BAR
        if entry_ts is not None and cls._is_daily_index(hold_period.index):
            try:
                entry_day = cls._exchange_date(
                    cls._to_naive_utc(entry_ts), was_aware=cls._is_tz_aware(entry_ts)
                )
                first_day = cls._daily_bar_dates(hold_period.index[:1])[0]
            except Exception:  # noqa: BLE001 - undatable: cannot confirm the entry bar
                return cls.SKIP_ENTRY_BAR_MISSING
            if first_day != entry_day:
                return cls.SKIP_ENTRY_BAR_MISSING
        if not (lo * (1.0 - _ENTRY_BAR_TOLERANCE) <= px <= hi * (1.0 + _ENTRY_BAR_TOLERANCE)):
            return cls.SKIP_FILL_OUTSIDE_ENTRY_BAR
        return None

    # -- hold-window alignment ------------------------------------------------
    #
    # ONE rule, shared by calculate_edge_ratio and evaluate_portfolio:
    #   * Trade timestamps: an aware value is converted to UTC; a naive value
    #     IS UTC (this repo's ledger convention). Both become naive UTC.
    #   * Intraday bars: the index is put in naive UTC too (aware -> UTC; naive
    #     is assumed UTC) and the hold is sliced on the exact timestamps.
    #   * Daily bars: each bar is keyed by its exchange calendar date and each
    #     trade timestamp is mapped to its America/New_York calendar date, then
    #     the bars from the entry date through the exit date (inclusive) are
    #     used. A 20:30 ET fill is 00:30 UTC the NEXT day; keying by the UTC
    #     date would drop the real entry-day bar.

    @staticmethod
    def _to_naive_utc(ts: Any) -> pd.Timestamp:
        """Aware -> converted to UTC; naive -> taken as UTC. Returns naive."""
        t = pd.Timestamp(ts)
        if t.tzinfo is not None:
            t = t.tz_convert("UTC").tz_localize(None)
        return t

    @staticmethod
    def _is_tz_aware(ts: Any) -> bool:
        """True when ``ts`` carries its own UTC offset (an aware datetime /
        Timestamp, or a string with an explicit offset such as ``Z`` or
        ``-05:00``). Checked on the ORIGINAL input, before ``_to_naive_utc``
        drops the timezone. Unparseable -> False."""
        try:
            return pd.Timestamp(ts).tzinfo is not None
        except Exception:  # noqa: BLE001 - unparseable: let _to_naive_utc raise/handle
            return False

    @staticmethod
    def _exchange_date(ts_naive_utc: pd.Timestamp, was_aware: bool = False) -> pd.Timestamp:
        """America/New_York calendar date (midnight, naive) of a naive-UTC stamp.

        ``was_aware``: the ORIGINAL input carried a timezone (see
        ``_is_tz_aware``). An aware input is a real instant and is ALWAYS
        converted to New York time -- including one that lands on exactly
        00:00:00 UTC: 2026-11-17T19:00:00-05:00 (an after-hours fill) is
        2026-11-18 00:00 UTC and must stay on the 11-17 session, not move a
        session late (bug fixed 2026-11-19: the midnight check below used to
        run on the converted value).

        A NAIVE value at exactly 00:00:00 is a DATE-ONLY value (a ``date``, a
        ``"YYYY-MM-DD"`` string, or a ledger row stored at midnight), not a
        UTC instant, and keeps its own date -- otherwise every date-only input
        would shift back to the previous New York day. Honest limitation: a
        naive ledger stamp of exactly 00:00:00.000000 (which this repo's
        convention reads as UTC = 19:00/20:00 ET) is indistinguishable from a
        date-only value and is read as the date; write fills with an offset
        to avoid the ambiguity.
        """
        t = pd.Timestamp(ts_naive_utc)
        if not was_aware and t == t.normalize():
            return t
        return t.tz_localize("UTC").tz_convert(_EXCHANGE_TZ).tz_localize(None).normalize()

    @staticmethod
    def _is_daily_index(index: pd.DatetimeIndex) -> bool:
        """True when ``index`` holds daily (one-per-session) bars.

        Two or more distinct stamps: daily when the median spacing between
        consecutive bars is >= ``_DAILY_MIN_SPACING`` (20h), whatever the
        time of day the vendor stamps them at (00:00, 05:00 UTC = New York
        midnight, 16:00 close...). Weekends/holidays only widen the spacing.
        A single bar has no spacing: daily only when stamped at midnight in
        its own timezone (or, for an aware index, at New York midnight).
        """
        try:
            if len(index) == 0:
                return False
            uniq = index.unique().sort_values()
            if len(uniq) >= 2:
                spacing = pd.Series(uniq[1:] - uniq[:-1]).median()
                return bool(spacing >= _DAILY_MIN_SPACING)
            if bool((uniq == uniq.normalize()).all()):
                return True
            if uniq.tz is not None:
                ny = uniq.tz_convert(_EXCHANGE_TZ)
                return bool((ny == ny.normalize()).all())
            return False
        except Exception:  # noqa: BLE001 - unknown index shape: treat as intraday (exact slice)
            return False

    @staticmethod
    def _daily_bar_dates(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
        """Exchange calendar date (naive midnight) of each daily bar.

        Naive index: the stamp's own date. Aware index stamped at midnight in
        its own timezone (e.g. UTC-midnight date labels): that date. Any other
        aware index (e.g. 05:00 UTC = New York midnight, 21:00 UTC = the
        16:00 ET close): converted to America/New_York first.
        """
        if index.tz is None:
            return index.normalize()
        if bool((index == index.normalize()).all()):
            return index.tz_localize(None).normalize()
        return index.tz_convert(_EXCHANGE_TZ).tz_localize(None).normalize()

    @classmethod
    def _hold_period_bars(
        cls, history_df: pd.DataFrame, entry_date: Any, exit_date: Any
    ) -> tuple:
        """Bars covering a hold, plus how they were chosen.

        Returns ``(hold_period, bars, entry_utc, exit_utc)``: ``bars`` is
        ``"daily"`` or ``"intraday"``; ``entry_utc``/``exit_utc`` are the trade
        timestamps as naive UTC. The single place where the history index's
        timezone, the trade timestamps and the slice are aligned (see the rule
        above) -- ``calculate_edge_ratio`` and ``evaluate_portfolio`` both call
        it so they cannot drift.

        Daily bars: entry date .. exit date inclusive. Honest limitation: a
        daily bar's High/Low covers the whole session, so the entry-day and
        exit-day bars can include prices from before the entry fill / after
        the exit fill -- the excursion is "over the sessions the trade was
        held", not the exact hold. No bar after the exit date is ever used.
        """
        if not isinstance(history_df.index, pd.DatetimeIndex):
            history_df = history_df.copy()
            history_df.index = pd.to_datetime(history_df.index)
        if not history_df.index.is_monotonic_increasing:
            history_df = history_df.sort_index()

        entry_utc = cls._to_naive_utc(entry_date)
        exit_utc = cls._to_naive_utc(exit_date)

        if cls._is_daily_index(history_df.index):
            bar_dates = cls._daily_bar_dates(history_df.index)
            entry_day = cls._exchange_date(entry_utc, was_aware=cls._is_tz_aware(entry_date))
            exit_day = cls._exchange_date(exit_utc, was_aware=cls._is_tz_aware(exit_date))
            mask = (bar_dates >= entry_day) & (bar_dates <= exit_day)
            return history_df[np.asarray(mask)], "daily", entry_utc, exit_utc

        if history_df.index.tz is not None:
            history_df = history_df.copy()
            history_df.index = history_df.index.tz_convert(None)  # naive UTC
        return history_df.loc[entry_utc:exit_utc], "intraday", entry_utc, exit_utc

    @classmethod
    def _slice_hold_period(
        cls, history_df: pd.DataFrame, entry_ts: Any, exit_ts: Any
    ) -> pd.DataFrame:
        """Bars covering a hold (see ``_hold_period_bars``)."""
        return cls._hold_period_bars(history_df, entry_ts, exit_ts)[0]

    def calculate_edge_ratio(
        self,
        history_df: pd.DataFrame,
        trade_entry_price: float,
        entry_date: Any,
        exit_date: Any,
        symbol: Optional[str] = None,
        intraday_provider: Optional[Any] = None,
        side: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Calculates Maximum Favorable Excursion (MFE) and Maximum Adverse Excursion (MAE),
        normalizing MFE against MAE to output the Edge Ratio.
        Logs standard deviation of returns alongside the Edge Ratio as structured JSON.
        MAE is always reported as a POSITIVE number representing the magnitude of adverse move.

        Side-aware: ``side`` (``long``/``short``, or ``BUY``/``SELL``; None =
        long, the historical default) picks the direction. Long: MFE =
        (max High - entry)/entry, MAE = (entry - min Low)/entry. Short: MFE =
        (entry - min Low)/entry, MAE = (max High - entry)/entry. An
        unrecognized side gives NaN MFE/MAE (direction unknown).

        Edge Ratio is NaN (never a proxy) when MFE or MAE is NaN or MAE <
        1e-12; ``Return Std Dev`` is NaN with fewer than two returns.

        Hold window: daily bars are taken by calendar day, entry day through
        exit day inclusive (see ``_slice_hold_period`` for the disclosed
        limitation: those days' High/Low can include prices outside the exact
        hold).

        Opt-in intraday-hourly excursion (Phase-1 audit item B2,
        ``settings.EXCURSION_INTRADAY_ENABLED``): when the setting is True AND
        both ``symbol`` and ``intraday_provider`` (a ``MarketDataProvider``,
        e.g. ``data.market_data.get_provider()``) are supplied, this attempts
        to fetch hourly bars over the hold window and uses those instead of
        ``history_df`` for finer MFE/MAE resolution on same-day/short holds.
        Any failure (missing provider/symbol, fetch error, empty result)
        degrades silently to the existing daily ``history_df`` path — never
        raises, never blocks the excursion calculation. Callers that don't
        pass ``symbol``/``intraday_provider`` are entirely unaffected.
        """
        if history_df is None or history_df.empty:
            telemetry.warning("Empty history DataFrame provided for Edge Ratio calculation.")
            return {"MFE": np.nan, "MAE": np.nan, "Edge Ratio": np.nan, "Return Std Dev": np.nan}

        try:
            norm_side = self._normalize_trade_side(side)

            # One shared alignment rule (see _hold_period_bars): trade
            # timestamps become naive UTC (naive input IS UTC); daily bars are
            # taken by America/New_York session date, entry date .. exit date
            # inclusive; intraday bars are sliced on exact naive-UTC stamps.
            hold_period, bars_used, entry_ts, exit_ts = self._hold_period_bars(
                history_df, entry_date, exit_date
            )

            intraday_hold_period = self._maybe_fetch_intraday_hold_period(
                symbol=symbol,
                intraday_provider=intraday_provider,
                entry_ts=entry_ts,
                exit_ts=exit_ts,
            )
            if intraday_hold_period is not None:
                hold_period = intraday_hold_period
                bars_used = "intraday"

            if hold_period.empty:
                telemetry.warning(f"No pricing data found between {entry_ts} and {exit_ts}.")
                return {"MFE": np.nan, "MAE": np.nan, "Edge Ratio": np.nan, "Return Std Dev": np.nan}

            _why = self._entry_unmeasurable_reason(
                trade_entry_price, hold_period, None if bars_used == "intraday" else entry_date
            )
            if _why is not None:
                _sym = str(symbol).upper() if symbol else "<unknown symbol>"
                _key = (_sym, str(entry_ts), str(trade_entry_price), _why)
                with _ENTRY_UNMEASURABLE_LOCK:
                    _repeat = _key in _ENTRY_UNMEASURABLE_WARNED
                    _ENTRY_UNMEASURABLE_WARNED.add(_key)
                (telemetry.debug if _repeat else telemetry.warning)(
                    f"{_sym}: entry price {trade_entry_price} (entry {entry_ts}) not measurable "
                    f"against these bars ({_why}; adjusted bars vs raw fill, e.g. a later "
                    f"split): MFE/MAE left NaN."
                    + (" (repeat)" if _repeat else "")
                )
                return {"MFE": np.nan, "MAE": np.nan, "Edge Ratio": np.nan, "Return Std Dev": np.nan}

            # Localized high and low extreme prices
            max_high = float(hold_period["High"].max())
            min_low = float(hold_period["Low"].min())

            # MFE and MAE relative to the trade entry price, by side
            # (unrounded; NaN when the side/entry/extremes are unusable).
            if norm_side is None:
                telemetry.warning(f"Unrecognized trade side {side!r}: MFE/MAE left NaN.")
            mae, mfe = self._excursions(trade_entry_price, max_high, min_low, norm_side)

            # Normalize MFE by MAE to calculate Edge Ratio (NaN when undefined).
            edge_ratio = self._edge_ratio_from(mfe, mae)

            # Return std dev over the hold; NaN (not 0.0) with < 2 returns.
            pct_returns = hold_period["Close"].pct_change().dropna()
            std_dev = float(pct_returns.std()) if len(pct_returns) > 1 else float("nan")

            # Log metrics as structured JSON telemetry
            # "symbol" (logging only; None when the caller did not pass one)
            # lets observability/trade_postmortem.py join a record to a trade
            # by symbol instead of price + dates alone.
            log_payload = {
                "metric": "post_trade_evaluation",
                "symbol": str(symbol).upper() if symbol else None,
                "trade_entry_price": float(trade_entry_price) if not pd.isna(trade_entry_price) else None,
                "entry_date": str(entry_ts.date()),
                "exit_date": str(exit_ts.date()),
                "mfe": float(mfe) if not pd.isna(mfe) else None,
                "mae": float(mae) if not pd.isna(mae) else None,
                "edge_ratio": float(edge_ratio) if not pd.isna(edge_ratio) else None,
                # None, never a bare NaN token (invalid JSON).
                "std_dev_returns": float(std_dev) if not pd.isna(std_dev) else None,
                # Direction the excursion was measured in, and the bar
                # resolution ("daily" = whole calendar days entry..exit
                # inclusive, so extremes can fall outside the exact hold).
                "side": norm_side,
                "bars": bars_used,
            }
            telemetry.info(json.dumps(log_payload))

            return {
                "MFE": float(mfe) if not pd.isna(mfe) else np.nan,
                "MAE": float(mae) if not pd.isna(mae) else np.nan,
                "Edge Ratio": float(edge_ratio) if not pd.isna(edge_ratio) else np.nan,
                "Return Std Dev": float(std_dev) if not pd.isna(std_dev) else np.nan,
            }

        except Exception as e:
            telemetry.error(json.dumps({
                "event": "edge_ratio_failed",
                "error": str(e)
            }))
            return {"MFE": np.nan, "MAE": np.nan, "Edge Ratio": np.nan, "Return Std Dev": np.nan}

    def calculate_excursion_metrics(
        self,
        entry_price: float,
        high_price: float,
        low_price: float,
        position_type: str = 'long'
    ) -> tuple:
        """
        Calculates Maximum Favorable Excursion (MFE) and Maximum Adverse Excursion (MAE).
        Both values are returned as POSITIVE magnitudes (fraction of entry price).
        F-02 FIX: MAE must be a positive loss magnitude, not a negative signed value.
        Returns: (mae, mfe) — consistent with evaluate_portfolio() unpack order.
        """
        try:
            if pd.isna(entry_price) or entry_price <= 0:
                return float('nan'), float('nan')
            side = 'long' if position_type == 'long' else 'short'
            mae, mfe = self._excursions(entry_price, high_price, low_price, side)
            if math.isnan(mae) or math.isnan(mfe):
                return float('nan'), float('nan')
            # Public surface keeps its historical 4-dp rounding (display /
            # back-compat). Internal callers that need an Edge Ratio use the
            # unrounded _excursions() -- rounding first turned an MAE below
            # 0.00005 into 0 (Edge Ratio NaN) and skewed small-MAE ratios.
            return round(mae, 4), round(mfe, 4)
        except Exception as e:
            logger.error(f"Error calculating excursion metrics: {e}")
            return float('nan'), float('nan')

    def calculate_tail_dependency(self, var_95: float, beta: float) -> float:
        """
        Calculates CoVaR Proxy (Conditional Value at Risk / Tail Dependency Risk).
        Measures systemic tail dependency by scaling the asset's idiosyncratic
        Value at Risk (VaR) by its market Beta to gauge vulnerability during market shocks.
        """
        try:
            if pd.isna(var_95) or pd.isna(beta):
                return float('nan')
            
            # CoVaR Proxy: absolute VaR scaled by Beta. 
            # Negative Beta assets act as hedges, so we floor beta at 0.0 to represent 0 systemic tail drag.
            covar = abs(var_95) * max(beta, 0.0)
            return round(covar, 4)
        except Exception as e:
            logger.error(f"Error calculating tail dependency risk: {e}")
            return float('nan')

    def calculate_brinson_fachler(self, portfolio_weights, benchmark_weights,
                                  portfolio_returns=None, benchmark_returns=None):
        """
        Implements Brinson-Fachler performance attribution modeling.
        If portfolio_weights is a DataFrame, it behaves like the old DataFrame method for compatibility.
        Allocation Effect = (w_p - w_b) * (R_b - R_total_b)
        Selection Effect = w_b * (R_p - R_b)
        """
        # Compatibility check: if a DataFrame is passed, route to compat handler
        if isinstance(portfolio_weights, pd.DataFrame):
            return self._calculate_brinson_fachler_compat(portfolio_weights, benchmark_weights)

        try:
            df = pd.DataFrame({
                'w_p': portfolio_weights,
                'w_b': benchmark_weights,
                'R_p': portfolio_returns,
                'R_b': benchmark_returns
            }).fillna(0)

            # Benchmark total return
            R_total_b = np.average(df['R_b'], weights=df['w_b']) if df['w_b'].sum() > 0 else 0

            df['BF_Allocation'] = (df['w_p'] - df['w_b']) * (df['R_b'] - R_total_b)
            df['BF_Selection'] = df['w_b'] * (df['R_p'] - df['R_b'])
            # FIX (2026-08 attribution audit): this branch previously omitted
            # the interaction effect entirely, breaking the fundamental
            # Brinson-Fachler identity
            # (Allocation + Selection + Interaction == Active Return) whenever
            # both weight AND return differ between portfolio and benchmark for
            # a sector (the general case). Mirrors the DataFrame/compat path's
            # correct `interaction_effect` formula below.
            df['BF_Interaction'] = (df['w_p'] - df['w_b']) * (df['R_p'] - df['R_b'])

            return df[['BF_Allocation', 'BF_Selection', 'BF_Interaction']]
        except Exception as e:
            logger.error(f"Error calculating Brinson-Fachler attribution: {e}")
            return pd.DataFrame()

    def _calculate_brinson_fachler_compat(
        self, 
        portfolio_df: pd.DataFrame, 
        benchmark_df: pd.DataFrame
    ) -> Dict[str, Any]:
        """
        Executes a Brinson-Fachler performance attribution model to decompose
        active portfolio returns into Allocation, Selection, and Interaction effects.
        Reshapes input DataFrames and integrates QuantFAA with local robust fallback.
        """
        try:
            # Attempt to use QuantFAA library if available
            if QUANTFAA_AVAILABLE:
                try:
                    p_df = portfolio_df.rename(columns=lambda x: x.strip())
                    b_df = benchmark_df.rename(columns=lambda x: x.strip())
                    pass
                except Exception as lib_err:
                    telemetry.warning(f"QuantFAA attribution call failed: {lib_err}. Reverting to fallback.")

            # Fallback/Local Implementation
            p_clean = portfolio_df.copy()
            b_clean = benchmark_df.copy()

            # Normalize column names
            p_clean.columns = [col.strip().lower() for col in p_clean.columns]
            b_clean.columns = [col.strip().lower() for col in b_clean.columns]

            # Rename mapping helper
            name_map = {
                "sector": "sector",
                "portfolio_weight": "weight_p",
                "portfolio_return": "return_p",
                "benchmark_weight": "weight_b",
                "benchmark_return": "return_b",
                "weight": "weight_p",
                "return": "return_p"
            }

            p_clean = p_clean.rename(columns={c: name_map[c] for c in p_clean.columns if c in name_map})
            b_clean = b_clean.rename(columns={c: name_map[c] for c in b_clean.columns if c in name_map})

            # Check required columns
            for col in ["sector", "weight_p", "return_p"]:
                if col not in p_clean.columns:
                    if col == "weight_p" and "weight" in p_clean.columns:
                        p_clean["weight_p"] = p_clean["weight"]
                    elif col == "return_p" and "return" in p_clean.columns:
                        p_clean["return_p"] = p_clean["return"]
                    else:
                        raise ValueError(f"Portfolio DataFrame missing required column: {col}")

            for col in ["sector", "weight_b", "return_b"]:
                if col not in b_clean.columns:
                    if col == "weight_b" and "weight" in b_clean.columns:
                        b_clean["weight_b"] = b_clean["weight"]
                    elif col == "return_b" and "return" in b_clean.columns:
                        b_clean["return_b"] = b_clean["return"]
                    else:
                        raise ValueError(f"Benchmark DataFrame missing required column: {col}")

            # Merge portfolio and benchmark on Sector
            merged = pd.merge(
                p_clean[["sector", "weight_p", "return_p"]],
                b_clean[["sector", "weight_b", "return_b"]],
                on="sector",
                how="outer"
            ).fillna(0.0)

            # Total returns calculations
            r_p = float((merged["weight_p"] * merged["return_p"]).sum())
            r_b = float((merged["weight_b"] * merged["return_b"]).sum())
            active_return = r_p - r_b

            # Decompose effects per sector
            merged["allocation_effect"] = (merged["weight_p"] - merged["weight_b"]) * (merged["return_b"] - r_b)
            merged["selection_effect"] = merged["weight_b"] * (merged["return_p"] - merged["return_b"])
            merged["interaction_effect"] = (merged["weight_p"] - merged["weight_b"]) * (merged["return_p"] - merged["return_b"])
            merged["total_attribution"] = (
                merged["allocation_effect"] + 
                merged["selection_effect"] + 
                merged["interaction_effect"]
            )

            # Total aggregate effects
            total_alloc = float(merged["allocation_effect"].sum())
            total_select = float(merged["selection_effect"].sum())
            total_inter = float(merged["interaction_effect"].sum())
            sum_attribution = total_alloc + total_select + total_inter

            diff = abs(active_return - sum_attribution)
            if diff > 1e-5:
                telemetry.warning(f"Brinson-Fachler attribution drift detected: {diff:.6f}")

            # F-03 FIX: Replace iterrows() with vectorized dict comprehension
            sector_attribution = {
                row["sector"]: {
                    "weight_p":           round(float(row["weight_p"]),           6),
                    "weight_b":           round(float(row["weight_b"]),           6),
                    "return_p":           round(float(row["return_p"]),           6),
                    "return_b":           round(float(row["return_b"]),           6),
                    "allocation_effect":  round(float(row["allocation_effect"]),  6),
                    "selection_effect":   round(float(row["selection_effect"]),   6),
                    "interaction_effect": round(float(row["interaction_effect"]), 6),
                    "total_attribution":  round(float(row["total_attribution"]),  6),
                }
                for row in merged.to_dict('records')
            }

            return {
                "Portfolio Return": r_p,
                "Benchmark Return": r_b,
                "Active Return": active_return,
                "Allocation Effect": total_alloc,
                "Selection Effect": total_select,
                "Interaction Effect": total_inter,
                "Attribution Sum": sum_attribution,
                "Sector Details": sector_attribution
            }

        except Exception as e:
            telemetry.error(json.dumps({
                "event": "brinson_attribution_failed",
                "error": str(e)
            }))
            return {
                "Portfolio Return": 0.0,
                "Benchmark Return": 0.0,
                "Active Return": 0.0,
                "Allocation Effect": 0.0,
                "Selection Effect": 0.0,
                "Interaction Effect": 0.0,
                "Attribution Sum": 0.0,
                "Sector Details": {}
            }

    @staticmethod
    def _portfolio_heat_components(
        positions_df: pd.DataFrame, account_equity: Optional[float] = None,
    ) -> Dict[str, Any]:
        """The pieces of Portfolio Heat, split by what could be measured.

        Shared by ``calculate_portfolio_heat`` (which reports heat only when
        the WHOLE book is measured) and ``evaluate_portfolio``'s heat-limit
        halt (which must still act on a partly measured book). Keys:

        * ``status``: ``"ok"`` | ``"no_columns"`` | ``"error"``;
        * ``equity``: finite equity > 0, else NaN;
        * ``n_held``: rows with a finite, non-zero ``position_size``;
        * ``n_unknown_size``: rows whose ``position_size`` is NaN (holdings
          or the position's price unknown -- exposure cannot be bounded);
        * ``n_rows``: all rows;
        * ``measured_risk``: Σ|size| x stop over held rows WITH a stop;
        * ``n_unknown_stop``: held rows with a known size but NaN stop;
        * ``unknown_stop_exposure``: Σ|size| over those rows -- the
          worst-case (whole-position) loss they could add;
        * ``measured_mask``: held rows with both size and stop measured.
        """
        out: Dict[str, Any] = {
            "status": "error", "equity": float('nan'), "n_rows": 0, "n_held": 0,
            "n_unknown_size": 0, "measured_risk": float('nan'), "n_unknown_stop": 0,
            "unknown_stop_exposure": float('nan'), "measured_mask": None,
        }
        try:
            if 'position_size' not in positions_df.columns or 'stop_loss_pct' not in positions_df.columns:
                out["status"] = "no_columns"
                return out
            sizes = pd.to_numeric(positions_df['position_size'], errors='coerce').astype(float)
            stops = pd.to_numeric(positions_df['stop_loss_pct'], errors='coerce').astype(float)
            unknown_size = sizes.isna()
            held = (~unknown_size) & (sizes.abs() > 0)
            stop_known = stops.notna()
            measured = held & stop_known
            unknown_stop = held & ~stop_known
            try:
                equity = float(account_equity) if account_equity is not None else float('nan')
            except (TypeError, ValueError):
                equity = float('nan')
            out.update({
                "status": "ok",
                "equity": equity if (math.isfinite(equity) and equity > 0) else float('nan'),
                "n_rows": int(len(sizes)),
                "n_held": int(held.sum()),
                "n_unknown_size": int(unknown_size.sum()),
                "measured_risk": float((sizes[measured].abs() * stops[measured]).sum()),
                "n_unknown_stop": int(unknown_stop.sum()),
                "unknown_stop_exposure": float(sizes[unknown_stop].abs().sum()),
                "measured_mask": measured,
            })
            return out
        except Exception as e:  # noqa: BLE001 - CONSTRAINT #6: degrade, never raise
            logger.error(f"Error splitting portfolio heat components: {e}")
            out["status"] = "error"
            return out

    def calculate_portfolio_heat(
        self, positions_df: pd.DataFrame, account_equity: Optional[float] = None,
    ) -> float:
        """
        Calculates total open risk ("Portfolio Heat") across all positions.
        Used to trigger the dynamic execution halt.

        ``heat = Σ(|position_size| × stop_loss_pct) / account_equity`` over
        the rows that hold a position (``position_size != 0``) -- the open
        risk of the book actually held as a fraction of ACCOUNT EQUITY, the
        unit ``MAX_PORTFOLIO_HEAT`` is defined in (the order-time
        ``execution/risk_gate.py::portfolio_heat_check`` divides by
        ``account.equity`` too). Until 2026-11 the denominator was
        ``Σ|position_size|``, which made heat the value-weighted average VaR
        of the held names: one $2k position at 7% VaR in a $100k account read
        as 7% (halting every BUY against a 6% limit) instead of
        $140 / $100,000 = 0.14%.

        * ``account_equity`` unknown (None), non-finite or <= 0 with any
          position held -> NaN (the denominator is unmeasured);
        * a missing ``position_size``/``stop_loss_pct`` column -> NaN;
        * any NaN ``position_size`` -> NaN: the holdings (or a held position's
          price) are unknown, so the book cannot be measured. The caller sizes
          rows from real holdings and writes NaN when it cannot read them
          (``pipeline/production_steps.py::_apply_real_position_sizes``);
        * no held position (every ``position_size`` is 0) -> 0.0, a measured
          "no open risk";
        * a held position with no stop measure (NaN ``stop_loss_pct``) -> NaN
          (its risk cannot be counted; dropping it from the sum while keeping
          it in the denominator used to understate heat).

        NaN here means "the FULL heat is not measured"; it does not switch
        the heat-limit halt off -- ``evaluate_portfolio`` still halts on the
        measured part and a worst-case bound for the rest (see there).

        A row that holds nothing contributes nothing, whatever its stop. Before
        2026-11 every universe row was given a fabricated $10,000 position, so
        "heat" was the universe-average VaR, not the portfolio's (plan
        ``.claude/scoring_parity_and_input_defaults_implementation_plan.md``
        Phase 2 item 5).
        """
        try:
            c = self._portfolio_heat_components(positions_df, account_equity)
            if c["status"] != "ok" or c["n_unknown_size"] > 0:
                return float('nan')
            if c["n_held"] == 0:
                # Genuinely zero capital deployed (a watchlist-only/no-holdings
                # cycle) is a measured "no open risk", not missing data --
                # matches this same zero-positions scenario's sibling
                # BF_Allocation/BF_Selection/BF_Interaction convention (see
                # evaluate_portfolio's Brinson-Fachler skip below), unlike the
                # missing-columns/exception branches above and below, which
                # really can't compute anything and stay NaN.
                return 0.0
            if c["n_unknown_stop"] > 0:
                return float('nan')
            equity = c["equity"]
            if not math.isfinite(equity):
                # Positions are held but the account's equity is unknown:
                # heat (a fraction of equity) cannot be measured.
                return float('nan')

            # Open Risk per held position = |Position Size| * Stop Loss Penalty
            measured = c["measured_mask"]
            sizes = pd.to_numeric(positions_df['position_size'], errors='coerce').astype(float)
            stops = pd.to_numeric(positions_df['stop_loss_pct'], errors='coerce').astype(float)
            positions_df['open_risk'] = 0.0
            positions_df.loc[measured, 'open_risk'] = sizes[measured].abs() * stops[measured]

            portfolio_heat = c["measured_risk"] / equity
            return round(portfolio_heat, 4)
        except Exception as e:
            logger.error(f"Error calculating portfolio heat: {e}")
            return float('nan')

    def _heat_limit_breached(
        self, df: pd.DataFrame, portfolio_heat: float, account_equity: Optional[float],
        unmeasured_held_symbols: Optional[List[str]] = None,
    ) -> bool:
        """Whether the heat-limit halt applies this cycle.

        Full heat measured: ``heat > max_portfolio_heat``.

        Full heat NOT measured (NaN) -- the halt keeps working on what IS
        known instead of switching off (before 2026-11-19 one unmeasurable
        held position disabled it for the whole book, failing OPEN):

        * held positions with a known size but no stop measure (e.g. a newly
          listed name with NaN ``VaR 95``) are counted at their worst case,
          the whole position lost (stop = 100%). That is a bound, not an
          estimate: the halt fires when the measured risk plus that bound
          could exceed the limit -- in particular whenever the measured
          positions alone already do;
        * some rows' sizes unknown while others are measured (a held
          position whose price is missing): its exposure cannot be bounded,
          so the halt fails CLOSED -- the same call
          ``execution/risk_gate.py::portfolio_heat_check`` makes for a held
          position with no live mark;
        * a held position known to exist but outside this cycle's universe
          (``unmeasured_held_symbols``, from ``_apply_real_position_sizes``):
          its exposure cannot be bounded, so the halt fails CLOSED
          (2026-11-19, operator decision) -- checked first, whatever else is
          measured;
        * EVERY row's size unknown because the holdings could not be read,
          or equity unknown: there is nothing measured to halt on and no
          denominator. Kept as the
          documented neutral (no universe-wide halt on a ledger read error);
          new paper entries stay gated by the order-time ``PreTradeRiskGate``.

        The reported ``Portfolio_Heat`` stays NaN in every unmeasured case --
        a partial sum is logged as a lower bound, never written as the heat.
        """
        heat_measured = portfolio_heat is not None and not (
            isinstance(portfolio_heat, float) and math.isnan(portfolio_heat)
        )
        limit = self.max_portfolio_heat
        if unmeasured_held_symbols:
            logger.critical(
                f"🛑 PORTFOLIO HEAT UNBOUNDED: held position(s) "
                f"{', '.join(unmeasured_held_symbols)} are outside this cycle's "
                f"universe (no price/VaR); failing closed against the "
                f"{limit*100:.2f}% limit. Halting new trade allocations."
            )
            return True
        if heat_measured:
            if portfolio_heat > limit:
                logger.critical(
                    f"🛑 PORTFOLIO HEAT BREACH: {portfolio_heat*100:.2f}% exceeds "
                    f"{limit*100:.2f}% limit. Halting new trade allocations."
                )
                return True
            return False

        c = self._portfolio_heat_components(df, account_equity)
        equity = c["equity"]
        if c["status"] != "ok" or not math.isfinite(equity):
            logger.warning(
                "Portfolio heat unmeasured this cycle (NaN; %s); no measured book "
                "to apply the heat-limit halt to.",
                "position/stop columns missing" if c["status"] == "no_columns"
                else "account equity unknown" if c["status"] == "ok"
                else "heat inputs unreadable",
            )
            return False
        n_unknown_size = c["n_unknown_size"]
        if n_unknown_size > 0 and n_unknown_size >= c["n_rows"]:
            logger.warning(
                "Portfolio heat unmeasured this cycle (NaN): every position_size is "
                "unknown (holdings unreadable or a held symbol is outside the "
                "universe); the heat-limit halt has no measured book to act on."
            )
            return False

        lower = c["measured_risk"] / equity
        upper = (c["measured_risk"] + c["unknown_stop_exposure"]) / equity
        logger.warning(
            "Portfolio heat partly unmeasured (reported NaN): measured heat %.2f%% "
            "(lower bound) over %d measured held position(s); %d held position(s) "
            "with no stop (worst-case bound %.2f%%), %d row(s) with unknown size.",
            lower * 100, int(c["measured_mask"].sum()), c["n_unknown_stop"],
            upper * 100, n_unknown_size,
        )
        if n_unknown_size > 0:
            logger.critical(
                f"🛑 PORTFOLIO HEAT UNBOUNDED: {n_unknown_size} position(s) with unknown "
                f"size; failing closed against the {limit*100:.2f}% limit. Halting new "
                "trade allocations."
            )
            return True
        if upper > limit:
            logger.critical(
                f"🛑 PORTFOLIO HEAT BREACH (bound): measured {lower*100:.2f}% plus "
                f"worst case for {c['n_unknown_stop']} unstopped position(s) = "
                f"{upper*100:.2f}% exceeds {limit*100:.2f}% limit. Halting new trade "
                "allocations."
            )
            return True
        return False

    def evaluate_portfolio(
        self,
        df: pd.DataFrame,
        # BUG-FIX: mutable default argument `pd.DataFrame()` is created once at
        # class-definition time and shared across every call that omits the arg.
        # Any mutation of that object would persist between invocations. Use None
        # and create an empty DataFrame inside the function body instead.
        benchmark_df: Optional[pd.DataFrame] = None,
        data_provider=None,
        transactions_store: Optional["TransactionsStore"] = None,
        account_equity: Optional[float] = None,
        unmeasured_held_symbols: Optional[List[str]] = None,
        assess_portfolio_heat: bool = True,
        model_trades_only: bool = True,
    ) -> pd.DataFrame:
        """
        Main execution method mapping MAE, MFE, Portfolio Heat, and Brinson-Fachler
        metrics identically to internal DTO keys requested by config.py.

        ``assess_portfolio_heat``: False for a caller whose frame is not a book
        (``pilots/retrospective_composer.py`` evaluates ONE closed trade's
        excursion). Heat and the heat-limit halt are then skipped entirely:
        ``Portfolio_Heat`` is NaN (not measured, never 0.0), no signal is
        rewritten and no cycle-level heat warning is logged. Before 2026-11-25
        every composed trade logged "Portfolio heat unmeasured (NaN; account
        equity unknown)", which flooded the daemon log
        (``docs/known_issues/paper_heat_account_equity_unknown_2026_11.md``).
        The pipeline's call keeps the default (True).

        ``model_trades_only``: True (default) reads only MODEL outcomes from the
        trade history (``execution.model_trade_policy.filter_model_trades``), so
        a manual, caller-priced row (the MCP ``execute_paper_trade`` tool) never
        drives the displayed MAE/MFE/Edge Ratio. False only for a caller that
        injects a throwaway store holding strictly the one trade it wants
        measured (``pilots/retrospective_composer.py``).

        ``account_equity``: the equity of the account whose holdings
        ``position_size`` describes -- the Portfolio Heat denominator (see
        ``calculate_portfolio_heat``). None = unknown: heat is NaN whenever a
        position is held (0.0 when nothing is held).
        Uses transactions_store to pull actual entry prices/timestamps and fetches
        actual historical OHLC of the hold period from data_provider.

        ``transactions_store``: optional explicit injection of the
        ``TransactionsStore`` instance to read from, in place of the default
        ``TransactionsStore(readonly=True)`` construction. Exists specifically
        so a caller evaluating one isolated, already-known trade (e.g.
        ``pilots/retrospective_composer.py``'s single-trade excursion
        evaluation) can pass its own throwaway store directly, rather than
        monkeypatching the ``TransactionsStore`` symbol globally via
        ``unittest.mock.patch`` -- a real prior bug: that approach rebinds a
        PROCESS-GLOBAL module attribute for the duration of the call, which is
        not thread-safe against a concurrent request in this same FastAPI
        process (this method is reachable from a sync ``def`` endpoint,
        dispatched to Starlette's worker threadpool) and can leave the
        namespace permanently pointed at a stale mock on a non-LIFO patch
        exit. See docs/known_issues for the incident.
        """
        logger.info("Running post-trade execution analytics...")
        from transactions_store import TransactionsStore as _TransactionsStoreCls

        if benchmark_df is None:
            benchmark_df = pd.DataFrame()

        df = df.copy()

        # Ensure target columns exist in the DataFrame
        for col in ['Entry_Price', 'MAE', 'MFE', 'Edge Ratio', 'Realized Slippage']:
            if col not in df.columns:
                df[col] = np.nan

        # This function only ever reads (store.get_trade_history below) — never
        # writes — so a DATABASE-LEVEL read-only store closes the gap where a
        # future bug in this analytics path could otherwise write to `trades`,
        # for the default (no explicit store injected) case.
        store = transactions_store if transactions_store is not None else _TransactionsStoreCls(readonly=True)

        # Batch pre-fetch technical history for ALL symbols ONCE, up front, instead
        # of a per-row fetch_technical_raw([symbol]) call inside the loop below.
        # fetch_technical_raw is a batch API (list in, internally parallel); calling
        # it one symbol at a time defeats that parallelism (a latent N+1 fetch). The
        # dict-provider fast path is already fully pre-fetched, so mirror it here by
        # materializing one result dict for the live-provider path too.
        prefetched_tech: dict = {}
        if data_provider is not None and hasattr(data_provider, 'fetch_technical_raw'):
            try:
                symbols = df['Symbol'].dropna().unique().tolist()
                if symbols:
                    prefetched_tech = data_provider.fetch_technical_raw(symbols) or {}
            except Exception as e:
                logger.warning(f"Batch technical pre-fetch failed: {e}")
                prefetched_tech = {}

        # 1. Evaluate MAE / MFE / Edge Ratio / Slippage against real trade history
        eval_results = {}

        # Batch fetch trade histories -- store is always a TransactionsStore
        # (constructed directly above; never a duck-typed alternative lacking
        # this method, so no hasattr guard is needed here).
        symbols_to_fetch = df['Symbol'].dropna().unique().tolist()
        batch_histories = store.get_trade_histories_batch(symbols_to_fetch)
        from execution.trade_context import entry_slippage_by_trade
        slippage_by_trade = entry_slippage_by_trade(
            getattr(store, "engine", None),
            [t for h in batch_histories.values() if 'trade_id' in h.columns for t in h['trade_id']],
        )

        # Opt-in fallback (settings.EVAL_BROKER_TRADES_ENABLED, default False --
        # preserves today's exact NaN behavior): for a symbol with NO internal
        # transactions_store history, fall back to the operator's REAL broker
        # closed-trade history (data/broker_fills_store.py) so MAE/MFE/'Edge
        # Ratio' can be real instead of NaN. Internal history always wins when
        # present -- this dict is only ever consulted below when trade_df is
        # empty. NEVER writes transactions_store's `trades` table and never
        # reaches any position-sizing path (see data/broker_fills_store.py's
        # module docstring for why that isolation is structural). One batch
        # fetch of ALL persisted fills up front, not a per-symbol store query
        # inside the loop.
        broker_histories: Dict[str, pd.DataFrame] = {}
        # Skip this fallback entirely when the caller explicitly injected its
        # own `transactions_store` -- e.g. pilots/retrospective_composer.py's
        # isolated single-trade evaluation, which builds a throwaway
        # in-memory store containing STRICTLY the one trade being evaluated.
        # Unconditionally consulting the real, shared BrokerFillsStore here
        # would silently reach OUTSIDE that isolation guarantee: a symbol
        # genuinely absent from the isolated store would fall through to a
        # DIFFERENT, real trade's excursion data from the shared broker-fills
        # DB instead of the isolated store's own honest "no history" NaN --
        # the exact contamination class the explicit `transactions_store=`
        # injection exists to prevent (see evaluate_portfolio's own
        # docstring). This fallback is for the general/default (non-injected)
        # evaluation path only.
        if transactions_store is None:
            try:
                from settings import settings as _settings
                if getattr(_settings, "EVAL_BROKER_TRADES_ENABLED", False):
                    from data.broker_fills_store import BrokerFillsStore

                    bstore = BrokerFillsStore(readonly=True)
                    by_symbol: Dict[str, list] = {}
                    for t in bstore.closed_trades():  # newest-exit-first, unpaginated
                        by_symbol.setdefault(t.symbol, []).append(t)
                    for sym, trades in by_symbol.items():
                        latest = trades[0]  # already newest-first
                        broker_histories[sym] = pd.DataFrame([{
                            'entry_ts': latest.entry_ts,
                            'exit_ts': latest.exit_ts,
                            'entry_price': latest.entry_price,
                            'exit_price': latest.exit_price,
                            'shares': latest.quantity,
                            # reconstruct_closed_trades() only ever produces long
                            # round-trips (a short-sale excess is dropped, never
                            # fabricated as an entry -- see that function's
                            # docstring), so 'side' is always 'long' here.
                            'side': 'long',
                            'strategy': None,
                            'notes': None,
                            'conviction': np.nan,
                        }])
            except Exception as exc:  # noqa: BLE001 - dead-letter: MAE/MFE just stay NaN
                logger.warning(
                    "evaluate_portfolio: broker-trade fallback unavailable (%s) -- "
                    "MAE/MFE/Edge Ratio stay NaN for symbols with no internal history.",
                    exc,
                )
                broker_histories = {}

        for idx, row in df.to_dict('index').items():
            symbol = row['Symbol']
            # Find trade history for this symbol from the batched result. A
            # non-string/NaN Symbol (e.g. a malformed row) degrades to "no
            # history" instead of crashing this whole evaluation -- one bad
            # row must never abort the run.
            symbol_key = symbol.strip().upper() if isinstance(symbol, str) and symbol.strip() else None
            trade_df = (
                batch_histories.get(symbol_key, pd.DataFrame())
                if symbol_key is not None
                else pd.DataFrame()
            )
            # Model outcomes only (execution/model_trade_policy.py): the MCP
            # execute_paper_trade tool writes caller-priced 'Manual Trade' rows
            # into this ledger, and the latest trade of ANY strategy must not
            # drive the displayed MAE/MFE/Edge Ratio. A symbol with only
            # non-model history reads as "no history" (NaN, never a guess).
            if model_trades_only and not trade_df.empty:
                from execution.model_trade_policy import filter_model_trades
                trade_df = filter_model_trades(trade_df).copy()
            # Internal history always wins -- the broker-trade fallback is
            # consulted ONLY when there is no internal trade for this symbol.
            if trade_df.empty and symbol_key is not None and symbol_key in broker_histories:
                trade_df = broker_histories[symbol_key]

            entry_price = np.nan
            mae = np.nan
            mfe = np.nan
            edge_ratio = np.nan
            slippage = np.nan
            
            if not trade_df.empty:
                # Audit f0080: parsing one ledger row (a None entry_price, mixed-
                # timezone or unparseable stamps) must never abort the whole
                # evaluation -- and with it the heat-limit halt below. A bad row
                # leaves THAT symbol's metrics NaN (never a guess) and is logged.
                try:
                    # Get the most recent trade (open or closed)
                    # Sort by entry_ts descending
                    trade_df['entry_ts'] = pd.to_datetime(trade_df['entry_ts'])
                    trade_df = trade_df.sort_values(by='entry_ts', ascending=False)
                    latest_trade = trade_df.iloc[0]
                
                    entry_price = float(latest_trade['entry_price'])
                    # Fill against the recorded decision price, never against a
                    # later market price: that would be drift, not slippage.
                    slippage = slippage_by_trade.get(latest_trade.get('trade_id'), np.nan)
                    entry_ts = latest_trade['entry_ts']
                    exit_ts = latest_trade['exit_ts']
                    if pd.isna(exit_ts) or exit_ts is None:
                        from datetime import datetime, timezone
                        exit_ts = datetime.now(timezone.utc).replace(tzinfo=None)
                    else:
                        exit_ts = pd.to_datetime(exit_ts)
                
                    # Fetch actual OHLC history from data provider to get actual High and Low of the hold period
                    if data_provider is not None:
                        try:
                            if hasattr(data_provider, 'fetch_technical_raw'):
                                # Index into the single batch pre-fetch above instead of
                                # re-fetching this symbol on its own (latent N+1).
                                history_df = prefetched_tech.get(symbol)
                            elif isinstance(data_provider, dict):
                                history_df = data_provider.get(symbol)
                            else:
                                history_df = None

                            if history_df is not None and not history_df.empty:
                                # Same alignment + slice as calculate_edge_ratio
                                # (_hold_period_bars): naive-UTC trade stamps,
                                # daily bars by New York session date entry..exit
                                # inclusive, intraday bars on exact UTC stamps.
                                hold_period = self._hold_period_bars(history_df, entry_ts, exit_ts)[0]
                                # A fill outside its (adjusted) entry bar, e.g.
                                # after a split, is not measurable here: NaN.
                                if not hold_period.empty and self._entry_unmeasurable_reason(
                                    entry_price, hold_period, entry_ts
                                ) is None:
                                    max_high = float(hold_period['High'].max())
                                    min_low = float(hold_period['Low'].min())
                                    position_type = self._normalize_trade_side(latest_trade['side'])

                                    # UNROUNDED excursions (identical to
                                    # calculate_edge_ratio); NaN for an unknown
                                    # direction -- never guessed.
                                    mae, mfe = self._excursions(
                                        entry_price, max_high, min_low, position_type
                                    )

                                    # Edge Ratio: NaN when MAE < 1e-12 or either is NaN.
                                    edge_ratio = self._edge_ratio_from(mfe, mae)
                        except Exception as e:
                            logger.warning(f"Failed to fetch actual hold period history for {symbol}: {e}")
                except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6 dead-letter this symbol
                    logger.warning(
                        "evaluate_portfolio: unusable trade row for %s (%s: %s) -- its "
                        "Entry_Price/MAE/MFE/Edge Ratio/Slippage stay NaN.",
                        symbol, type(exc).__name__, exc,
                    )
                    entry_price = mae = mfe = edge_ratio = slippage = np.nan
            
            # NOTE: a fallback used to live here that, when no TransactionsStore
            # trade existed, derived MAE/MFE from a single day's High/Low
            # (whatever 'row' happened to carry) against 'Entry_Price' — that is
            # not a genuine intra-trade excursion (it never reads the actual
            # hold-period OHLC path, and it also hardcoded position_type='long'
            # regardless of the real side). Removed as a fabrication risk
            # (CONSTRAINT #4): MAE/MFE/Edge Ratio now stay NaN, matching every
            # other "no real trade history" case, whenever a genuine trade +
            # hold-period history isn't available.

            eval_results[idx] = {
                'Entry_Price': entry_price,
                'MAE': mae,
                'MFE': mfe,
                'Edge Ratio': edge_ratio,
                'Realized Slippage': slippage
            }

        # Vectorized mapping to avoid iterrows mutation (Constraint #3)
        for col in ['Entry_Price', 'MAE', 'MFE', 'Edge Ratio', 'Realized Slippage']:
            df[col] = df.index.map(lambda idx: eval_results.get(idx, {}).get(col, np.nan))

        # 2. Evaluate Portfolio Heat against Max Thresholds
        # No position_size column = the caller did not say what is held:
        # unknown holdings -> NaN (heat NaN), never a fabricated $10,000 per
        # row. No VaR column = no stop measure -> NaN, never an invented 5%.
        if 'position_size' not in df.columns:
            df['position_size'] = np.nan
        if 'stop_loss_pct' not in df.columns:
            if 'VaR 95' in df.columns:
                df['stop_loss_pct'] = df['VaR 95'].abs()
            elif 'VaR_95' in df.columns:
                df['stop_loss_pct'] = df['VaR_95'].abs()
            else:
                df['stop_loss_pct'] = np.nan

        if not assess_portfolio_heat:
            # Not a book (see the docstring): heat is not measured here.
            df['Portfolio_Heat'] = np.nan
        else:
            portfolio_heat = self.calculate_portfolio_heat(df, account_equity=account_equity)
            # NaN (-> JSON null) when heat cannot be computed; never a fabricated 0.0.
            df['Portfolio_Heat'] = portfolio_heat

        # SYSTEMIC HALT LOGIC -- fails closed on a partly measured book; see
        # _heat_limit_breached for the exact rules (the reported heat stays
        # NaN whenever any held position is unmeasured).
        if assess_portfolio_heat and self._heat_limit_breached(
            df, portfolio_heat, account_equity,
            unmeasured_held_symbols=unmeasured_held_symbols,
        ):
            # Action_Signal_Pre_Macro (the paper ledger's pre-macro action,
            # PAPER_PIPELINE_SKIP_REGIME_GATES) gets the same halt: skipping
            # the regime vetoes on paper never skips the heat limit.
            halted = (
                df['Action Signal'].isin(["BUY", "STRONG BUY"])
                if 'Action Signal' in df.columns else pd.Series(False, index=df.index)
            )
            for _sig_col in ('Action Signal', 'Action_Signal_Pre_Macro'):
                if _sig_col in df.columns:
                    df[_sig_col] = df[_sig_col].apply(
                        lambda s: "AVOID (HEAT LIMIT)" if s in ["BUY", "STRONG BUY"] else s
                    )
            # 'Robinhood Advice' was written by evaluate_security from the
            # pre-halt BUY ("Accumulate more"): rewrite it for the halted rows
            # so it never contradicts the final AVOID (batch review 13, br005).
            if 'Robinhood Advice' in df.columns and bool(halted.any()):
                df.loc[halted, 'Robinhood Advice'] = df.loc[halted, 'Robinhood Advice'].apply(
                    _heat_halted_advice
                )

        # 3. Evaluate Brinson-Fachler Sector Attribution
        if 'sector' in df.columns and not benchmark_df.empty:
            total_position_size = df['position_size'].sum()
            if total_position_size <= 0.0:
                # Watchlist-only run (no held shares) — all position_sizes are 0.
                # Dividing by zero here would crash the entire pipeline (ZeroDivisionError).
                # Skip attribution and default to 0 rather than fabricating weights.
                logger.warning(
                    "All position_sizes are zero (watchlist-only or no holdings) — "
                    "skipping Brinson-Fachler attribution, defaulting BF columns to 0."
                )
                df['BF_Allocation'] = 0.0
                df['BF_Selection'] = 0.0
                df['BF_Interaction'] = 0.0
            else:
                port_sector_weights = (
                    df.groupby('sector')['position_size'].sum() / total_position_size
                )
                port_sector_returns = df.groupby('sector')['Relative_Strength'].mean()

                bench_weights = benchmark_df.set_index('sector')['weight']
                bench_returns = benchmark_df.set_index('sector')['return']

                bf_df = self.calculate_brinson_fachler(
                    port_sector_weights, bench_weights, port_sector_returns, bench_returns
                )

                # A row whose sector has no attribution (NaN sector) stays
                # NaN, not a fabricated 0.0 effect.
                df['BF_Allocation'] = df['sector'].map(bf_df['BF_Allocation']).round(4)
                df['BF_Selection'] = df['sector'].map(bf_df['BF_Selection']).round(4)
                df['BF_Interaction'] = df['sector'].map(bf_df['BF_Interaction']).round(4)
        else:
            # No sector column or no benchmark: attribution is unavailable,
            # not zero. NaN (-> JSON null), never an invented 0.0 effect.
            # (The zero-capital branch above is different: a measured "no
            # capital deployed" keeps its 0.0.)
            logger.info(
                "Brinson-Fachler attribution unavailable (no sector column or no "
                "sector benchmark supplied); BF_* left NaN."
            )
            df['BF_Allocation'] = np.nan
            df['BF_Selection'] = np.nan
            df['BF_Interaction'] = np.nan

        # 5. Evaluate Tail Dependency Risk (CoVaR Proxy)
        var_key = 'VaR 95' if 'VaR 95' in df.columns else 'VaR_95' if 'VaR_95' in df.columns else None
        if var_key and 'Beta' in df.columns:
            df['CoVaR Proxy'] = df.apply(
                lambda row: self.calculate_tail_dependency(row[var_key], row['Beta']), axis=1
            )
        else:
            # No VaR or Beta column: the tail-dependency proxy is unmeasured.
            # NaN (-> JSON null via the writers' finite-or-None coercion, like
            # the BF_* fields above), never a fabricated 0.0 "no tail risk".
            df['CoVaR Proxy'] = np.nan

        return df


# =============================================================================
# MODULE-LEVEL: pre-scoring Edge Ratio (realized MFE/MAE that reaches scoring)
# =============================================================================

def _scoring_symbol_key(symbol: Any) -> str:
    """Uppercase/stripped ledger symbol, ``""`` for a non-string/blank cell."""
    if not isinstance(symbol, str):
        return ""
    return symbol.strip().upper()


def _shrink_edge_ratio(ratio: float, n: int, prior_trades: int) -> float:
    """``(n * ratio + k * 1.0) / (n + k)``: the ratio pulled toward neutral 1.0
    by ``k = prior_trades`` pseudo-trades. ``k = 0`` returns ``ratio`` as is;
    NaN stays NaN (never 0.0, CONSTRAINT #4)."""
    k = max(0, int(prior_trades))
    if not math.isfinite(ratio) or n <= 0 or k == 0:
        return ratio
    return (n * ratio + k * 1.0) / (n + k)


def _symbol_scoring_edge_ratio(
    trades: pd.DataFrame,
    bars: pd.DataFrame,
    *,
    min_trades: int,
    lookback_trades: int,
    prior_trades: int = 0,
    scale_tolerance: float = 0.02,
) -> float:
    """Edge Ratio of one symbol's past closed trades (see ``scoring_edge_ratios``)."""
    nan = float("nan")
    if bars is None or bars.empty or not {"High", "Low"}.issubset(bars.columns):
        return nan
    if not isinstance(bars.index, pd.DatetimeIndex):
        bars = bars.copy()
        bars.index = pd.to_datetime(bars.index)
    if not bars.index.is_monotonic_increasing:
        bars = bars.sort_index()
    try:
        tol = float(scale_tolerance)
    except (TypeError, ValueError):
        tol = 0.0
    if not math.isfinite(tol) or tol < 0.0:
        tol = 0.0  # fail closed: the strictest check
    ee = EvaluationEngine
    daily = ee._is_daily_index(bars.index)
    if daily:
        bar_dates = ee._daily_bar_dates(bars.index)
        first_key, as_of = bar_dates.min(), bar_dates.max()
    else:
        bar_dates = None
        idx = bars.index.tz_convert(None) if bars.index.tz is not None else bars.index
        first_key, as_of = idx.min(), idx.max()

    def _key(raw: Any) -> pd.Timestamp:
        """New York session date (daily bars) or exact naive-UTC stamp (intraday)."""
        utc = ee._to_naive_utc(raw)
        return ee._exchange_date(utc, was_aware=ee._is_tz_aware(raw)) if daily else utc

    # Only trades whose exit is known at the last bar ("as of") count: a trade
    # exiting after it is invisible, and each trade's bars stop at its exit.
    known = []
    for rec in trades.to_dict("records"):
        exit_raw = rec.get("exit_ts")
        if exit_raw is None or pd.isna(exit_raw):
            continue
        exit_key = _key(exit_raw)
        if exit_key <= as_of:
            known.append((ee._to_naive_utc(exit_raw), exit_key, rec))
    known.sort(key=lambda item: item[0])

    mfes: List[float] = []
    maes: List[float] = []
    skipped = {"truncated": 0, "one_session": 0, "scale": 0, "unmeasured": 0}
    # Most recent exit first; stop once ``lookback_trades`` MEASURABLE trades are in.
    for _exit_utc, exit_key, rec in reversed(known):
        if len(mfes) >= lookback_trades:
            break
        entry_raw = rec.get("entry_ts")
        if entry_raw is None or pd.isna(entry_raw):
            skipped["unmeasured"] += 1
            continue
        entry_key = _key(entry_raw)
        # Truncated hold: the bars start after the entry, so the excursion
        # would compare the old entry price with later prices only.
        if entry_key < first_key:
            skipped["truncated"] += 1
            continue
        if daily:
            # One session on daily bars: the "excursion" is only where the
            # fill sat inside that day's range, not a hold.
            if entry_key >= exit_key:
                skipped["one_session"] += 1
                continue
            # Scale check: the raw fill must lie inside the (vendor-adjusted)
            # entry session's range, widened by the tolerance.
            day = bars[np.asarray(bar_dates == entry_key)]
            try:
                px = float(rec.get("entry_price"))
                lo = float(day["Low"].min())
                hi = float(day["High"].max())
            except (TypeError, ValueError):
                skipped["scale"] += 1
                continue
            if (day.empty or not (math.isfinite(px) and math.isfinite(lo) and math.isfinite(hi))
                    or px < lo * (1.0 - tol) or px > hi * (1.0 + tol)):
                skipped["scale"] += 1
                continue
        hold = ee._hold_period_bars(bars, entry_raw, rec.get("exit_ts"))[0]
        if hold.empty:
            skipped["unmeasured"] += 1
            continue
        mae, mfe = ee._excursions(
            rec.get("entry_price"),
            hold["High"].max(),
            hold["Low"].min(),
            ee._normalize_trade_side(rec.get("side")),
        )
        if math.isfinite(mae) and math.isfinite(mfe):
            maes.append(mae)
            mfes.append(mfe)
        else:
            skipped["unmeasured"] += 1
    if any(skipped.values()):
        logger.debug("scoring Edge Ratio: %d measurable trades, skipped %s", len(mfes), skipped)
    if len(mfes) < min_trades:
        return nan
    ratio = ee._edge_ratio_from(float(np.mean(mfes)), float(np.mean(maes)))
    return _shrink_edge_ratio(ratio, len(mfes), prior_trades)


def scoring_edge_ratios(
    closed_trades: Optional[pd.DataFrame],
    bars_by_symbol: Optional[Dict[str, pd.DataFrame]],
    *,
    min_trades: int = 10,
    lookback_trades: int = 20,
    prior_trades: int = 10,
    scale_tolerance: float = 0.02,
) -> Dict[str, float]:
    """Per-symbol Edge Ratio from PAST closed trades, for scoring.

    The value ``signals/edge_garch.py`` and the MetaLabeler score with, on
    both the paper pipeline (``StrategyEvalStep``) and the advisory/live-queue
    path (``engine.advisory.evaluate`` via ``context_extras``). Different from
    ``evaluate_portfolio``'s display column (the latest trade, open or closed).
    The keyword defaults mirror the settings defaults
    (``EDGE_RATIO_SCORING_MIN_TRADES`` / ``_LOOKBACK_TRADES`` /
    ``_PRIOR_TRADES``, ``EDGE_RATIO_SCALE_TOLERANCE``). Production calls go
    through ``pipeline.advisory_inputs.build_scoring_edge_ratio_map``, which
    passes the settings and keeps model trades only
    (``execution.model_trade_policy.filter_model_trades``); this function does
    not filter by strategy.

    * ``closed_trades``: ``TransactionsStore.closed_trades_df()`` (columns
      ``symbol``, ``side``, ``entry_ts``, ``entry_price``, ``exit_ts``).
    * ``bars_by_symbol``: the cycle's OHLC bars per symbol. The result is
      keyed by these keys.
    * Lookahead-free: a symbol's "as of" is its last bar. Only trades whose
      exit is at or before it count (by New York session date for daily
      bars, exact UTC stamp for intraday bars), and each trade is measured on
      bars from its entry through its exit only (``_hold_period_bars``), so
      no later bar or later trade is ever read.
    * Unmeasurable trades are skipped and never count toward the minimum:

      - **truncated hold** -- the entry predates the symbol's first bar (New
        York session date on daily bars, exact stamp on intraday bars). The
        bars would start mid-hold and the excursion would compare an old
        entry price with later prices only (e.g. a $150 entry 13 months ago
        against bars starting near $185: huge MFE, MAE 0).
      - **one-session hold on daily bars** -- entry and exit in the same New
        York session: the excursion would only be the fill's position inside
        that day's range. Holds of 2+ sessions, and any hold measured on
        intraday bars, are kept.
      - **scale mismatch on daily bars** -- the vendor adjusts bars for
        splits and dividends in place, but ``entry_price`` is the raw fill. A
        trade whose entry price is outside the entry session's
        ``[Low * (1 - scale_tolerance), High * (1 + scale_tolerance)]`` (or
        whose entry session has no bar) is skipped. A same-scale
        regular-hours fill is always inside its day's range, so this catches
        splits and large re-adjustments. Honest limitation: a small dividend
        re-adjustment that stays inside the tolerance is NOT detected, and
        biases that trade's excursions by the size of the adjustment.
        Intraday bars get no scale check.
      - an unknown side, a missing entry, or no bars in the hold window.
    * Aggregate: ``mean(MFE) / mean(MAE)`` over the most recent
      ``lookback_trades`` measurable trades (same side-aware excursion math
      as ``calculate_edge_ratio``), then shrunk toward neutral 1.0 by sample
      size before edge_garch thresholds it: ``(n * r + k * 1.0) / (n + k)``
      with ``n`` the measurable trades used and ``k = prior_trades`` (0 = no
      shrinkage). NaN -- never 0.0 (CONSTRAINT #4) -- with fewer than
      ``min_trades`` measurable trades or a mean MAE below 1e-12.
      ``lookback_trades`` is raised to ``min_trades`` when set below it.
    * A symbol with no measured value is omitted (NaN downstream). A failure
      for one symbol drops only that symbol; a bad input returns ``{}``.
    """
    out: Dict[str, float] = {}
    try:
        if not isinstance(closed_trades, pd.DataFrame) or closed_trades.empty or not bars_by_symbol:
            return out
        needed = ["symbol", "side", "entry_ts", "entry_price", "exit_ts"]
        if not set(needed).issubset(closed_trades.columns):
            return out
        min_trades = max(1, int(min_trades))
        lookback_trades = max(min_trades, int(lookback_trades))
        prior_trades = max(0, int(prior_trades))
        keys: Dict[str, str] = {}
        for key in bars_by_symbol:
            norm = _scoring_symbol_key(key)
            if norm:
                keys.setdefault(norm, key)
        trades = closed_trades[needed].copy()
        trades = trades[trades["exit_ts"].notna()]
        trades["_sym"] = trades["symbol"].map(_scoring_symbol_key)
        trades = trades[trades["_sym"].isin(list(keys))]
        for norm, group in trades.groupby("_sym", sort=True):
            key = keys[norm]
            try:
                val = _symbol_scoring_edge_ratio(
                    group, bars_by_symbol.get(key),
                    min_trades=min_trades, lookback_trades=lookback_trades,
                    prior_trades=prior_trades, scale_tolerance=scale_tolerance,
                )
            except Exception as exc:  # noqa: BLE001 - one bad symbol stays NaN
                logger.debug("scoring_edge_ratios[%s]: unavailable (%s)", key, exc)
                continue
            if math.isfinite(val):
                out[key] = float(val)
    except Exception as exc:  # noqa: BLE001 - degrade to "nothing measured"
        logger.debug("scoring_edge_ratios: unavailable (%s)", exc)
        return {}
    return out


# =============================================================================
# MODULE-LEVEL: Conviction Calibration (1.2 — "when 0.80, does it win 80%?")
# =============================================================================

_CALIBRATION_COLUMNS = [
    "bin_low", "bin_high", "bin_center",
    "conviction_mean", "win_rate", "count", "perfect_calibration",
]

def _empty_calibration_df() -> pd.DataFrame:
    dtypes = {c: (int if c == "count" else float) for c in _CALIBRATION_COLUMNS}
    return pd.DataFrame({c: pd.Series(dtype=dt) for c, dt in dtypes.items()})


def calibration_curve(
    transactions_store,
    n_bins: int = 10,
    min_trades_per_bin: int = 5,
) -> pd.DataFrame:
    """Reliability diagram: bins closed trades by conviction, computes actual win rate.

    Args:
        transactions_store: A ``TransactionsStore`` instance.
        n_bins: Number of equal-width conviction bins spanning [0, 1].
        min_trades_per_bin: Bins with fewer trades receive ``win_rate=NaN``
            (insufficient sample; never fabricated — CONSTRAINT #4).

    Returns:
        DataFrame with columns ``bin_low``, ``bin_high``, ``bin_center``,
        ``conviction_mean``, ``win_rate``, ``count``, ``perfect_calibration``.
        Empty (correct schema, zero rows) when no conviction-annotated closed
        trades exist or any read fails (dead-letter tolerant — CONSTRAINT #6).

    Win definition (side-aware, never fabricated):
        * long  — ``exit_price > entry_price``
        * short — ``exit_price < entry_price``
    """
    try:
        df = transactions_store.closed_trades_df()
    except Exception as exc:
        logger.warning("calibration_curve: failed to read closed trades: %s", exc)
        return _empty_calibration_df()

    if df.empty or "conviction" not in df.columns:
        return _empty_calibration_df()

    # Calibration measures the MODEL's conviction: keep model outcomes only
    # (execution/model_trade_policy.py). Manual / caller-priced rows written by
    # the MCP execute_paper_trade tool carry a conviction too but are not
    # evidence about the model.
    from execution.model_trade_policy import filter_model_trades
    df = filter_model_trades(df)
    if df.empty:
        return _empty_calibration_df()

    df = df.dropna(subset=["conviction", "entry_price", "exit_price"]).copy()
    if df.empty:
        return _empty_calibration_df()

    df["side"] = df["side"].fillna("long").str.lower().str.strip()
    df["win"] = (
        ((df["side"] == "long") & (df["exit_price"] > df["entry_price"]))
        | ((df["side"] == "short") & (df["exit_price"] < df["entry_price"]))
    )

    bins = np.linspace(0.0, 1.0, n_bins + 1)
    df["_bin"] = pd.cut(df["conviction"], bins=bins, include_lowest=True)

    records = []
    for interval in sorted(df["_bin"].cat.categories):
        bucket = df[df["_bin"] == interval]
        count = len(bucket)
        bin_low = float(interval.left)
        bin_high = float(interval.right)
        bin_center = (bin_low + bin_high) / 2.0
        conviction_mean = float(bucket["conviction"].mean()) if count > 0 else float("nan")
        win_rate = float(bucket["win"].mean()) if count >= min_trades_per_bin else float("nan")
        records.append({
            "bin_low": bin_low,
            "bin_high": bin_high,
            "bin_center": bin_center,
            "conviction_mean": conviction_mean,
            "win_rate": win_rate,
            "count": count,
            "perfect_calibration": bin_center,
        })

    result = pd.DataFrame(records)
    result["count"] = result["count"].astype(int)
    return result


# =============================================================================
# MODULE-LEVEL: Account Equity Curve Risk/Performance Stats
# =============================================================================

# Minimum distinct daily snapshots before Sharpe/Calmar/CAGR are meaningful
# (mirrors sizing/kelly.py's MIN_TRADES_REQUIRED module-top-constant convention
# instead of an inline magic number).
MIN_SNAPSHOTS_FOR_STATS = 20

_EQUITY_METRIC_KEYS = (
    "sharpe_ratio", "calmar_ratio", "max_drawdown",
    "max_drawdown_duration_days", "cagr", "n_snapshots",
)


def _empty_equity_metrics(n_snapshots: int = 0) -> Dict[str, float]:
    d: Dict[str, float] = {k: float("nan") for k in _EQUITY_METRIC_KEYS}
    d["n_snapshots"] = n_snapshots
    return d


def calculate_equity_curve_metrics(
    equity_df: pd.DataFrame, risk_free_rate: float = 0.0
) -> Dict[str, float]:
    """Rolling risk statistics derived from an account equity curve.

    They describe the change in ACCOUNT VALUE. The curve carries no record of
    money moved in or out, so a deposit reads as a gain and a withdrawal as a
    loss; don't present the result of a real account as investment performance.

    Args:
        equity_df: Must contain ``fetched_at`` (parseable to datetime) and
            ``total_equity`` columns — the exact shape returned by
            ``data.historical_store.HistoricalStore.account_snapshot_history()``.
            Extra columns are ignored. Multiple same-day snapshots are
            deduped to the LAST one per calendar day before computing daily
            returns (vectorized, no ``.iterrows()``).
        risk_free_rate: Annualized risk-free rate used in the Sharpe
            calculation (default 0.0).

    The Sharpe is annualized by the measured spacing (returns per year =
    ``(n - 1) / years elapsed``), not a fixed 252: account snapshots are saved
    only when a live fetch succeeds, so gaps are normal. One snapshot a week at
    252 a year more than doubled it.

    Returns:
        Dict with keys ``sharpe_ratio``, ``calmar_ratio``, ``max_drawdown``,
        ``max_drawdown_duration_days``, ``cagr``, ``n_snapshots``. Every
        value is ``NaN`` (never a fabricated ``0.0`` — CONSTRAINT #4) when
        ``equity_df`` is empty/malformed, has fewer than
        ``MIN_SNAPSHOTS_FOR_STATS`` distinct daily snapshots, or (for
        ``sharpe_ratio``/``calmar_ratio`` specifically) ``total_equity`` has
        zero variance — a flat curve makes those ratios undefined, not zero.
        ``max_drawdown``/``cagr`` are real zeros on a flat curve (the curve
        genuinely never dipped / genuinely had 0% growth), not undefined.
    """
    try:
        if (
            equity_df is None
            or equity_df.empty
            or "fetched_at" not in equity_df.columns
            or "total_equity" not in equity_df.columns
        ):
            return _empty_equity_metrics(0)

        df = equity_df.copy()
        df["fetched_at"] = pd.to_datetime(df["fetched_at"], errors="coerce")
        df = df.dropna(subset=["fetched_at", "total_equity"])
        if df.empty:
            return _empty_equity_metrics(0)

        # Dedupe multiple same-day snapshots to the LAST one per day
        # (vectorized — no row-by-row loop).
        df = df.sort_values("fetched_at")
        df["_day"] = df["fetched_at"].dt.normalize()
        df = df.drop_duplicates(subset="_day", keep="last").sort_values("fetched_at")
        df = df.reset_index(drop=True)

        n_snapshots = len(df)
        if n_snapshots < MIN_SNAPSHOTS_FOR_STATS:
            return _empty_equity_metrics(n_snapshots)

        equity = df["total_equity"].astype(float)

        # ── Sharpe ratio ─────────────────────────────────────────────────
        returns = equity.pct_change().dropna()
        # Whole days (>= 1 here: at least MIN_SNAPSHOTS_FOR_STATS distinct days),
        # so the time of day of a snapshot doesn't move the Sharpe.
        span_days = (df["_day"].iloc[-1] - df["_day"].iloc[0]).days
        returns_per_year = (n_snapshots - 1) * 365.25 / span_days
        # A degenerate (flat/no-signal) returns series is mathematically
        # constant, but pandas' two-pass std() accumulates floating-point
        # rounding noise over many rows, so it lands near (not bit-identical
        # to) 0.0 rather than exactly 0.0. An exact `== 0` check misses that,
        # and mean/std then explodes into an absurd, unbounded "Sharpe"
        # instead of the honest NaN (CONSTRAINT #4). 1e-12 mirrors the
        # degenerate-std threshold already used by legacy/risk/etf_transmission.py --
        # far above float noise (~1e-16 to 1e-20) and far below any real
        # strategy's daily-return std.
        if len(returns) < 2 or pd.isna(returns.std(ddof=1)) or returns.std(ddof=1) < 1e-12:
            sharpe_ratio = float("nan")
        else:
            sharpe_ratio = float(
                (returns.mean() - risk_free_rate / returns_per_year)
                / returns.std(ddof=1) * math.sqrt(returns_per_year)
            )

        # ── Max drawdown (negative fraction, matching processing_engine.py's
        #    rolling_max / drawdown convention) ─────────────────────────────
        rolling_max = equity.cummax()
        drawdown = (equity - rolling_max) / rolling_max
        max_drawdown = float(drawdown.min())

        # ── Max drawdown duration (calendar days), vectorized run-length
        #    encoding on the underwater mask — no Python for-loop over rows.
        underwater = drawdown < 0
        if underwater.any():
            grp = (underwater != underwater.shift()).cumsum()
            run_id = grp[underwater]
            run_spans = df.loc[underwater.values, "fetched_at"].groupby(run_id.values).agg(["min", "max"])
            run_lengths_days = (run_spans["max"] - run_spans["min"]).dt.total_seconds() / 86400.0
            max_drawdown_duration_days = float(run_lengths_days.max())
        else:
            max_drawdown_duration_days = 0.0

        # ── CAGR ─────────────────────────────────────────────────────────
        start_val = float(equity.iloc[0])
        end_val = float(equity.iloc[-1])
        days_elapsed = (df["fetched_at"].iloc[-1] - df["fetched_at"].iloc[0]).total_seconds() / 86400.0
        if days_elapsed <= 0 or start_val <= 0 or pd.isna(start_val) or pd.isna(end_val):
            cagr = float("nan")
        else:
            cagr = float((end_val / start_val) ** (365.25 / days_elapsed) - 1.0)

        # ── Calmar ratio ─────────────────────────────────────────────────
        # Same degenerate-value guard as sharpe_ratio above -- a near-zero
        # (but not exactly zero) max_drawdown would otherwise let
        # cagr / abs(max_drawdown) explode into an absurd ratio.
        #
        # NOTE ON CONVENTION: this is the textbook CAGR-based Calmar
        # (compounded CAGR / abs(max_drawdown)). validation/harness.py's
        # Calmar computation instead uses ARITHMETIC-MEAN annualization
        # (mean(returns) * freq / max_dd, for consistency with that file's
        # own Sharpe/Sortino convention) -- the two are NOT directly
        # comparable for the same underlying returns series, since arithmetic-
        # mean and compounded-CAGR annualization diverge for any non-trivial
        # (especially volatile) return series.
        if pd.isna(cagr) or abs(max_drawdown) < 1e-12 or pd.isna(max_drawdown):
            calmar_ratio = float("nan")
        else:
            calmar_ratio = float(cagr / abs(max_drawdown))

        return {
            "sharpe_ratio": sharpe_ratio,
            "calmar_ratio": calmar_ratio,
            "max_drawdown": max_drawdown,
            "max_drawdown_duration_days": max_drawdown_duration_days,
            "cagr": cagr,
            "n_snapshots": n_snapshots,
        }

    except Exception as exc:
        telemetry.warning(f"calculate_equity_curve_metrics failed: {exc}")
        try:
            fallback_n = int(len(equity_df)) if equity_df is not None else 0
        except Exception:
            fallback_n = 0
        return _empty_equity_metrics(fallback_n)


# =============================================================================
# MODULE-LEVEL: Recommendation Tracking Report (4.1 — model vs. operator)
# =============================================================================

_DEFAULT_DECISION_LOG_PATH = Path("output/decision_log.jsonl")

# Sentinel returned when no data is available (CONSTRAINT #4 — never fabricate).
_TRACKING_EMPTY: Dict[str, Any] = {
    "rows": [],
    "model_return_30d": float("nan"),
    "operator_return_30d": float("nan"),
    "delta": float("nan"),
    "n_signals": 0,
    "n_acted": 0,
    "n_completed": 0,
    "n_with_exit": 0,
    "horizon_days": 30,
}


def _price_at_or_before(bars: pd.DataFrame, target: datetime) -> float:
    """Return the Close price at or before *target*; NaN when no bars available."""
    if bars is None or bars.empty:
        return float("nan")
    ts = pd.Timestamp(target).normalize()

    # Fast path: O(log N) binary search on sorted index
    if bars.index.is_monotonic_increasing:
        idx = bars.index.searchsorted(ts, side='right') - 1
        if idx < 0:
            return float("nan")
        return float(bars["Close"].iloc[idx])

    # Fallback for a non-ascending index (descending, shuffled): filter, then
    # sort by time. ``.iloc[-1]`` on the unsorted subset is the last row in ROW
    # order, which on a descending index is the OLDEST bar at/before the target.
    # A stable sort keeps duplicate timestamps in row order, matching the
    # fast path (searchsorted side='right' picks the last duplicate).
    subset = bars.loc[bars.index <= ts]
    if subset.empty:
        return float("nan")
    subset = subset.sort_index(kind="stable")
    return float(subset["Close"].iloc[-1])


def recommendation_tracking_report(
    log_path: Optional[Path] = None,
    transactions_store=None,
    horizon_days: int = 30,
    *,
    historical_store=None,
    _today=None,
) -> Dict[str, Any]:
    """Join the 1.3 decision log to 1.2 calibration data for recommendation tracking.

    For every BUY / STRONG BUY signal logged in ``output/decision_log.jsonl``:

    * **Model return** — paper-equivalent return at ``horizon_days``, conviction-
      weighted, computed from ``HistoricalStore.get_bars()`` closing prices.
    * **Actual return** — return from the linked ``TransactionsStore`` trade
      (``action_taken="acted"`` entries only).

    Insight rendered:
    "If you'd taken every BUY at the published conviction-weighted size and held
    for 30 days: model return = X%; actual closed-trade decisions returned Y%;
    judgment edge = Δ%."

    Parameters
    ----------
    log_path:
        Path to ``output/decision_log.jsonl``.  Defaults to that path.
    transactions_store:
        A ``TransactionsStore`` instance.  When supplied, "acted" entries are
        enriched with actual entry/exit prices via ``trade_id``.
    horizon_days:
        Calendar-day look-forward window for the model paper return.
    historical_store:
        Injected ``HistoricalStore`` for tests.  Real code creates one lazily.
    _today:
        Injectable ``datetime.date`` (for tests).

    Returns
    -------
    dict with keys
        rows                — ``list[dict]`` per-signal comparison
        model_return_30d    — conviction-weighted model return (completed signals)
        operator_return_30d — simple mean actual return (acted, closed or marked)
        delta               — operator_return_30d − model_return_30d
        n_signals           — total BUY signals in log
        n_acted             — signals where action_taken == "acted"
        n_completed         — model signals where horizon has elapsed
        n_with_exit         — acted signals with an actual return: a closed trade,
                              or an open one marked at the latest close (its row has
                              ``trade_open`` True)
        horizon_days        — the horizon used
    """
    from datetime import date

    if log_path is None:
        log_path = _DEFAULT_DECISION_LOG_PATH

    result: Dict[str, Any] = {**_TRACKING_EMPTY, "horizon_days": horizon_days}

    # --- Read decision log (lazy import to avoid circular dependency) -----------
    try:
        from shared.decision_log import read_decisions
        entries = read_decisions(log_path)
    except Exception as exc:
        logger.warning("recommendation_tracking_report: cannot read decision log: %s", exc)
        return result

    # Filter for BUY-type signals (covers "BUY", "STRONG BUY", etc.)
    buy_entries = [e for e in entries if "BUY" in (e.signal_action or "").upper()]
    result["n_signals"] = len(buy_entries)
    if not buy_entries:
        return result

    today = _today or date.today()

    # --- Lazy-import HistoricalStore ------------------------------------------
    if historical_store is None:
        try:
            from data.historical_store import HistoricalStore
            # NOT readonly: get_bars() is a write-through cache (it tops up
            # stale/missing ranges by fetching live and persisting the delta).
            # A read-only store doesn't crash here — the write is blocked and
            # get_bars() falls back to a live-only fetch — but it silently
            # defeats the whole point of the cache (every call would live-fetch
            # instead of reading it), which is a real regression, not a safe
            # hardening. Only genuinely read-only methods (latest_account_
            # snapshot, account_snapshot_history) belong on a readonly instance.
            historical_store = HistoricalStore()
        except Exception as exc:
            logger.warning("recommendation_tracking_report: HistoricalStore unavailable: %s", exc)
            historical_store = None

    # Per-symbol bar cache (avoid redundant fetches)
    _bars_cache: Dict[str, pd.DataFrame] = {}

    # Batched prewarm (F6, docs/module_efficiency_redundancy_audit.md): the
    # loop below used to be the ONLY thing that populated _bars_cache — a
    # strictly serial historical_store.get_bars() call the first time each
    # distinct symbol was seen. Prewarming with ONE bounded-concurrency
    # get_bars_bulk() call over every distinct symbol across buy_entries
    # turns that into a single batched fetch for the common case (a symbol
    # get_bars_bulk() couldn't resolve is simply absent from its result —
    # never raises, CONSTRAINT #6 — so _get_bars() below still lazily
    # retries that one symbol individually on first access, preserving the
    # exact prior per-symbol degrade-to-empty-DataFrame outcome).
    if historical_store is not None:
        distinct_symbols: set = set()
        for e in buy_entries:
            try:
                distinct_symbols.add(e.symbol.upper())
            except Exception:
                continue
        if distinct_symbols:
            try:
                # 756 days ≈ 3 years — same lookback _get_bars() itself uses.
                _bars_cache.update(
                    historical_store.get_bars_bulk(list(distinct_symbols), lookback_days=756)
                )
            except Exception as exc:
                logger.warning(
                    "recommendation_tracking_report: get_bars_bulk prewarm failed: %s", exc
                )

    def _get_bars(sym: str) -> pd.DataFrame:
        if sym not in _bars_cache:
            if historical_store is None:
                _bars_cache[sym] = pd.DataFrame()
            else:
                try:
                    # 756 days ≈ 3 years — covers signals logged up to 2 years ago
                    _bars_cache[sym] = historical_store.get_bars(sym, lookback_days=756)
                except Exception:
                    _bars_cache[sym] = pd.DataFrame()
        return _bars_cache[sym]

    # Per-trade cache keyed by (symbol_upper, trade_id)
    _trade_cache: Dict[tuple, Optional[dict]] = {}

    def _get_trade(sym: str, trade_id: int) -> Optional[dict]:
        key = (sym.upper(), int(trade_id))
        if key not in _trade_cache:
            if transactions_store is None:
                _trade_cache[key] = None
            else:
                try:
                    th = transactions_store.get_trade_history(sym.upper())
                    if th.empty or int(trade_id) not in th["trade_id"].values:
                        _trade_cache[key] = None
                    else:
                        _trade_cache[key] = th[th["trade_id"] == int(trade_id)].iloc[0].to_dict()
                except Exception:
                    _trade_cache[key] = None
        return _trade_cache[key]

    rows: List[dict] = []
    n_acted = 0
    n_completed = 0
    n_with_exit = 0
    model_weighted: List[tuple] = []   # (conviction, model_return) for completed signals
    actual_returns: List[float] = []   # actual return for acted + closed trades

    for entry in buy_entries:
        try:
            sym = entry.symbol.upper()
            conviction = entry.conviction if entry.conviction is not None else 1.0

            # Parse signal timestamp (prefer signal_ts; fall back to operator timestamp)
            raw_ts = entry.signal_ts or entry.timestamp
            signal_dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00")).replace(tzinfo=None)
            signal_date = signal_dt.date()

            exit_date = signal_date + timedelta(days=horizon_days)
            completed = exit_date <= today

            # --- Model (paper-equivalent) prices --------------------------------
            bars = _get_bars(sym)
            model_entry = _price_at_or_before(bars, signal_dt)
            model_exit = float("nan")
            model_return = float("nan")

            if completed and not math.isnan(model_entry):
                exit_dt = datetime.combine(exit_date, datetime.min.time())
                model_exit = _price_at_or_before(bars, exit_dt)
                if not math.isnan(model_exit) and model_entry > 0:
                    model_return = (model_exit - model_entry) / model_entry

            # --- Actual prices (acted entries only) ------------------------------
            actual_entry = float("nan")
            actual_exit = float("nan")
            actual_return = float("nan")
            trade_open = False
            days_held: Optional[int] = None
            trade_id = entry.trade_id

            if entry.action_taken == "acted":
                n_acted += 1
                if trade_id is not None:
                    trade = _get_trade(sym, trade_id)
                    if trade is not None:
                        ep = trade.get("entry_price")
                        xp = trade.get("exit_price")
                        entry_ts_raw = trade.get("entry_ts")
                        exit_ts_raw = trade.get("exit_ts")

                        if ep is not None and not math.isnan(float(ep)):
                            actual_entry = float(ep)

                        if xp is not None and not math.isnan(float(xp)):
                            actual_exit = float(xp)
                        elif not bars.empty:
                            # Trade still open — use latest bar close as surrogate exit
                            actual_exit = float(bars["Close"].iloc[-1])
                            trade_open = True

                        if (
                            not math.isnan(actual_entry)
                            and not math.isnan(actual_exit)
                            and actual_entry > 0
                        ):
                            actual_return = (actual_exit - actual_entry) / actual_entry
                            if str(trade.get("side") or "").strip().lower() == "short":
                                actual_return = -actual_return
                            n_with_exit += 1
                            actual_returns.append(actual_return)

                        if entry_ts_raw is not None and exit_ts_raw is not None:
                            try:
                                et = pd.to_datetime(entry_ts_raw).tz_localize(None)
                                xt = pd.to_datetime(exit_ts_raw).tz_localize(None)
                                days_held = (xt - et).days
                            except Exception:
                                pass

            if completed:
                n_completed += 1
                if not math.isnan(model_return):
                    model_weighted.append((conviction, model_return))

            rows.append({
                "symbol": sym,
                "signal_ts": raw_ts,
                "signal_action": entry.signal_action,
                "conviction": conviction,
                "action_taken": entry.action_taken,
                "model_entry_price": model_entry,
                "model_exit_price": model_exit,
                "model_return": model_return,
                "actual_entry_price": actual_entry,
                "actual_exit_price": actual_exit,
                "actual_return": actual_return,
                "trade_open": trade_open,
                "days_held": days_held,
                "trade_id": trade_id,
                "completed": completed,
            })

        except Exception as exc:
            logger.debug(
                "recommendation_tracking_report: skipping entry %s: %s",
                getattr(entry, "symbol", "?"), exc,
            )

    # --- Aggregate metrics -------------------------------------------------------
    model_return_30d = float("nan")
    if model_weighted:
        total_w = sum(w for w, _ in model_weighted)
        if total_w > 0:
            model_return_30d = sum(w * r for w, r in model_weighted) / total_w

    operator_return_30d = float("nan")
    if actual_returns:
        operator_return_30d = float(np.mean(actual_returns))

    delta = float("nan")
    if not math.isnan(model_return_30d) and not math.isnan(operator_return_30d):
        delta = operator_return_30d - model_return_30d

    return {
        "rows": rows,
        "model_return_30d": model_return_30d,
        "operator_return_30d": operator_return_30d,
        "delta": delta,
        "n_signals": len(buy_entries),
        "n_acted": n_acted,
        "n_completed": n_completed,
        "n_with_exit": n_with_exit,
        "horizon_days": horizon_days,
    }


if __name__ == "__main__":
    # EXECUTABLE TEST SUITE
    test_df = pd.DataFrame({
        'Symbol': ['AAPL', 'AGNC', 'XOM'],
        'sector': ['Technology', 'Real Estate', 'Energy'],
        'Price': [148.0, 10.0, 102.0],        # Expected Arrival Price
        'Entry_Price': [150.0, 10.0, 100.0],  # Actual Fill Price
        'High': [160.0, 10.5, 105.0],
        'Low': [145.0, 9.0, 90.0],
        'position_size': [15000.0, 5000.0, 10000.0],
        'stop_loss_pct': [0.03, 0.15, 0.08],
        'VaR 95': [-0.05, -0.15, -0.08],      # Tail Risk Input
        'Beta': [1.2, 0.8, 1.1],              # Tail Risk Multiplier
        'Relative_Strength': [0.08, -0.02, 0.05]
    })

    test_benchmark = pd.DataFrame({
        'sector': ['Technology', 'Real Estate', 'Energy'],
        'weight': [0.40, 0.30, 0.30],
        'return': [0.05, 0.01, 0.03]
    })

    engine = EvaluationEngine()
    processed_df = engine.evaluate_portfolio(test_df, test_benchmark)

    # NOTE: MAE/MFE/Edge Ratio print as NaN here -- this demo passes no
    # data_provider and these three symbols have no real TransactionsStore
    # trade history, so there is no genuine intra-trade OHLC path to compute
    # them from (the single-bar 'High'/'Low' fields above are honestly no
    # longer treated as a substitute for one -- see evaluate_portfolio).
    print("\n--- EVALUATION ENGINE DIAGNOSTICS ---")
    print(processed_df[['Symbol', 'Realized Slippage', 'CoVaR Proxy', 'MAE', 'MFE', 'Portfolio_Heat', 'BF_Allocation', 'BF_Selection', 'BF_Interaction']])
