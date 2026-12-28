"""
data/market_data.py — Swappable Market-Data Layer
==================================================
Provides live quotes, intraday/daily bars, and fundamentals via a provider
abstraction that hides the concrete source (FMP vs yfinance) from all
signal, indicator, and forecasting code.

Provider selection (evaluated at ``CompositeProvider`` construction time):
  1. ``MARKET_DATA_PROVIDER`` env-var set to "fmp" → ``FMPProvider`` (never
     auto-elected by ``FMP_API_KEY`` alone — see ``FMPProvider``'s docstring)
  2. Otherwise → ``YFinanceProvider`` (zero config, ~15-min delayed, free)

The FMP chain falls back to yfinance. (Alpaca was removed 2026-09-30; its
provider and WebSocket streamers live in ``legacy/``.)

Fundamentals are Yahoo statement-derived (``YahooFundamentalsProvider``,
primary) with a raw yfinance ``.info`` fallback, or FMP-sourced when
``FUNDAMENTALS_SOURCE=fmp`` — see ``CompositeProvider.get_fundamentals``.

In-process quote cache:
  Live quotes (get_latest_quote) are cached in a plain dict keyed by symbol for
  ``MARKET_DATA_QUOTE_TTL_SECONDS`` (default 30 s).  The cache is in-process
  only — never written to disk — because quotes are intraday and must not
  survive across runs.

Bar shape contract (matches existing pipeline):
  The DataFrame returned by get_intraday_bars / get_daily_bars MUST have
  columns ``Open, High, Low, Close, Volume`` with a timezone-naive
  DatetimeIndex, matching what DataEngine.fetch_technical_raw() already
  delivers to processing_engine, forecasting_engine, and strategy_engine.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import math
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace as _dc_replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from data.bar_cleaning import drop_interior_gaps, usable_rows
from settings import settings

logger = logging.getLogger(__name__)

#: Calendar days of hourly history ``FMPProvider.get_intraday_bars(...,
#: interval="1h")`` asks for at most (FMP's intraday history is bounded, unlike
#: EOD). A caller asking fewer days gets fewer (FMP PR 4). A fixed algorithm
#: constant, not a setting; ``evaluation_engine`` treats a trade entered before
#: this window as having no hourly bars.
FMP_HOURLY_HISTORY_DAYS = 30


# ---------------------------------------------------------------------------
# Typed exceptions
# ---------------------------------------------------------------------------

class MarketDataError(Exception):
    """Raised by any provider when a network call or parse fails unrecoverably.

    The orchestrator catches this per-symbol and dead-letters the failure
    without aborting the full run (resilience constraint).
    """


class FMPQuoteUnusable(MarketDataError):
    """FMP SERVED a ``/quote`` answer that carries no usable price (an empty
    payload, or a missing / non-finite / <= 0 ``price``). Distinct from a
    failed request: asking FMP again for the same symbol seconds later returns
    the same answer, so the batch fallback does not (FMP PR 8)."""


class EmptyBarsPayload(MarketDataError):
    """FMP answered a daily-bars request with a literal empty list (``[]``):
    a definite "no data for this symbol and window", not an outage and not a
    malformed payload (a non-empty payload that does not parse raises a plain
    :class:`MarketDataError`). ``CompositeProvider``'s bars chain reads it as
    the ``no_data`` primary skip, the one cause besides a latched
    out-of-plan value whose fallback frame ``price_bars`` may store (PR 1b).
    """


class FMPQuoteFrozen(FMPQuoteUnusable):
    """FMP answered with a price from before the last completed session (a
    frozen feed, :mod:`data.quote_staleness`). Whatever replaces it must be
    current: an older substitute is no quote at all."""


class FrozenQuoteUnavailable(MarketDataError):
    """FMP is frozen on the symbol and no fallback had a current quote. Paper
    marking and Quick Trade catch this to run their own Yahoo-trade fallback."""


class QuoteBatch(dict):
    """``CompositeProvider.get_quotes_batch``'s result: symbol -> Quote, plus
    the symbols left out because FMP is frozen on them and nothing current
    replaced it (:class:`FrozenQuoteUnavailable` in the single-symbol path)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.frozen_unavailable: set = set()


# ---------------------------------------------------------------------------
# Quote dataclass
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Quote:
    """Immutable snapshot of the best bid/ask and last trade for one symbol.

    Attributes
    ----------
    symbol:
        Normalised, uppercase ticker (e.g. "AAPL").
    price:
        Last trade or mid-price fallback (USD).
    bid:
        Best bid price; ``float('nan')`` when unavailable.
    ask:
        Best ask price; ``float('nan')`` when unavailable.
    timestamp:
        UTC-aware datetime of the quote, or ``None`` when the provider gave no
        usable quote time (an FMP ``/quote`` row with no, or an unparseable,
        ``timestamp``). ``None`` means "age unknown" -- it is never replaced by
        the fetch time, which would make a quote of unknown age read as fresh
        (CONSTRAINT #4). Freshness checks must treat ``None`` as not current.
    is_stale:
        True when the quote is delayed (yfinance always), market is closed, or
        the timestamp is older than the configured TTL threshold.
    source:
        Provider name string for dashboard/Sheet attribution ("fmp",
        "yfinance").
    timestamp_unavailable_reason:
        Why ``timestamp`` is ``None`` (e.g. ``"FMP quote has no timestamp
        field"``); ``None`` whenever ``timestamp`` is set. ``is_stale`` is NOT
        forced by an unknown age: it stays the provider's delayed-feed flag.
    """

    symbol: str
    price: float
    bid: float
    ask: float
    timestamp: Optional[datetime]
    is_stale: bool
    source: str
    timestamp_unavailable_reason: Optional[str] = None
    # Wall-clock seconds (``time.time()``) at which the platform received this
    # quote from its vendor; ``None`` when the provider does not record it
    # (yfinance), which the composite cache treats as "just now". FMPProvider
    # always sets it, so the 30 s cache ages an FMP quote from its arrival,
    # however many times it is re-stored (batch review 24 br003). Not part of
    # equality.
    fetched_at: Optional[float] = field(default=None, compare=False, repr=False)
    # True when this quote was re-served from FMPProvider's quote memo (a cycle
    # reuse window, :func:`cycle_quote_reuse`) rather than fetched for this
    # call: it is not a vendor latency sample (br005). Not part of equality.
    reused: bool = field(default=False, compare=False, repr=False)
    # True when this quote stands in for a frozen FMP one. Paper marking and
    # Quick Trade then apply their own, stricter fallback rule. Not part of
    # equality.
    replaces_frozen: bool = field(default=False, compare=False, repr=False)
    # True when ``price`` is the provider's previous close because it had no last
    # price (yfinance only). Fine to display (``is_stale`` is True), never a live
    # price to decide on: the advisory uses the stored close instead. Not part of
    # equality.
    from_previous_close: bool = field(default=False, compare=False, repr=False)


# ---------------------------------------------------------------------------
# Cycle quote reuse window (operator, 2026-12-04)
# ---------------------------------------------------------------------------
# A daemon cycle asks FMP for the same symbols several minutes apart: the data
# engine's fundamentals refresh (~:09), paper position marking (~:14) and the
# advisory step (~:16). Inside a cycle those steps may reuse a usable FMP
# /quote answer up to CYCLE_QUOTE_REUSE_SECONDS old (any caller's) instead of
# a new request. The window is scoped by a context variable that only the
# pipeline runner sets (pipeline/runner.py), so everything outside a cycle --
# the Pilots screens, the live tick stream, Quick Trade, MCP tools and the
# live-execution risk check -- keeps the 30 s composite cache and asks FMP for
# a fresh quote. Paper fills never read either cache (FMPPaperBroker calls
# fmp_client.quote itself). A thread pool does not carry context variables:
# a pool started inside a cycle submits with contextvars.copy_context().run,
# or captures current_quote_reuse_seconds() and passes it on explicitly.
_CYCLE_QUOTE_REUSE: "contextvars.ContextVar[float]" = contextvars.ContextVar(
    "cycle_quote_reuse_seconds", default=0.0
)


def current_quote_reuse_seconds() -> float:
    """The reuse window in force for this context (0.0 outside a cycle)."""
    try:
        value = float(_CYCLE_QUOTE_REUSE.get())
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


@contextlib.contextmanager
def cycle_quote_reuse(seconds: Any):
    """Let quote fetches in this context reuse an FMP /quote answer up to
    ``seconds`` old. A missing, non-finite or non-positive value means no
    reuse (every quote fresh, as outside a cycle)."""
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        value = 0.0
    if not math.isfinite(value) or value < 0:
        value = 0.0
    token = _CYCLE_QUOTE_REUSE.set(value)
    try:
        yield value
    finally:
        _CYCLE_QUOTE_REUSE.reset(token)


# ---------------------------------------------------------------------------
# Abstract provider interface
# ---------------------------------------------------------------------------

class MarketDataProvider(ABC):
    """Abstract contract for all market-data backends.

    Callers import this type for type annotations; they receive a
    ``CompositeProvider`` instance at runtime and never need to know the
    concrete backend.

    Class attributes
    ~~~~~~~~~~~~~~~~
    ``SOURCE``:
        Short provenance string surfaced to the dashboard / Google Sheet and
        stamped on every ``Quote.source`` this provider emits (e.g.
        ``"fmp"``, ``"yfinance"``). ``CompositeProvider.quote_source`` reads
        it off the *selected* provider rather than hardcoding a name, so adding
        a backend can never silently mislabel its quotes as another provider's.
    ``IS_REALTIME``:
        ``False`` for any delayed or unofficial feed (the safe default —
        nothing downstream should treat a delayed price as real-time). Only a
        genuine real-time feed sets this ``True``.

    Both are read via ``getattr(..., default)`` at the call sites so a
    duck-typed provider (e.g. ``YahooFundamentalsProvider``, which is not an
    ABC subclass) never breaks the accessor.
    """

    SOURCE: str = "unknown"
    IS_REALTIME: bool = False

    @abstractmethod
    def get_latest_quote(self, symbol: str) -> Quote:
        """Return the most recent best bid/ask/last for ``symbol``.

        Raises
        ------
        MarketDataError
            On unrecoverable network or parse failure.
        """

    @abstractmethod
    def get_intraday_bars(
        self, symbol: str, lookback_days: int = 252, interval: str = "1d"
    ) -> pd.DataFrame:
        """Return OHLCV bars for the last ``lookback_days`` trading days.

        ``interval`` selects bar resolution: ``"1d"`` (default, unchanged
        behavior) or ``"1h"`` (opt-in hourly bars, gated behind
        ``settings.EXCURSION_INTRADAY_ENABLED`` at the call sites that use
        it — see ``evaluation_engine.calculate_edge_ratio``). Concrete
        providers may raise ``MarketDataError`` for an unsupported interval;
        callers must be prepared to degrade to ``"1d"``.

        The returned DataFrame must have columns
        ``['Open', 'High', 'Low', 'Close', 'Volume']`` and a timezone-naive
        ``DatetimeIndex`` sorted ascending — the same shape that
        ``DataEngine.fetch_technical_raw()`` delivers to the processing engine
        (daily-resolution callers are unaffected by the new parameter).

        Raises
        ------
        MarketDataError
            On unrecoverable network or parse failure.
        """

    @abstractmethod
    def get_fundamentals(self, symbol: str) -> Dict[str, Any]:
        """Return a dict of fundamental metrics for ``symbol``.

        Keys mirror the yfinance ``.info`` dict used by
        ``FundamentalDataDTO.from_raw_dict()`` so the downstream DTO layer is
        unchanged.  Returns an empty dict (never raises) when the fundamentals
        source is misconfigured or unavailable.
        """

    def get_quotes_batch(self, symbols: List[str]) -> Dict[str, Quote]:
        """Return a ``{symbol: Quote}`` map for every symbol that resolved
        successfully. A symbol that fails (bad ticker, transient error) is
        simply ABSENT from the result -- never raises, matching the
        per-symbol dead-lettering every caller of this method already did by
        hand before this method existed (F6, docs/module_efficiency_redundancy_audit.md).

        Default implementation: loops over ``get_latest_quote`` one symbol
        at a time -- the exact N-HTTP-calls pattern this method exists to
        let a batching-capable provider override. Concrete providers with a
        real batch endpoint (see ``FMPProvider.get_quotes_batch``) SHOULD
        override this for a genuine efficiency win; every other provider
        (yfinance) inherits this default and is unaffected --
        deliberately NOT abstract, so no existing provider subclass breaks
        by not implementing it.
        """
        out: Dict[str, Quote] = {}
        for sym in symbols:
            try:
                out[sym.upper()] = self.get_latest_quote(sym)
            except Exception:  # noqa: BLE001 -- dead-letter per symbol, CONSTRAINT #6
                continue
        return out


# ---------------------------------------------------------------------------
# yfinance provider
# ---------------------------------------------------------------------------

def _usable_price(raw: Any) -> Optional[float]:
    """A quote price as a float, or ``None`` when it is missing, non-numeric,
    non-finite or ``<= 0``. Every unusable value takes the same path as a
    missing price. Used by both FMP quote paths and
    ``YFinanceProvider.get_latest_quote``, matching
    ``YFinanceProvider.get_latest_trade``'s ``not isfinite or <= 0`` rule
    (docs/known_issues/yfinance_quote_nan_price_cached_2026_11.md)."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        price = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(price) or price <= 0:
        return None
    return price


# The FMP-specific name, kept for existing callers.
_usable_fmp_price = _usable_price


class YFinanceProvider(MarketDataProvider):
    """Delayed quote/bar provider backed by yfinance (unofficial, ~15-min lag).

    Requires NO API keys.  ``is_stale`` is always ``True`` by design because
    yfinance data is delayed — nothing downstream should treat it as real-time.

    yfinance can return empty DataFrames or raise on rate-limit; those errors
    are caught, logged with the symbol, and re-raised as ``MarketDataError``.
    """

    SOURCE = "yfinance"
    # Delayed by design (~15 min, unofficial) — every Quote it emits also
    # carries ``is_stale=True``.
    IS_REALTIME = False

    def get_latest_quote(self, symbol: str) -> Quote:
        """Fetch last price via ``Ticker.fast_info`` (avoids the slow .info round-trip)."""
        try:
            import yfinance as yf  # type: ignore

            t = yf.Ticker(symbol)
            fi = t.fast_info

            # FastInfo's dict-style .get() only recognizes its camelCase keys
            # (e.g. "lastPrice") -- the snake_case names below are exposed
            # only as attributes. getattr(..., default) mirrors .get()'s
            # None-on-missing semantics without the camelCase trap, and
            # tolerates keys (bid/ask) FastInfo doesn't expose at all.
            # Each candidate goes through the usable-price rule on its own:
            # `last_price or previous_close` let a NaN last price (truthy)
            # shadow a valid previous close, and returned a NaN/negative price
            # as a Quote. No usable price is a MarketDataError, like every
            # other quote path, so CompositeProvider never caches it
            # (docs/known_issues/yfinance_quote_nan_price_cached_2026_11.md).
            last_price = _usable_price(getattr(fi, "last_price", None))
            from_previous_close = last_price is None
            price = (
                last_price if last_price is not None
                else _usable_price(getattr(fi, "previous_close", None))
            )
            if price is None:
                raise MarketDataError(
                    f"yfinance quote for {symbol} has no usable price "
                    f"(last_price={getattr(fi, 'last_price', None)!r}, "
                    f"previous_close={getattr(fi, 'previous_close', None)!r})"
                )
            bid = float(getattr(fi, "bid", None) or float("nan"))
            ask = float(getattr(fi, "ask", None) or float("nan"))

            ts, ts_reason = self._quote_time(t, symbol, price, from_previous_close)

            return Quote(
                symbol=symbol.upper(),
                price=price,
                bid=bid,
                ask=ask,
                timestamp=ts,
                is_stale=True,   # yfinance is always considered delayed
                source=self.SOURCE,
                timestamp_unavailable_reason=ts_reason,
                from_previous_close=from_previous_close,
            )
        except MarketDataError:
            raise
        except Exception as exc:
            logger.error("YFinanceProvider.get_latest_quote(%s) failed: %s", symbol, exc)
            raise MarketDataError(f"yfinance quote fetch failed for {symbol}: {exc}") from exc

    # Relative tolerance for "this bar's close IS the previous_close": a cent
    # on a $100 stock. Only used to decide whether the newest bar dates a
    # previous_close fallback price; a mismatch leaves the age unknown.
    _PREV_CLOSE_BAR_MATCH_REL_TOL = 1e-4

    @staticmethod
    def _newest_minute_bar(ticker: Any) -> Optional[Tuple[float, pd.Timestamp]]:
        """``(close, bar_start_utc)`` of the most recent session's newest
        1-minute bar (``period="1d"``: before the open that is the previous
        session's last bar), or ``None`` when there is none or its close is
        not a positive finite number. A tz-naive index is read as UTC. One
        yfinance ``history`` call; raises whatever yfinance raises."""
        df = ticker.history(period="1d", interval="1m", auto_adjust=False)
        if not isinstance(df, pd.DataFrame) or df.empty or "Close" not in df.columns:
            return None
        close = df["Close"].dropna()
        if close.empty:
            return None
        price = float(close.iloc[-1])
        if not math.isfinite(price) or price <= 0:
            return None
        ts = pd.Timestamp(close.index[-1])
        ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
        return price, ts

    def _quote_time(
        self, ticker: Any, symbol: str, price: float, from_previous_close: bool
    ) -> Tuple[Optional[datetime], Optional[str]]:
        """The quote's real time: the newest 1-minute bar's start (UTC), or
        ``(None, reason)`` -- never the fetch time, which would make a quote
        of unknown age read as fresh (the ``Quote.timestamp`` contract).

        A ``previous_close`` fallback price is dated by the bar only when the
        bar's close is that same price; otherwise its age stays unknown.
        Costs one extra small yfinance call per quote
        (docs/known_issues/data_sweep_quotes_and_fmp_feeds_2026_11.md, O1)."""
        if not math.isfinite(price):
            return None, "yfinance gave no price, so no quote time"
        try:
            bar = self._newest_minute_bar(ticker)
        except Exception as exc:  # noqa: BLE001 - honest unknown age, never a crash
            logger.debug("YFinanceProvider: %s bar-time fetch failed: %s", symbol, exc)
            return None, f"yfinance gave no bar time ({type(exc).__name__})"
        if bar is None:
            return None, "yfinance gave no bar time"
        bar_close, bar_ts = bar
        if from_previous_close and not math.isclose(
            bar_close, price, rel_tol=self._PREV_CLOSE_BAR_MATCH_REL_TOL
        ):
            return None, (
                "price is yfinance previous_close and the newest bar is a "
                "different price, so its time is unknown"
            )
        return bar_ts.to_pydatetime(), None

    def get_latest_trade(
        self, symbol: str, *, now: Optional[datetime] = None
    ) -> Optional[Tuple[float, datetime]]:
        """Last traded price with its REAL timestamp, from today's 1-minute bars.

        This reads the newest 1-minute bar (the same helper
        ``get_latest_quote`` dates its quote with) and returns
        ``(close, bar_start_utc)`` only when that bar is from today. The bar's start time is
        used as the timestamp, which overstates the age by at most a minute
        (conservative for a freshness check). Unadjusted prices: the current
        trade, not a dividend-adjusted history.

        Returns ``None`` (never raises) when there are no bars today (market
        closed, unknown symbol, outage) or the close is not a positive number.
        "Today" is the US/Eastern calendar date of ``now`` (default: the
        current time): Yahoo's ``period="1d"`` returns the most recent
        SESSION's bars, so before the open (or on a weekend/holiday) it hands
        back the previous session's last bar. That bar's US/Eastern date is
        not today, so it returns None rather than a stale ``(price, ts)``.
        A tz-naive bar index is read as UTC.
        """
        try:
            import yfinance as yf  # type: ignore

            bar = self._newest_minute_bar(yf.Ticker(symbol))
            if bar is None:
                return None
            price, ts = bar
            now_ts = pd.Timestamp(now if now is not None else datetime.now(timezone.utc))
            now_ts = now_ts.tz_localize("UTC") if now_ts.tzinfo is None else now_ts
            bar_day_et = ts.tz_convert("America/New_York").date()
            today_et = now_ts.tz_convert("America/New_York").date()
            if bar_day_et != today_et:
                logger.info(
                    "YFinanceProvider.get_latest_trade(%s): newest 1-minute bar is from %s "
                    "(US/Eastern), not today %s -- no trade today",
                    symbol, bar_day_et, today_et,
                )
                return None
            return price, ts.to_pydatetime()
        except Exception as exc:  # noqa: BLE001 - honest None, never a crash
            logger.warning("YFinanceProvider.get_latest_trade(%s) failed: %s", symbol, exc)
            return None

    def get_intraday_bars(
        self, symbol: str, lookback_days: int = 252, interval: str = "1d"
    ) -> pd.DataFrame:
        """Fetch OHLCV bars from yfinance history.

        ``interval="1d"`` (default) is unchanged daily-bar behavior.
        ``interval="1h"`` fetches hourly bars instead — yfinance caps hourly
        history at 730 days, and the index keeps its real intraday
        timestamp rather than being normalized to midnight.
        """
        try:
            import yfinance as yf  # type: ignore

            if interval not in ("1d", "1h"):
                raise MarketDataError(
                    f"YFinanceProvider.get_intraday_bars: unsupported interval "
                    f"{interval!r} (supported: '1d', '1h')"
                )

            if interval == "1h":
                # yfinance rejects hourly requests older than ~730 days.
                period = f"{min(lookback_days, 729)}d"
            # Map lookback to yfinance period strings to avoid overfetching
            elif lookback_days <= 20:
                period = "1mo"
            elif lookback_days <= 60:
                period = "3mo"
            elif lookback_days <= 120:
                period = "6mo"
            elif lookback_days <= 240:
                period = "1y"
            elif lookback_days <= 500:
                period = "2y"
            else:
                period = "5y"

            df = yf.Ticker(symbol).history(period=period, interval=interval, auto_adjust=True)

            if df is None or df.empty:
                raise MarketDataError(f"yfinance returned empty bars for {symbol}")

            # yfinance history() already returns Open/High/Low/Close/Volume capitalised
            # but may include Dividends / Stock Splits — keep only OHLCV
            keep = [c for c in ["Open", "High", "Low", "Close", "Volume"] if c in df.columns]
            df = df[keep].copy()
            if "Volume" not in df.columns:
                df["Volume"] = 0

            # Strip timezone from index → naive. Daily bars normalize to
            # midnight (unchanged); hourly bars keep their real intraday
            # timestamp so same-day excursion is resolvable.
            if df.index.tz is not None:
                df.index = df.index.tz_localize(None)
            df.index = pd.to_datetime(df.index)
            if interval == "1d":
                df.index = df.index.normalize()
            df.sort_index(inplace=True)

            if interval != "1d":
                return df
            return drop_interior_gaps(df, symbol).tail(lookback_days)

        except MarketDataError:
            raise
        except Exception as exc:
            logger.error("YFinanceProvider.get_intraday_bars(%s) failed: %s", symbol, exc)
            raise MarketDataError(f"yfinance bars fetch failed for {symbol}: {exc}") from exc

    def get_fundamentals(self, symbol: str) -> Dict[str, Any]:
        """Fall back to yfinance .info for fundamentals when the primary source is unavailable.

        This is the secondary fundamentals path.
        Returns an empty dict on failure rather than raising.
        """
        try:
            import yfinance as yf  # type: ignore
            from data.per_share_currency import currencies_match
            from dto_models import normalize_yfinance_dividend_yield

            info = dict(yf.Ticker(symbol).info or {})
            # A foreign company's per-share values are in its home currency,
            # the price is not. Funds report no statement currency.
            if (info and info.get("quoteType") not in ("ETF", "MUTUALFUND")
                    and currencies_match(info.get("currency"), info.get("financialCurrency")) is not True):
                for key in ("trailingEps", "bookValue", "trailingPE", "priceToBook"):
                    info[key] = float("nan")
            # yfinance returns dividendYield as a PERCENT; normalise to the
            # fraction the platform uses. See the helper.
            return normalize_yfinance_dividend_yield(info)
        except Exception as exc:
            logger.warning(
                "YFinanceProvider.get_fundamentals(%s) failed: %s — returning empty dict",
                symbol, exc,
            )
            return {}


    def get_daily_bars_between(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """Daily OHLCV over ``[start, end]`` (both inclusive) from yfinance's
        ``Ticker.history(start, end, auto_adjust=True)`` -- the date-bounded
        request ``yf.download(start, end)`` used to make from feature code,
        now reached only through ``CompositeProvider.get_daily_bars_between``
        (as the FMP chain's fallback, or as primary when bars are not
        FMP-served). Same shape contract as :meth:`get_intraday_bars`.
        Raises ``MarketDataError`` on any failure or an empty window.
        """
        try:
            import yfinance as yf  # type: ignore

            df = yf.Ticker(symbol).history(
                start=start.isoformat(),
                end=(end + timedelta(days=1)).isoformat(),  # yfinance's end is exclusive
                interval="1d",
                auto_adjust=True,
            )
            if df is None or df.empty:
                raise MarketDataError(
                    f"yfinance returned no daily bars for {symbol} between {start} and {end}"
                )
            keep = [c for c in ["Open", "High", "Low", "Close", "Volume"] if c in df.columns]
            df = df[keep].copy()
            if "Volume" not in df.columns:
                df["Volume"] = 0
            if df.index.tz is not None:
                df.index = df.index.tz_localize(None)
            df.index = pd.to_datetime(df.index).normalize()
            df.sort_index(inplace=True)
            window = df[(df.index >= pd.Timestamp(start)) & (df.index <= pd.Timestamp(end))]
            if window.empty:
                raise MarketDataError(
                    f"yfinance returned no daily bars for {symbol} between {start} and {end}"
                )
            return drop_interior_gaps(window, symbol)
        except MarketDataError:
            raise
        except Exception as exc:
            logger.error("YFinanceProvider.get_daily_bars_between(%s) failed: %s", symbol, exc)
            raise MarketDataError(f"yfinance ranged bars fetch failed for {symbol}: {exc}") from exc

    def get_raw_daily_close(self, symbol: str, day: date) -> Optional[float]:
        """The session's close as traded: ``Close`` from
        ``Ticker.history(..., auto_adjust=False)``, never ``Adj Close``, so a
        later dividend cannot move it (option settlement,
        ``execution/options_shadow.py``). Yahoo still split-adjusts it. None
        when there is no bar dated ``day`` or its close is not positive and
        finite, and also when the request failed: yfinance's ``history`` hides
        most errors and returns an empty frame, so None does not prove there was
        no session. Raises ``MarketDataError`` only for what it lets through (a
        rate limit). A caller expecting a bar must report a None."""
        try:
            import yfinance as yf  # type: ignore

            df = yf.Ticker(symbol).history(
                start=day.isoformat(),
                end=(day + timedelta(days=1)).isoformat(),
                interval="1d",
                auto_adjust=False,
            )
        except Exception as exc:
            raise MarketDataError(f"yfinance raw close fetch failed for {symbol}: {exc}") from exc
        if df is None or df.empty or "Close" not in df.columns:
            return None
        for stamp, value in df["Close"].items():
            if pd.Timestamp(stamp).date() == day:
                return _usable_price(value)
        return None

    def get_dividends(self, symbol: str) -> pd.Series:
        """Split-adjusted dividend-per-share history from yfinance's
        ``Ticker.dividends``, re-indexed tz-naive and ascending (the same
        shape as ``FMPProvider.get_dividends``). An empty Series means Yahoo
        reported no dividends. Raises ``MarketDataError`` on any failure.

        Only ever reached as ``CompositeProvider.get_dividends``'s fallback
        (or as its primary when fundamentals are not FMP-sourced).
        """
        try:
            import yfinance as yf  # type: ignore

            raw = yf.Ticker(symbol).dividends
            if raw is None:
                raise MarketDataError(f"yfinance returned no dividends object for {symbol}")
            series = pd.Series(raw, dtype="float64")
            idx = pd.DatetimeIndex(series.index)
            if idx.tz is not None:
                idx = idx.tz_localize(None)
            series.index = idx.normalize()
            return series.sort_index()
        except MarketDataError:
            raise
        except Exception as exc:
            logger.warning("YFinanceProvider.get_dividends(%s) failed: %s", symbol, exc)
            raise MarketDataError(f"yfinance dividends fetch failed for {symbol}: {exc}") from exc


# ---------------------------------------------------------------------------
# Yahoo-derived statement-computed fundamentals provider
# ---------------------------------------------------------------------------

# One lock for every provider's SPY benchmark fetch: the first caller fetches
# while concurrent fundamentals threads wait and then read the cache, instead
# of each downloading SPY. After a failed fetch, the benchmark is not retried
# for this long, so one outage costs one fetch per window, not one per symbol.
_SPY_FETCH_LOCK = threading.Lock()
_SPY_RETRY_AFTER_FAILURE_SECONDS = 300.0


def _spy_cache_fresh(provider: Any, now: float) -> bool:
    return (
        provider._spy_returns_cache is not None
        and (now - provider._spy_cached_at) <= provider._SPY_CACHE_TTL_SECONDS
    )


def _spy_recently_failed(provider: Any, now: float) -> bool:
    failed_at = getattr(provider, "_spy_failed_at", None)
    return failed_at is not None and (now - failed_at) < _SPY_RETRY_AFTER_FAILURE_SECONDS


class YahooFundamentalsProvider:
    """Statement-derived fundamentals from free Yahoo Finance data.

    Fetches yfinance financial-statement frames + a cached SPY daily-return
    series (for beta) and delegates ALL math to
    ``data.yahoo_fundamentals.compute_fundamentals`` (pure, offline-testable).
    The primary fundamentals source (Finnhub was removed 2026-09). Degrades to an
    empty dict (never raises) on any failure — CONSTRAINT #6 dead-letter.

    The math module is kept strictly pure: this class is an I/O shell only. It
    performs no financial computation itself — every yfinance attribute is
    pulled inside its own try/except so one flaky frame (``.info`` in
    particular) never aborts the rest of the fetch.
    """

    SOURCE = "yahoo_computed"

    # Refetch SPY market-return series at most every ~6 h.
    _SPY_CACHE_TTL_SECONDS = 6 * 3600

    def __init__(self) -> None:
        # SPY market-return cache (shared across symbols within a run so we
        # don't refetch the benchmark once per ticker).
        self._spy_returns_cache: Optional[pd.Series] = None
        self._spy_cached_at: float = 0.0
        self._spy_failed_at: Optional[float] = None

    @property
    def source_name(self) -> str:
        return self.SOURCE

    @staticmethod
    def _beta_period() -> str:
        """Map ``BETA_LOOKBACK_DAYS`` (default 504 = ~2y) to a yfinance period."""
        try:
            days = int(settings.BETA_LOOKBACK_DAYS)
        except Exception:
            days = 504
        if days <= 30:
            return "1mo"
        if days <= 90:
            return "3mo"
        if days <= 180:
            return "6mo"
        if days <= 252:
            return "1y"
        if days <= 504:
            return "2y"
        if days <= 1260:
            return "5y"
        return "10y"

    @staticmethod
    def _tz_strip(idx: pd.Index) -> pd.Index:
        """Return a timezone-naive, date-normalised index (matches SPY/pipeline)."""
        try:
            if getattr(idx, "tz", None) is not None:
                idx = idx.tz_localize(None)
            return pd.to_datetime(idx).normalize()
        except Exception:
            return idx

    def _spy_returns(self) -> Optional[pd.Series]:
        """Fetch SPY daily returns once, cached with a ~6 h monotonic TTL.

        Returns ``None`` on any failure (``compute_fundamentals`` then emits
        ``beta = NaN``). Index is tz-stripped so it aligns with per-symbol
        returns.
        """
        if _spy_cache_fresh(self, time.monotonic()):
            return self._spy_returns_cache
        with _SPY_FETCH_LOCK:
            now = time.monotonic()
            if _spy_cache_fresh(self, now) or _spy_recently_failed(self, now):
                return self._spy_returns_cache
            try:
                import yfinance as yf  # type: ignore

                hist = yf.Ticker("SPY").history(period=self._beta_period(), auto_adjust=True)
                if hist is None or hist.empty or "Close" not in hist.columns:
                    self._spy_failed_at = now
                    return self._spy_returns_cache  # keep any prior good series
                rets = hist["Close"].pct_change().dropna()
                rets.index = self._tz_strip(rets.index)
                self._spy_returns_cache = rets
                self._spy_cached_at = now
                self._spy_failed_at = None
                return rets
            except Exception as exc:  # noqa: BLE001 — dead-letter, beta degrades to NaN
                self._spy_failed_at = now
                logger.warning(
                    "YahooFundamentalsProvider: SPY market-return fetch failed: %s — "
                    "beta will be NaN",
                    exc,
                )
                return self._spy_returns_cache

    def get_fundamentals(self, symbol: str) -> Dict[str, Any]:
        """Fetch yfinance statement frames and delegate math to
        ``compute_fundamentals``. Returns an empty dict (never raises) on any
        top-level failure.
        """
        try:
            import yfinance as yf  # type: ignore
            from data.yahoo_fundamentals import compute_fundamentals

            t = yf.Ticker(symbol)

            # --- .info is the flaky one; wrap it defensively. ------------------
            try:
                info = t.info or {}
            except Exception:
                info = {}

            # --- price + shares via fast_info (cheap, avoids .info round-trip) -
            # last_price/previous_close are attribute-only on FastInfo (its
            # .get() only recognizes camelCase keys) -- see YFinanceProvider.
            # get_latest_quote's comment for the full explanation.
            try:
                fi = t.fast_info
                price = getattr(fi, "last_price", None) or getattr(fi, "previous_close", None)
            except Exception:
                fi = None
                price = None
            try:
                shares_current = fi.get("shares") if fi is not None else None
            except Exception:
                shares_current = None
            if not shares_current:
                shares_current = info.get("sharesOutstanding")

            sector = info.get("sector", "N/A")
            company_name = info.get("shortName") or info.get("longName") or ""
            shares_diluted = info.get("sharesOutstanding") or shares_current

            # --- Statement frames — each isolated so one bad pull isn't fatal. -
            def _pull(attr: str):
                try:
                    return getattr(t, attr)
                except Exception:
                    return None

            income_stmt = _pull("income_stmt")
            income_stmt_quarterly = _pull("quarterly_income_stmt")

            # Prefer the most recent quarter for point-in-time equity.
            balance_sheet = _pull("quarterly_balance_sheet")
            if balance_sheet is None or (
                hasattr(balance_sheet, "empty") and balance_sheet.empty
            ):
                balance_sheet = _pull("balance_sheet")

            cashflow = _pull("cashflow")
            cashflow_quarterly = _pull("quarterly_cashflow")
            dividends = _pull("dividends")
            inst_holders = _pull("institutional_holders")

            # --- Per-symbol daily returns (for beta), tz-stripped. ------------
            try:
                hist = t.history(period=self._beta_period(), auto_adjust=True)
                if hist is not None and not hist.empty and "Close" in hist.columns:
                    stock_returns = hist["Close"].pct_change().dropna()
                    stock_returns.index = self._tz_strip(stock_returns.index)
                else:
                    stock_returns = None
            except Exception:
                stock_returns = None

            market_returns = self._spy_returns()

            return compute_fundamentals(
                symbol,
                price=price,
                shares_current=shares_current,
                shares_diluted=shares_diluted,
                income_stmt=income_stmt,
                income_stmt_quarterly=income_stmt_quarterly,
                balance_sheet=balance_sheet,
                cashflow=cashflow,
                cashflow_quarterly=cashflow_quarterly,
                dividends=dividends,
                inst_holders=inst_holders,
                stock_returns=stock_returns,
                market_returns=market_returns,
                sector=sector,
                company_name=company_name,
                price_currency=info.get("currency"),
                financial_currency=info.get("financialCurrency"),
            )
        except Exception as exc:  # noqa: BLE001 — dead-letter, never raise
            logger.warning(
                "YahooFundamentalsProvider.get_fundamentals(%s) failed: %s — "
                "returning empty dict",
                symbol, exc,
            )
            return {}

    def clear_spy_cache(self) -> None:
        """Evict the cached SPY market-return series (forced refresh)."""
        self._spy_returns_cache = None
        self._spy_cached_at = 0.0
        self._spy_failed_at = None


# ---------------------------------------------------------------------------
# FMP (Financial Modeling Prep) provider
# ---------------------------------------------------------------------------

def _fmp_eod_payload_to_daily_returns(payload: Any) -> Optional[pd.Series]:
    """Convert an FMP ``/historical-price-eod/{variant}`` payload (a list of
    daily OHLCV dicts) into a tz-naive, ascending daily pct-change Series.

    Field-name note (verified live, 2026-07-31, FMP MCP connector, symbol
    AAPL): the ``dividend-adjusted`` variant — the one
    ``settings.FMP_BARS_ADJUSTMENT`` and this beta computation both use —
    returns ``adjClose`` (not ``close``). ``adjClose`` is preferred when
    present so a dividend-adjusted payload is never accidentally read from an
    unadjusted field; ``close`` is accepted as a fallback for the other
    (split-only) variants. Row order is NOT assumed — the Series is always
    explicitly sorted ascending by parsed date before the pct-change, so an
    API that answers descending (as observed live) or ascending is handled
    identically. Returns ``None`` (never raises) on any structural problem,
    letting the caller keep a previously cached good series rather than
    clobbering it with junk.
    """
    try:
        if not isinstance(payload, list) or not payload:
            return None
        dates: List[Any] = []
        closes: List[Any] = []
        for row in payload:
            if not isinstance(row, dict):
                continue
            d = row.get("date")
            c = row.get("adjClose", row.get("close"))
            if d is None or c is None:
                continue
            dates.append(d)
            closes.append(c)
        if not dates:
            return None
        idx = pd.to_datetime(pd.Index(dates), errors="coerce")
        ser = pd.Series(closes, index=idx, dtype="float64")
        ser = ser[~ser.index.isna()]
        if ser.empty:
            return None
        ser = ser.sort_index()
        rets = ser.pct_change().dropna()
        return rets if not rets.empty else None
    except Exception:  # pragma: no cover - defensive
        return None


def _fmp_first_row(payload: Any) -> Optional[Dict[str, Any]]:
    """Normalise an FMP quote-shaped response (a list wrapping one dict, or
    occasionally a bare dict) to a single dict, or ``None`` when
    empty/malformed. Mirrors ``data/fmp_fundamentals.py::_first`` exactly
    (kept as a small local duplicate here rather than importing a private,
    underscore-prefixed helper across a module-ownership boundary — this one
    function is a few lines and not worth that coupling). Never raises.
    """
    try:
        if isinstance(payload, list):
            return payload[0] if payload and isinstance(payload[0], dict) else None
        if isinstance(payload, dict):
            return payload if payload else None
    except Exception:  # pragma: no cover - defensive
        return None
    return None


#: Private key stamped on a freshly fetched ratios-ttm row: the quote price it
#: was paired with (FMP PR 4), so a cached copy can be moved to a fresh price.
_QUOTE_PRICE_STAMP = "_stockpyQuotePrice"
#: ratios-ttm fields proportional to the share price (map_fundamentals'
#: trailingPE / priceToBook) and inversely proportional to it (dividendYield).
_PRICE_SCALED_RATIO_FIELDS: Tuple[str, ...] = ("priceToEarningsRatioTTM", "priceToBookRatioTTM")
_PRICE_INVERSE_RATIO_FIELDS: Tuple[str, ...] = ("dividendYieldTTM",)
#: Epoch seconds the stamped quote price was taken (with ``_QUOTE_PRICE_STAMP``): the as-of
#: instant ``data/split_basis.py`` compares with the split calendar.
_QUOTE_AT_STAMP = "_stockpyQuoteAt"
#: ratios-ttm per-share fields (``map_fundamentals`` trailing EPS, book value; the dividend
#: sibling) that are on the cached copy's share basis: dropped with the price ratios when the
#: basis is suspect and no fresh payload could be fetched.
_PER_SHARE_RATIO_FIELDS: Tuple[str, ...] = (
    "netIncomePerShareTTM", "bookValuePerShareTTM", "dividendPerShareTTM",
)


def _without_fields(payload: Any, fields: Tuple[str, ...]) -> Any:
    """``payload`` with ``fields`` removed from its first row (a copy)."""
    first = _fmp_first_row(payload)
    if first is None:
        return payload
    row = {k: v for k, v in first.items() if k not in fields}
    return [row] + list(payload[1:]) if isinstance(payload, list) else row


def _finite_or_none(value: Any) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _static_cache_on() -> bool:
    """True when FUNDAMENTALS_STATIC_TTL_SECONDS enables the static payload cache
    (the same test ``_static_payload`` applies; an invalid value means off)."""
    try:
        return int(settings.FUNDAMENTALS_STATIC_TTL_SECONDS) > 0
    except (AttributeError, TypeError, ValueError):
        return False


def _stamp_quote_price(payload: Any, quote: Any, quote_at: Optional[float] = None) -> Any:
    """``payload`` (a ratios-ttm answer) with its first row stamped with the
    quote's usable price (finite and > 0, :func:`_usable_price`) under
    ``_QUOTE_PRICE_STAMP``; unchanged when either is missing or the price is
    unusable (then it is not cached). A copy: the caller's payload is never
    mutated. Never raises."""
    try:
        first = _fmp_first_row(payload)
        q = _fmp_first_row(quote)
        price = _usable_price(q.get("price")) if q is not None else None
        if first is None or price is None:
            return payload
        row = dict(first)
        row[_QUOTE_PRICE_STAMP] = price
        # When the quote was fetched, not when it was paired: since 2026-12-04
        # the fundamentals refresh may reuse a quote up to 65 min old, and the
        # split check compares this time with ex-dates (br006).
        row[_QUOTE_AT_STAMP] = quote_at if quote_at is not None else _wall_clock()
        if isinstance(payload, list):
            return [row] + list(payload[1:])
        return row
    except Exception:  # pragma: no cover - defensive
        return payload


def parse_fmp_quote_timestamp(ts_raw: Any) -> Tuple[Optional[datetime], Optional[str]]:
    """Parse FMP's ``/quote`` ``timestamp`` field (Unix epoch seconds).

    Returns ``(utc_aware_datetime, None)`` for a usable value, else
    ``(None, reason)``: the field is missing, not a number, non-finite
    (``NaN``/``inf``) or outside the range a ``datetime`` can hold. The fetch
    time is never substituted -- a quote of unknown age must not read as fresh
    to the paper-fill stale-quote check (``execution/fmp_paper_broker.py``),
    paper marking (``pilots/price_provider.get_latest_prices``) or the
    latency tracker (CONSTRAINT #4; see
    ``docs/known_issues/fmp_quote_frozen_paper_close_rejected_2026_11_16.md``).
    A parsed value is returned as-is, whatever its age. Never raises.

    Replaces ``_fmp_quote_timestamp_to_datetime`` (removed 2026-11-21), which
    fell back to the fetch time.
    """
    if ts_raw is None:
        return None, "FMP quote has no timestamp field"
    if isinstance(ts_raw, bool):
        return None, f"FMP quote timestamp is not a number ({ts_raw!r})"
    try:
        ts_f = float(ts_raw)
    except (TypeError, ValueError):
        return None, f"FMP quote timestamp is not a number ({str(ts_raw)[:40]!r})"
    if not math.isfinite(ts_f):
        return None, f"FMP quote timestamp is not finite ({ts_f!r})"
    try:
        return datetime.fromtimestamp(ts_f, tz=timezone.utc), None
    except (OverflowError, OSError, ValueError):
        return None, f"FMP quote timestamp is out of range ({ts_f!r})"


def _fmp_bars_payload_to_df(payload: Any, missing_volume: Optional[float] = 0) -> Optional[pd.DataFrame]:
    """Reshape an FMP OHLCV payload (EOD or intraday chart — both are a list
    of per-bar dicts) into the ABC's bar-shape contract: columns exactly
    ``['Open', 'High', 'Low', 'Close', 'Volume']``. The index is left
    tz-naive but UNSORTED and UN-normalised here — callers apply their own
    interval-specific sort/normalize/truncate semantics (daily bars get
    ``.normalize()`` + ``.tail(lookback_days)``; hourly bars keep their real
    intraday timestamp). Returns ``None`` (never raises) on any structural
    problem, so the caller can raise a single, clearly-worded
    ``MarketDataError`` instead of a bespoke parse error.

    Field-name handling (EOD; per F5's live probe — see
    ``scripts/verify_fmp_bars.py``'s module docstring): the
    ``dividend-adjusted`` / ``non-split-adjusted`` variants return
    ``adjOpen``/``adjHigh``/``adjLow``/``adjClose``; the (NOT the
    recommended default) ``full`` variant returns plain
    ``open``/``high``/``low``/``close``. ``adjX`` is preferred when present,
    falling back to plain ``X``, so a payload from either variant reshapes
    correctly — this mirrors ``scripts/verify_fmp_bars.py::_extract_close``'s
    own defensive field-name handling. A row missing any of open/high/low/
    close (e.g. every row of a ``light``-variant payload, which is
    close/price-only with no OHLC breakdown at all) is skipped rather than
    filled with a fabricated value; an all-skipped payload returns ``None``,
    which the caller turns into ``MarketDataError`` rather than a silently
    empty frame. The intraday chart endpoint's field names were NOT
    live-probed (only ``/historical-price-eod``'s close field was); the same
    ``adjX``-or-``X`` fallback is applied defensively in case FMP ever serves
    an adjusted intraday variant, but the documented/expected shape there is
    plain ``open``/``high``/``low``/``close``/``volume``.

    ``Volume`` is used as-is from the ``volume`` field; a row with no volume
    field falls back to ``missing_volume`` -- ``0`` by default (matching
    ``YFinanceProvider.get_intraday_bars``'s own precedent of filling an
    entirely-missing Volume column with ``0`` rather than NaN, since a bar's
    volume is a count, not a valuation input). ``data/eod_bar_store.py`` passes
    ``missing_volume=None`` so a missing volume is stored as NULL (NaN in the
    frame), never as a fabricated 0 (CONSTRAINT #4).
    """
    try:
        if not isinstance(payload, list) or not payload:
            return None
        dates: List[Any] = []
        opens: List[Any] = []
        highs: List[Any] = []
        lows: List[Any] = []
        closes: List[Any] = []
        vols: List[Any] = []
        for row in payload:
            if not isinstance(row, dict):
                continue
            d = row.get("date")
            o = row.get("adjOpen", row.get("open"))
            h = row.get("adjHigh", row.get("high"))
            l = row.get("adjLow", row.get("low"))
            c = row.get("adjClose", row.get("close"))
            if d is None or o is None or h is None or l is None or c is None:
                continue
            v = row.get("volume")
            dates.append(d)
            opens.append(o)
            highs.append(h)
            lows.append(l)
            closes.append(c)
            vols.append(v if v is not None else missing_volume)
        if not dates:
            return None
        idx = pd.to_datetime(pd.Index(dates), errors="coerce")
        df = pd.DataFrame(
            {"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vols},
            index=idx,
        )
        df = df[~df.index.isna()]
        if df.empty:
            return None
        df = df.astype("float64")
        if df.index.tz is not None:
            df.index = df.index.tz_localize(None)
        return df
    except Exception:  # pragma: no cover - defensive
        return None


# Once-per-process latch for the FMP_BARS_ADJUSTMENT mismatch warning — mirrors
# data/fmp_client.py's own _fmp_auth_error_logged pattern (a module-level bool,
# not a class attribute, since it is about the PROCESS's configuration, not
# any one FMPProvider instance). An operator who set this once should not have
# their log flooded once per symbol per cycle.
_fmp_bars_adjustment_warned: bool = False


def _warn_once_if_fmp_bars_adjustment_mismatched(variant: str) -> None:
    """Log a WARNING exactly once per process when ``settings.FMP_BARS_ADJUSTMENT``
    is anything other than the recommended ``"dividend-adjusted"`` default.

    This is the single highest silent-corruption risk in the whole FMP
    integration (see ``scripts/verify_fmp_bars.py``'s module docstring):
    ``"light"`` and ``"full"`` are SPLIT-ONLY and do NOT match yfinance's
    ``auto_adjust=True`` (split AND dividend adjusted) convention that every
    downstream return series, indicator, GARCH fit and backtest is built
    against — and the mismatch corrupts silently, never failing loudly. This
    warning exists to make an operator's misconfiguration hard to miss rather
    than merely documented in a settings description nobody re-reads.
    """
    global _fmp_bars_adjustment_warned
    if variant != "dividend-adjusted" and not _fmp_bars_adjustment_warned:
        logger.warning(
            "FMPProvider: FMP_BARS_ADJUSTMENT=%r is NOT the recommended "
            "'dividend-adjusted' default. 'light' and 'full' are SPLIT-ONLY "
            "and do NOT match yfinance's auto_adjust=True (split+dividend) "
            "convention -- this WILL silently corrupt every return series, "
            "indicator, GARCH fit, and backtest built on these bars. Run "
            "scripts/verify_fmp_bars.py (max abs relative close diff < 1e-4 "
            "across KO/JNJ/AAPL) before trusting this setting.",
            variant,
        )
        _fmp_bars_adjustment_warned = True


def reset_fmp_bars_adjustment_warning() -> None:
    """Test-only: reset the once-per-process ``FMP_BARS_ADJUSTMENT`` mismatch
    warning latch so a test can assert the WARNING fires again."""
    global _fmp_bars_adjustment_warned
    _fmp_bars_adjustment_warned = False


# Guards the lazy creation of FMPProvider's per-instance locks for instances
# built with ``__new__`` (test fixtures). A lock, not a cache.
_FMP_LAZY_INIT_LOCK = threading.Lock()


def _et_after_bar_cutoff() -> bool:
    """True once today's daily bar is final (``historical_store``'s 16:30 ET
    cutoff), through the same clock seam as :func:`_et_today`. False when the
    clock cannot be read (the cache then refreshes at the cutoff anyway)."""
    try:
        from data import historical_store as _hs

        now = _hs._now_et()
        return (now.hour, now.minute) >= tuple(_hs._BAR_FINAL_CUTOFF_ET)
    except Exception:  # noqa: BLE001
        return False


def _et_today() -> date:
    """Today's US/Eastern date through the bars store's clock seam
    (``data.historical_store._now_et``), so FMPProvider's windows and the beta
    day cache roll over at ET midnight, not at the host's local midnight.
    Falls back to the ET wall clock if that module cannot be imported."""
    try:
        from data import historical_store as _hs

        return _hs._now_et().date()
    except Exception:  # noqa: BLE001
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("America/New_York")).date()


# Per-symbol beta for the current ET date and session state:
# ``{(SYMBOL, et_date, after_close): beta}``. A network beta leg costs a
# ~806-day EOD window (~550 rows); since FMP PR 4 a symbol with a year of
# stored closes reads ``price_bars`` instead, so the network leg is left for
# symbols the store does not hold (FMP API usage guide M3). Before the bar-finality cutoff (16:30 ET) the window ends in today's
# unfinished bar, so a beta cached then is reused only until the cutoff and
# recomputed once with the final bar (batch review 2026-12-01). Only a finite beta is cached (a NaN from an outage is
# retried); entries of earlier dates are dropped on write.
_BETA_DAY_CACHE: Dict[Tuple[str, date, bool], float] = {}
_BETA_DAY_CACHE_LOCK = threading.Lock()


def reset_beta_day_cache() -> None:
    with _BETA_DAY_CACHE_LOCK:
        _BETA_DAY_CACHE.clear()


class _QuoteFlight:
    """One in-flight ``/quote`` request that concurrent callers join."""

    __slots__ = ("done", "payload", "error", "fetched_at")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.payload: Any = None
        self.error: Optional[BaseException] = None
        self.fetched_at: Optional[float] = None


# A joiner waits at most this long for the request already in flight; past it
# the joiner pays for its own (the request client has its own timeout).
_QUOTE_FLIGHT_WAIT_SECONDS = 30.0

# Requests a per-symbol quote pass keeps in flight at once (operator, 2026-12-04).
# Each /quote takes ~0.42 s round trip (measured) while the shared FMP throttle
# spaces issuance by FMP_MIN_REQUEST_INTERVAL_SECONDS (0.25 s), so one request
# at a time left the throttle idle ~40% of the time; two keep it busy without
# ever exceeding it: the throttle, not this number, sets the request rate. Same
# requests, same symbols, same bytes; only the wall time changes.
_QUOTE_PASS_WORKERS = 2


def _quote_reuse_seconds() -> float:
    """How old a shared ``/quote`` answer a fundamentals refresh may reuse:
    ``FUNDAMENTALS_QUOTE_REUSE_SECONDS`` (default 65 min, operator 2026-12-04),
    never less than the composite quote cache's own TTL. The fundamentals quote
    only stamps price ratios (P/E, P/B, yield) and refreshes a cached market
    cap, so last cycle's marking or advisory quote is close enough, and the data
    engine stops re-asking FMP for ~45 symbols an hour."""
    try:
        ttl = max(0.0, float(settings.MARKET_DATA_QUOTE_TTL_SECONDS))
    except (AttributeError, TypeError, ValueError):
        ttl = 0.0
    try:
        wanted = float(getattr(settings, "FUNDAMENTALS_QUOTE_REUSE_SECONDS", 0.0))
    except (TypeError, ValueError):
        wanted = 0.0
    if not math.isfinite(wanted):
        wanted = 0.0
    return max(ttl, wanted)


class FMPProvider(MarketDataProvider):
    """Financial Modeling Prep (FMP) market-data provider.

    Implements the full ``MarketDataProvider`` ABC: fundamentals (wave 1),
    quotes, and daily/hourly bars (wave 2). FMP becomes selectable as
    ``MARKET_DATA_PROVIDER=fmp`` only via an EXPLICIT setting — ``FMP_API_KEY``
    alone never elects it (the same two-gate discipline as
    ``FUNDAMENTALS_SOURCE=fmp``), so an operator who adds the key to light up
    one diagnostic feed never has their quote/bars source silently change.

    Fetches every fundamentals payload via the ``data.fmp_client`` wrappers
    (each in its own try/except so one missing endpoint — e.g. an
    Ultimate-only one on the Starter plan — never blanks the rest) and
    delegates ALL math/scale conversion to
    ``data.fmp_fundamentals.map_fundamentals`` (pure, offline-testable). This
    class is an I/O shell only, matching
    ``YahooFundamentalsProvider``'s division of labor.

    Parameters
    ----------
    api_key:
        Non-empty FMP API key. Validated at construction (``RuntimeError`` on
        empty) as a fail-fast guard; the actual HTTP calls always read
        ``settings.FMP_API_KEY`` internally via ``data/fmp_client.py`` (the
        one-seam design — see that module's docstring), so this argument is
        effectively a construction-time sanity check rather than a value
        threaded through to each request.
    """

    SOURCE = "fmp"
    # IS_REALTIME is NOT a fixed class constant like yfinance's — FMP's
    # real-time-ness on the Starter plan could not be verified live (see the
    # plan's Risks section), so it is operator-controlled via
    # settings.FMP_QUOTES_REALTIME and read PER INSTANCE at construction
    # time, never frozen at import.
    IS_REALTIME: bool = False

    # Refetch SPY market-return series at most every ~6h — mirrors
    # YahooFundamentalsProvider._SPY_CACHE_TTL_SECONDS exactly, so a
    # multi-symbol cycle fetches the benchmark leg once, not once per ticker.
    _SPY_CACHE_TTL_SECONDS = 6 * 3600

    def __init__(self, api_key: str) -> None:
        if not api_key:
            raise RuntimeError("FMPProvider requires a non-empty api_key.")
        self._api_key = api_key
        from settings import settings as _settings
        self.IS_REALTIME = bool(getattr(_settings, "FMP_QUOTES_REALTIME", False))
        # (fetched_at, pd.Series) semantics via two attributes, matching
        # YahooFundamentalsProvider's cache shape exactly.
        self._spy_returns_cache: Optional[pd.Series] = None
        self._spy_cached_at: float = 0.0
        self._spy_failed_at: Optional[float] = None
        self._init_local_caches()

    # Minimum overlapping daily returns data.fmp_fundamentals.compute_beta
    # needs (its ``min_obs`` default).
    _BETA_MIN_OBS = 60
    # Stored-bar beta (FMP PR 4): the stored closes inside the network leg's
    # calendar window are used once they hold at least this many daily returns
    # (one year, the usual floor for a daily-return beta), even when the store
    # does not reach back to the window start (BARS_BACKFILL_DAYS is shorter
    # than the ~806-day window, so the old "reaches the window start" rule sent
    # every symbol to the network). Fewer stored returns: the network leg.
    _BETA_MIN_STORED_OBS = 252
    # The last stored close at most this old (calendar days; ~2 sessions over
    # a long weekend), and no hole between consecutive closes wider than a
    # Fri->Tue holiday weekend.
    _BETA_MAX_LAST_BAR_AGE_DAYS = 4
    _BETA_MAX_INTERNAL_GAP_DAYS = 5

    def _init_local_caches(self) -> None:
        """Per-instance caches: the slow-moving endpoints and the bars store.
        Lazily re-run for instances built with ``__new__`` (test fixtures)."""
        # (symbol, endpoint) -> (raw payload, wall-clock saved_at)
        self._static_cache: Dict[Tuple[str, str], Tuple[Any, float]] = {}
        self._static_lock = threading.Lock()
        # FMP PR 8: the one ``/quote`` seam. (symbol -> (raw payload, wall-clock
        # fetched_at)) of USABLE answers, and the in-flight fetch per symbol.
        self._quote_memo: Dict[str, Tuple[Any, float]] = {}
        self._quote_flights: Dict[str, "_QuoteFlight"] = {}
        self._quote_lock = threading.Lock()
        self._quote_tls = threading.local()
        # (resolved DB url, readonly HistoricalStore) for stored-bar beta.
        self._bars_store_entry: Optional[Tuple[str, Any]] = None
        self._bars_store_lock = threading.Lock()

    def _ensure_local_caches(self) -> None:
        if getattr(self, "_static_lock", None) is None:
            with _FMP_LAZY_INIT_LOCK:
                if getattr(self, "_static_lock", None) is None:
                    self._init_local_caches()

    def clear_static_cache(self) -> None:
        """Forget the in-memory slow-moving endpoint payloads."""
        self._ensure_local_caches()
        with self._static_lock:
            self._static_cache.clear()

    def _static_payload(self, symbol: str, endpoint: str, fetch_fn: Any, *,
                        refresh: bool = False) -> Any:
        """Raw payload of one slow-moving endpoint, from memory, then disk,
        then FMP. ``None`` (never cached) when FMP is unavailable. Returns
        ``(payload, from_cache)``. ``refresh`` skips the memory and disk
        reads (a cached copy known to be stale): FMP is asked, and a
        cacheable answer replaces the cached one."""
        import copy

        from data.fmp_client import FMPUnavailable

        self._ensure_local_caches()
        sym = symbol.upper()
        key = (sym, endpoint)
        try:
            base_ttl = int(settings.FUNDAMENTALS_STATIC_TTL_SECONDS)
        except (AttributeError, TypeError, ValueError):
            base_ttl = 0
        if base_ttl > 0 and endpoint == "dividends":
            # FMP PR 3: the dividend history changes at most quarterly, so it
            # has its own (weekly) TTL; FUNDAMENTALS_STATIC_TTL_SECONDS=0 still
            # turns the whole static cache off.
            try:
                base_ttl = int(settings.FMP_DIVIDENDS_STATIC_TTL_SECONDS)
            except (AttributeError, TypeError, ValueError):
                base_ttl = 0
        if base_ttl <= 0:
            # 0 (or an invalid value) disables the static cache: no memory or
            # disk read, no write -- every call fetches from FMP.
            try:
                return fetch_fn(symbol), False
            except FMPUnavailable:
                return None, False
        ttl = _jittered_ttl(sym, base_ttl)
        now = _wall_clock()
        with self._static_lock:
            entry = None if refresh else self._static_cache.get(key)
        if entry is not None:
            payload, saved_at = entry
            if 0 <= now - saved_at <= ttl:
                return copy.deepcopy(payload), True
            with self._static_lock:
                self._static_cache.pop(key, None)
        on_disk = None if refresh else _fund_static_disk_get(sym, endpoint, ttl)
        if on_disk is not None:
            payload, saved_at = on_disk
            with self._static_lock:
                self._static_cache[key] = (payload, saved_at)
            return copy.deepcopy(payload), True
        try:
            payload = fetch_fn(symbol)
        except FMPUnavailable:
            return None, False
        if self._static_payload_is_cacheable(endpoint, payload):
            with self._static_lock:
                self._static_cache[key] = (copy.deepcopy(payload), now)
            _fund_static_disk_put(sym, endpoint, payload, now)
        return payload, False

    @staticmethod
    def _static_payload_is_cacheable(endpoint: str, payload: Any) -> bool:
        """An empty /dividends list is a real answer ("no dividends"); an
        empty profile payload may be a transient vendor glitch
        and is refetched next time rather than pinned for a day."""
        if payload is None:
            return False
        if endpoint == "dividends":
            return isinstance(payload, list)
        if endpoint == "ratios_ttm":
            # Cached only with its quote-price stamp (FMP PR 4): without it a
            # cached copy's P/E, P/B and yield could not follow the price and
            # would be dropped for a day.
            first = _fmp_first_row(payload)
            return first is not None and _usable_price(first.get(_QUOTE_PRICE_STAMP)) is not None
        return bool(payload)

    @staticmethod
    def _refresh_cached_profile(profile: Any, quote: Any) -> Any:
        """A CACHED profile is up to FUNDAMENTALS_STATIC_TTL_SECONDS old, so its
        price-sensitive fields are not served as current: ``price`` is dropped
        (map_fundamentals' currentPrice fallback must not use a stale
        price), and ``marketCap`` is taken from the fresh quote when the quote
        carries a finite one. Without a fresh quote marketCap the cached
        profile's (real, up to FUNDAMENTALS_STATIC_TTL_SECONDS old) marketCap
        is kept."""
        first = _fmp_first_row(profile)
        if first is None:
            return profile
        row = dict(first)
        row.pop("price", None)
        q = _fmp_first_row(quote)
        if q is not None:
            mc = q.get("marketCap")
            try:
                mc_f = float(mc) if mc is not None else float("nan")
            except (TypeError, ValueError):
                mc_f = float("nan")
            if math.isfinite(mc_f):
                row["marketCap"] = mc_f
        return [row]

    @staticmethod
    def _refresh_cached_ratios(ratios: Any, quote: Any, check: Any = None) -> Any:
        """A CACHED ratios-ttm payload (up to FUNDAMENTALS_STATIC_TTL_SECONDS
        old) has its price-dependent ratios moved to the fresh quote price:
        P/E and P/B scale with ``fresh / stamped`` price, dividend yield with
        its inverse (the stamp is the quote price the payload was fetched
        with, :func:`_stamp_quote_price`). ``check`` is the
        :class:`data.split_basis.BasisCheck` of the caller (:meth:`_ratios_basis_check`);
        without one only the price-move bound is applied. When the check gives no
        factor (no stamp or fresh price, a move past ``RESCALE_MAX_MOVE``, a split in
        the window, an unknown calendar and a fall), those three fields are DROPPED
        (NaN downstream, CONSTRAINT #4), never served at a day-old price or an old
        share basis; on a suspect basis the per-share TTM fields
        (``_PER_SHARE_RATIO_FIELDS``) go too, as they are on the old basis. Filing-driven
        fields (margins, ...) are kept as cached."""
        from data import split_basis

        first = _fmp_first_row(ratios)
        if first is None:
            return ratios
        row = dict(first)
        stamped = _finite_or_none(row.pop(_QUOTE_PRICE_STAMP, None))
        row.pop(_QUOTE_AT_STAMP, None)
        q = _fmp_first_row(quote)
        fresh = _finite_or_none(q.get("price")) if q is not None else None
        if check is None:
            check = split_basis.price_factor(stamped, fresh)
        factor = check.factor
        for key in _PRICE_SCALED_RATIO_FIELDS:
            if key not in row:
                continue
            val = _finite_or_none(row.get(key))
            row[key] = val * factor if (val is not None and factor is not None) else None
        for key in _PRICE_INVERSE_RATIO_FIELDS:
            if key not in row:
                continue
            val = _finite_or_none(row.get(key))
            row[key] = val / factor if (val is not None and factor is not None) else None
        if check.suspect:
            for key in _PER_SHARE_RATIO_FIELDS:
                if key in row:
                    row[key] = None
        return [row]

    @staticmethod
    def _ratios_basis_check(symbol: str, ratios: Any, quote: Any) -> Any:
        """The :class:`data.split_basis.BasisCheck` for a cached ratios-ttm payload against
        the fresh quote: a reason other than ``restamped`` / ``no_price`` means the
        per-share basis may have changed and the payload must be refetched, not rescaled.
        May fetch the day's split calendar (one request per ET day). Never raises."""
        from data import split_basis

        try:
            first = _fmp_first_row(ratios)
            q = _fmp_first_row(quote)
            stamped = _usable_price(first.get(_QUOTE_PRICE_STAMP)) if first is not None else None
            fresh = _usable_price(q.get("price")) if q is not None else None
            at = _finite_or_none(first.get(_QUOTE_AT_STAMP)) if first is not None else None
            as_of = datetime.fromtimestamp(at, tz=timezone.utc) if at is not None else None
            return split_basis.check_price_basis(
                symbol, as_of, stamped, fresh,
                now_utc=datetime.fromtimestamp(_wall_clock(), tz=timezone.utc), allow_fetch=True,
            )
        except Exception:  # pragma: no cover - defensive
            return split_basis.BasisCheck(None, split_basis.NO_PRICE)

    def _quote_payload(self, symbol: str, reuse_seconds: float = 0.0) -> Any:
        """Raw ``/quote`` payload (see :meth:`_quote_payload_entry`)."""
        return self._quote_payload_entry(symbol, reuse_seconds)[0]

    def _quote_payload_entry(self, symbol: str, reuse_seconds: float = 0.0) -> Tuple[Any, float, bool]:
        """``(raw /quote payload, wall-clock time it arrived, reused)``.
        ``reused`` is True when the answer came from the memo rather than a
        request made (or joined) for this call.

        Raw ``/quote`` payload: the ONE place this provider calls FMP for a
        quote (FMP PR 8; before it ``get_fundamentals`` made its own call that
        neither read nor filled the quote caches).

        * Concurrent callers for one symbol share a single request, and a
          failure is shared too (a joiner would get the same answer); a joiner
          waits at most ``_QUOTE_FLIGHT_WAIT_SECONDS``, past it it asks FMP
          itself.
        * ``reuse_seconds > 0`` serves a USABLE answer fetched at most that
          many seconds ago (by any caller). Callers that feed the composite's
          own quote cache pass 0: that cache already holds a quote for
          ``MARKET_DATA_QUOTE_TTL_SECONDS``, and reusing an older row under it
          would age the quote past that limit. The default is therefore "never
          older than a fresh request, apart from one already in flight".
        * Only usable answers (a finite, positive price in the first row) are
          kept; a missing, empty or failed answer is never stored or served in
          place of a quote (CONSTRAINT #4).
        """
        import copy

        from data import fmp_client

        self._ensure_local_caches()
        sym = str(symbol).strip().upper()
        now = _wall_clock()
        if reuse_seconds > 0:
            with self._quote_lock:
                hit = self._quote_memo.get(sym)
            if hit is not None and 0 <= now - hit[1] <= reuse_seconds:
                return copy.deepcopy(hit[0]), hit[1], True
        with self._quote_lock:
            flight = self._quote_flights.get(sym)
            leader = flight is None
            if leader:
                flight = _QuoteFlight()
                self._quote_flights[sym] = flight
        if not leader:
            if flight.done.wait(_QUOTE_FLIGHT_WAIT_SECONDS):
                if flight.error is not None:
                    raise flight.error
                arrived = flight.fetched_at if flight.fetched_at is not None else _wall_clock()
                return copy.deepcopy(flight.payload), arrived, False
            payload = fmp_client.quote(symbol)
            return payload, _wall_clock(), False
        try:
            payload = fmp_client.quote(symbol)
            arrived = _wall_clock()
            flight.payload = payload
            flight.fetched_at = arrived
            row = _fmp_first_row(payload)
            if row is not None and _usable_fmp_price(row.get("price")) is not None:
                with self._quote_lock:
                    self._quote_memo[sym] = (copy.deepcopy(payload), arrived)
            return payload, arrived, False
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._quote_lock:
                self._quote_flights.pop(sym, None)
            flight.done.set()

    def peek_quote_payload(self, symbol: str, max_age_s: float) -> Optional[Tuple[Any, float]]:
        """``(raw /quote payload, fetched_at)`` from this provider's quote memo
        when a USABLE answer for ``symbol`` arrived at most ``max_age_s``
        seconds ago, else None.

        Read only: never makes a request, never joins an in-flight fetch,
        never stores anything, and returns a deep copy. Used by the paper lab's
        planning prelude to reuse the cycle's own /quote answers (the live
        mark fetched them a minute earlier) instead of asking FMP again; fills
        never use it."""
        import copy

        try:
            max_age = float(max_age_s)
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(max_age) and max_age > 0):
            return None
        self._ensure_local_caches()
        sym = str(symbol).strip().upper()
        with self._quote_lock:
            hit = self._quote_memo.get(sym)
        if hit is None:
            return None
        age = _wall_clock() - hit[1]
        if not (0 <= age <= max_age):
            return None
        return copy.deepcopy(hit[0]), hit[1]

    def take_unusable_quotes(self) -> set:
        """Symbols the last per-symbol quote pass of THIS thread found FMP
        answered with no usable price (see :class:`FMPQuoteUnusable`); cleared
        on read. Empty when none ran."""
        self._ensure_local_caches()
        found = getattr(self._quote_tls, "unusable", None) or set()
        self._quote_tls.unusable = set()
        return found

    def take_frozen_quotes(self) -> set:
        """Symbols the last batch pass of THIS thread found frozen
        (:class:`FMPQuoteFrozen`); cleared on read. Empty when none ran."""
        self._ensure_local_caches()
        found = getattr(self._quote_tls, "frozen", None) or set()
        self._quote_tls.frozen = set()
        return found

    @staticmethod
    def _frozen_reason(quote: "Quote") -> Optional[str]:
        """Why ``quote`` is not current, or None. Every FMP quote judged here
        is also recorded for the frozen-quote report
        (``data/frozen_quote_detector.py``, which ignores other sources), and a
        later current quote clears it. Never raises: a rule that cannot be
        applied reads as not current (CONSTRAINT #6)."""
        try:
            from data import frozen_quote_detector, quote_staleness

            cutoff = quote_staleness.stale_quote_cutoff()
            frozen_quote_detector.observe_quotes({quote.symbol: quote}, cutoff)
            return quote_staleness.quote_staleness(quote, cutoff)
        except Exception as exc:  # noqa: BLE001 -- fail closed
            logger.warning("Quote age check failed for %s: %s", quote.symbol, exc)
            return f"quote age could not be checked ({exc})"

    def get_latest_quote(self, symbol: str, reuse_seconds: Optional[float] = None) -> Quote:
        """Fetch the latest quote via FMP's ``/quote`` endpoint.

        ``reuse_seconds`` (default: the cycle window in force,
        :func:`current_quote_reuse_seconds`, 0 outside a cycle) lets a usable
        answer fetched at most that long ago be served instead of a new
        request; the Quote then carries its real ``fetched_at``.

        ``bid``/``ask`` are always ``float('nan')`` — never fabricated
        ``0.0`` — because the Starter plan's ``/quote`` response carries no
        NBBO data (confirmed during planning). ``is_stale`` is
        ``not self.IS_REALTIME`` (operator-controlled via
        ``settings.FMP_QUOTES_REALTIME``, defaulting to ``False`` i.e.
        stale=True, since real-time-ness on Starter could not be verified
        live). Never raises anything but ``MarketDataError`` (ABC contract,
        CONSTRAINT #6): the entire body is wrapped in a broad
        ``try/except Exception``, converting any ``FMPUnavailable`` or other
        unexpected failure into ``MarketDataError`` with the original
        exception chained.
        """
        try:
            from data import fmp_client

            if reuse_seconds is None:
                reuse_seconds = current_quote_reuse_seconds()
            payload, fetched_at, reused = self._quote_payload_entry(symbol, reuse_seconds)
            row = _fmp_first_row(payload)
            if row is None:
                raise FMPQuoteUnusable(
                    f"FMP returned an empty/malformed quote payload for {symbol}"
                )

            price = _usable_fmp_price(row.get("price"))
            if price is None:
                # Missing, non-numeric, non-finite or <= 0: no usable price, so
                # the composite chain falls back and nothing is cached
                # (CONSTRAINT #4; docs/known_issues/
                # data_sweep_quotes_and_fmp_feeds_2026_11.md, P3).
                raise FMPQuoteUnusable(
                    f"FMP quote payload for {symbol} has no usable 'price' "
                    f"(got {row.get('price')!r})"
                )

            timestamp, ts_reason = parse_fmp_quote_timestamp(row.get("timestamp"))
            if timestamp is None:
                logger.debug("FMPProvider: %s quote age unknown: %s", symbol, ts_reason)

            quote = Quote(
                symbol=symbol.upper(),
                price=price,
                bid=float("nan"),
                ask=float("nan"),
                timestamp=timestamp,
                is_stale=not self.IS_REALTIME,
                source=self.SOURCE,
                timestamp_unavailable_reason=ts_reason,
                fetched_at=fetched_at,
                reused=reused,
            )
            frozen = self._frozen_reason(quote)
            if frozen is not None:
                raise FMPQuoteFrozen(f"FMP quote for {symbol} is frozen: {frozen}")
            return quote
        except MarketDataError:
            raise
        except Exception as exc:  # noqa: BLE001 — converted to MarketDataError below
            logger.error("FMPProvider.get_latest_quote(%s) failed: %s", symbol, exc)
            raise MarketDataError(f"FMP quote fetch failed for {symbol}: {exc}") from exc

    def _quotes_one_by_one(self, symbols: List[str]) -> Dict[str, Quote]:
        """Per-symbol ``/quote`` pass for plans without ``/batch-quote``.

        One FMP pass over every symbol, with up to ``_QUOTE_PASS_WORKERS``
        requests in flight (issuance still goes through the shared throttle, so
        the request rate is unchanged; overlapping round trips only stop the
        throttle idling). Each symbol is asked once; requests are attributed in
        the FMP ledger to the code that asked for the pass, not to the pool.
        There is deliberately no wall-clock budget: ``CompositeProvider``
        re-quotes whatever this pass leaves out on FMP ``/quote`` one symbol
        at a time anyway (a non-empty result keeps FMP in the fallback chain),
        so a budget only split one pass into two and issued a second ``/quote``
        for each leftover. A symbol FMP cannot answer is simply absent (never
        fabricated): an unusable price is recorded for ``take_unusable_quotes``
        so the composite does not ask FMP again, any other per-symbol error is
        dead-lettered and left for the composite's fallback chain.
        """
        from data import fmp_usage

        out: Dict[str, Quote] = {}
        self._ensure_local_caches()
        unusable: set = set()
        # Set on the CALLING thread: CompositeProvider reads it there via
        # take_unusable_quotes(), so workers never touch the thread-local.
        self._quote_tls.unusable = unusable
        frozen: set = set()
        self._quote_tls.frozen = frozen
        label = fmp_usage.caller_label()
        # Captured here: pool workers do not inherit the calling thread's
        # context variables, so the cycle reuse window is passed explicitly.
        reuse = current_quote_reuse_seconds()
        # The composite's quote cache, when a CompositeProvider batch is the
        # caller (batch review 23 br008). Each symbol is looked up there just
        # before its request and stored the moment it arrives, so a second
        # batch that started seconds after this one (another screen pricing an
        # overlapping symbol set) reuses what this pass already fetched instead
        # of asking FMP again. A cached quote is one the composite would serve
        # anyway (same TTL), so freshness is unchanged.
        shared_cache = getattr(self._quote_tls, "shared_cache", None)

        def _one(sym: str) -> Tuple[str, Optional[Quote], Optional[set]]:
            # The third item is the set the symbol belongs in when FMP
            # answered without a quote to serve.
            if shared_cache is not None:
                hit = shared_cache.get(str(sym).upper())
                if hit is not None:
                    return sym, hit, None
            with fmp_usage.attributed_to(label):
                try:
                    # The keyword only inside a reuse window, so every other
                    # call keeps its exact old shape (a worker thread reads the
                    # default 0 from its own, empty context anyway).
                    quote = (
                        self.get_latest_quote(sym, reuse_seconds=reuse)
                        if reuse > 0 else self.get_latest_quote(sym)
                    )
                except FMPQuoteFrozen:
                    return sym, None, frozen
                except FMPQuoteUnusable:
                    return sym, None, unusable
                except Exception:  # noqa: BLE001 -- dead-letter per symbol, CONSTRAINT #6
                    return sym, None, None
            if shared_cache is not None:
                shared_cache.put(quote)
            return sym, quote, None

        syms = list(symbols)
        workers = min(int(_QUOTE_PASS_WORKERS), len(syms))
        results = None
        if workers > 1:
            from concurrent.futures import ThreadPoolExecutor

            try:
                with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fmp-quote-pass") as pool:
                    results = list(pool.map(_one, syms))
            except RuntimeError as exc:
                # No thread could start (thread limit, interpreter shutdown):
                # price serially instead of losing the pass (br007, CONSTRAINT #6).
                logger.warning("FMPProvider quote pass: no worker threads (%s); pricing serially", exc)
                results = None
        if results is None:
            results = [_one(s) for s in syms]
        for sym, quote, verdict in results:
            if quote is not None:
                out[sym.upper()] = quote
            elif verdict is not None:
                verdict.add(sym.upper())
        return out

    def get_quotes_batch(self, symbols: List[str]) -> Dict[str, Quote]:
        """Override of the ABC's per-symbol-loop default (F6, docs/
        module_efficiency_redundancy_audit.md): resolves ALL symbols via ONE
        call to ``fmp_client.batch_quote()`` (the ``/batch-quote`` endpoint —
        already the correct-usage precedent in
        ``data/paper_account_store.py::_resolve_position_prices``) instead of
        N individual ``/quote`` requests.

        Same never-raises, dead-letter-per-symbol contract as the ABC
        default: a symbol absent from FMP's response, or with no usable
        ``price``, is simply absent from the returned dict. A total request
        failure (network error, FMP cooldown open) degrades to an EMPTY
        dict for the whole batch rather than falling back to N individual
        calls -- the batch endpoint failing is itself informative (FMP is
        down for everyone), and retrying via N single-symbol calls against
        the same unavailable host would just reproduce the N+1 cost this
        method exists to avoid.

        ``bid``/``ask`` are always ``float('nan')`` and ``is_stale`` is
        ``not self.IS_REALTIME`` -- identical to ``get_latest_quote``'s own
        documented Starter-plan limitations, since ``/batch-quote`` carries
        the same fields as ``/quote``.
        """
        if not symbols:
            return {}
        from data import fmp_client

        self._ensure_local_caches()
        self._quote_tls.unusable = set()  # a verdict never outlives its own pass
        frozen: set = set()
        self._quote_tls.frozen = frozen
        # Plan fallback: some FMP plans (Starter) refuse /batch-quote with
        # HTTP 402 while serving /quote. batch-quote is in
        # fmp_client.NOT_IN_PLAN_PATHS (measured on this account), so this
        # branch is taken on the first call with no 402 request spent. That is an entitlement, not an outage,
        # so the "don't retry N single calls against a down host" rule below
        # does not apply -- resolve per symbol via /quote instead.
        if fmp_client.is_endpoint_out_of_plan("batch-quote"):
            return self._quotes_one_by_one(symbols)
        out: Dict[str, Quote] = {}
        try:
            payload = fmp_client.batch_quote(list(symbols))
            rows = payload if isinstance(payload, list) else []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                sym = str(row.get("symbol") or "").upper().strip()
                price_f = _usable_fmp_price(row.get("price"))
                if not sym or price_f is None:
                    # Same rule as get_latest_quote: an unusable price is a
                    # missing one, so the symbol is left for the next provider.
                    continue
                timestamp, ts_reason = parse_fmp_quote_timestamp(row.get("timestamp"))
                quote = Quote(
                    symbol=sym,
                    price=price_f,
                    bid=float("nan"),
                    ask=float("nan"),
                    timestamp=timestamp,
                    is_stale=not self.IS_REALTIME,
                    source=self.SOURCE,
                    timestamp_unavailable_reason=ts_reason,
                )
                if self._frozen_reason(quote) is not None:
                    frozen.add(sym)
                    continue
                out[sym] = quote
        except Exception as exc:  # noqa: BLE001 -- dead-letter the whole batch, CONSTRAINT #6
            if fmp_client.is_endpoint_out_of_plan("batch-quote"):
                return self._quotes_one_by_one(symbols)
            logger.error("FMPProvider.get_quotes_batch(%s) failed: %s", symbols, exc)
            return {}
        return out

    def get_intraday_bars(
        self, symbol: str, lookback_days: int = 252, interval: str = "1d"
    ) -> pd.DataFrame:
        """Fetch OHLCV bars via FMP.

        ``interval="1d"`` (default) uses FMP's
        ``/historical-price-eod/{settings.FMP_BARS_ADJUSTMENT}`` (default
        ``"dividend-adjusted"``, the ONLY variant verified to match
        yfinance's ``auto_adjust=True`` convention — see
        ``scripts/verify_fmp_bars.py``). The lookback window is
        ``date.today() - timedelta(days=ceil(lookback_days * 1.45))``, a
        calendar-to-trading-day buffer matching the plan's convention.
        ``interval="1h"`` uses FMP's ``/historical-chart/1hour`` over the
        trailing ``lookback_days`` calendar days, capped at
        ``FMP_HOURLY_HISTORY_DAYS`` (30; FMP intraday history is
        not unlimited, unlike EOD which goes back to 2008) — mirroring
        ``YFinanceProvider.get_intraday_bars``'s own bounded-hourly-window
        precedent. Any other ``interval`` raises ``MarketDataError``,
        mirroring ``YFinanceProvider``'s exact handling of an unsupported
        interval.

        Reshapes the payload to the ABC's exact bar-shape contract: columns
        exactly ``['Open', 'High', 'Low', 'Close', 'Volume']``, tz-naive
        ascending ``DatetimeIndex``. An empty/malformed payload always raises
        ``MarketDataError`` — this method never returns an empty DataFrame
        silently (ABC contract, same as every other provider).

        Never raises anything but ``MarketDataError`` (CONSTRAINT #6): the
        entire body is wrapped in a broad ``try/except Exception``,
        converting any ``FMPUnavailable`` or other unexpected failure into
        ``MarketDataError`` with the original exception chained.
        """
        try:
            from data import fmp_client

            if interval == "1d":
                variant = str(
                    getattr(settings, "FMP_BARS_ADJUSTMENT", "dividend-adjusted")
                    or "dividend-adjusted"
                )
                _warn_once_if_fmp_bars_adjustment_mismatched(variant)

                to_date = _et_today()
                from_date = to_date - timedelta(days=math.ceil(lookback_days * 1.45))
                payload = fmp_client.historical_eod(
                    symbol,
                    variant=variant,
                    from_date=from_date.isoformat(),
                    to_date=to_date.isoformat(),
                )
                if isinstance(payload, list) and not payload:
                    # Only a literal [] is "no data"; anything else that does
                    # not parse is malformed (a plain MarketDataError below).
                    raise EmptyBarsPayload(
                        f"FMP returned an empty EOD bars list for {symbol} "
                        f"(variant={variant!r}, {from_date}..{to_date})"
                    )
                df = _fmp_bars_payload_to_df(payload)
                if df is None or df.empty:
                    raise MarketDataError(
                        f"FMP returned an empty/malformed EOD bars payload for "
                        f"{symbol} (variant={variant!r})"
                    )
                df.index = df.index.normalize()
                df.sort_index(inplace=True)
                return df.tail(lookback_days)

            elif interval == "1h":
                # ``lookback_days`` calendar days, capped at the bounded
                # FMP_HOURLY_HISTORY_DAYS window (FMP PR 4: a caller that needs
                # a few days no longer pulls 30 days every time).
                to_date = _et_today()
                try:
                    hourly_days = int(lookback_days)
                except (TypeError, ValueError):
                    hourly_days = FMP_HOURLY_HISTORY_DAYS
                hourly_days = max(1, min(FMP_HOURLY_HISTORY_DAYS, hourly_days))
                from_date = to_date - timedelta(days=hourly_days)
                payload = fmp_client.intraday(
                    symbol,
                    interval="1hour",
                    from_date=from_date.isoformat(),
                    to_date=to_date.isoformat(),
                )
                df = _fmp_bars_payload_to_df(payload)
                if df is None or df.empty:
                    raise MarketDataError(
                        f"FMP returned an empty/malformed intraday bars payload "
                        f"for {symbol}"
                    )
                df.sort_index(inplace=True)
                return df

            else:
                raise MarketDataError(
                    f"FMPProvider.get_intraday_bars: unsupported interval "
                    f"{interval!r} (supported: '1d', '1h')"
                )

        except MarketDataError:
            raise
        except Exception as exc:  # noqa: BLE001 — converted to MarketDataError below
            logger.error("FMPProvider.get_intraday_bars(%s) failed: %s", symbol, exc)
            raise MarketDataError(f"FMP bars fetch failed for {symbol}: {exc}") from exc

    @staticmethod
    def _beta_lookback_calendar_days() -> int:
        """Calendar days to request so ``BETA_LOOKBACK_DAYS`` TRADING days are
        covered, e.g. ``int(504 * 1.6)`` ~= 806 calendar days for the 504
        (~2y) default. The 1.6x buffer absorbs weekends + holidays."""
        try:
            trading_days = int(settings.BETA_LOOKBACK_DAYS)
        except Exception:
            trading_days = 504
        return int(trading_days * 1.6)

    def _fetch_daily_returns(self, symbol: str) -> Optional[pd.Series]:
        """One symbol's daily-return series via FMP's dividend-adjusted EOD
        bars, covering ``settings.BETA_LOOKBACK_DAYS`` trading days. Returns
        ``None`` (never raises) on any failure — the caller degrades beta to
        NaN rather than fabricating a neutral value."""
        try:
            from data import fmp_client
            from data.fmp_client import FMPUnavailable

            to_date = _et_today()
            from_date = to_date - timedelta(days=self._beta_lookback_calendar_days())
            payload = fmp_client.historical_eod(
                symbol,
                variant="dividend-adjusted",
                from_date=from_date.isoformat(),
                to_date=to_date.isoformat(),
            )
            return _fmp_eod_payload_to_daily_returns(payload)
        except FMPUnavailable:
            return None
        except Exception:  # pragma: no cover - defensive
            return None

    def _bars_store(self) -> Optional[Any]:
        """The readonly ``HistoricalStore`` for stored-bar beta, built once per
        resolved DB url (not per symbol) under a lock. ``None`` on failure."""
        self._ensure_local_caches()
        try:
            from data import historical_store as _hs

            url = _hs.resolve_database_url()
            with self._bars_store_lock:
                entry = self._bars_store_entry
                if entry is not None and entry[0] == url:
                    return entry[1]
                store = _hs.HistoricalStore(db_path=url, readonly=True)
                self._bars_store_entry = (url, store)
                return store
        except Exception as exc:  # noqa: BLE001 - fall back to the network leg
            logger.debug("FMPProvider: bars store unavailable for beta: %s", exc)
            return None

    def _stored_daily_returns(self, symbol: str) -> Optional[pd.Series]:
        """Daily returns from the closes already stored in ``price_bars``,
        over the SAME calendar window :meth:`_fetch_daily_returns` requests
        (``_beta_lookback_calendar_days`` back from today), with no network
        call. Stored closes are on the ``FMP_BARS_ADJUSTMENT`` scale, so this
        is used only while that is ``dividend-adjusted`` -- the variant the
        network beta leg always requests.

        The stored series is used when (otherwise ``None`` and the caller
        falls back to the network leg):

        * it holds at least ``_BETA_MIN_STORED_OBS`` (252, one year) returns
          inside the window. It need NOT reach back to the window start (FMP
          PR 4): the daemon backfills ``BARS_BACKFILL_DAYS`` (400 bars live),
          shorter than the ~806-calendar-day window, and the old "reaches the
          window start" rule sent every symbol's beta to two ~806-day FMP
          downloads per fundamentals miss. Beta is then measured over the
          stored span (one year up to the full window as ``price_bars``
          grows), a disclosed, shorter sample, not a fabricated one;
        * only closes dated on or before today (ET) are read, so a
          future-dated row can never enter today's beta (lookahead guard);
        * its last bar is recent (at most ``_BETA_MAX_LAST_BAR_AGE_DAYS``
          calendar days old, ~2 sessions over a long weekend);
        * NULL / non-numeric closes are DROPPED before the pct-change (the
          network leg skips rows without a close), so a missing close never
          becomes a padded, fabricated 0.0 return;
        * no internal gap between consecutive closes exceeds
          ``_BETA_MAX_INTERNAL_GAP_DAYS`` calendar days (a hole in the
          store, not a market holiday).

        Symbol and SPY legs are aligned on common dates by
        ``data.fmp_fundamentals.compute_beta``'s inner join, the same as the
        network path. Never raises."""
        try:
            variant = str(
                getattr(settings, "FMP_BARS_ADJUSTMENT", "dividend-adjusted")
                or "dividend-adjusted"
            )
            if variant != "dividend-adjusted":
                return None
            store = self._bars_store()
            if store is None:
                return None
            lookback = self._beta_lookback_calendar_days()
            df = store.read_stored_bars(symbol.upper(), lookback_days=lookback)
            if df is None or df.empty or "Close" not in df.columns:
                return None
            closes = pd.to_numeric(df["Close"], errors="coerce")
            closes = closes[~closes.index.duplicated(keep="last")].sort_index()
            closes = closes.astype("float64").replace([float("inf"), float("-inf")], float("nan")).dropna()
            today = pd.Timestamp(_et_today())
            closes = closes[pd.DatetimeIndex(closes.index).normalize() <= today]
            if len(closes) < 2:
                return None
            idx = pd.DatetimeIndex(closes.index)
            if (today - idx[-1].normalize()).days > self._BETA_MAX_LAST_BAR_AGE_DAYS:
                return None
            gaps = idx.normalize().to_series().diff().dropna()
            if not gaps.empty and gaps.max() > pd.Timedelta(
                days=self._BETA_MAX_INTERNAL_GAP_DAYS
            ):
                return None
            rets = closes.pct_change(fill_method=None).dropna()
            if len(rets) < max(self._BETA_MIN_OBS, self._BETA_MIN_STORED_OBS):
                return None
            return rets.astype("float64")
        except Exception as exc:  # noqa: BLE001 - fall back to the network leg
            logger.debug("FMPProvider: stored returns for %s unavailable: %s", symbol, exc)
            return None

    def _daily_returns(self, symbol: str) -> Optional[pd.Series]:
        """Stored-bar returns first, FMP network returns when the store is
        too short / unusable. ``None`` when neither is available."""
        stored = self._stored_daily_returns(symbol)
        if stored is not None:
            logger.debug("FMPProvider: beta leg %s served from stored bars.", symbol)
            return stored
        return self._fetch_daily_returns(symbol)

    def _spy_returns(self) -> Optional[pd.Series]:
        """Fetch SPY daily returns once, cached with a ~6h monotonic TTL —
        shared across every symbol within a run so a multi-symbol cycle does
        not refetch the benchmark leg once per ticker. Stored SPY bars are
        used first (:meth:`_daily_returns`). Returns ``None`` on any failure
        (:func:`_fetch_daily_returns` already dead-letters), in which case any
        prior good cached series is kept rather than cleared."""
        if _spy_cache_fresh(self, time.monotonic()):
            return self._spy_returns_cache
        with _SPY_FETCH_LOCK:
            now = time.monotonic()
            if _spy_cache_fresh(self, now) or _spy_recently_failed(self, now):
                return self._spy_returns_cache
            fresh = self._daily_returns("SPY")
            if fresh is None or fresh.empty:
                self._spy_failed_at = now
                return self._spy_returns_cache  # keep any prior good series
            self._spy_returns_cache = fresh
            self._spy_cached_at = now
            self._spy_failed_at = None
            return fresh

    def _compute_beta(self, symbol: str) -> float:
        """``Cov(stock, SPY) / Var(SPY)`` via ``data.fmp_fundamentals.compute_beta``.
        Each leg reads the closes already in ``price_bars`` first and fetches
        FMP EOD bars only when the stored history is too short
        (:meth:`_daily_returns`). Never fabricates a neutral 1.0 (or 0.0) on
        failure — degrades to NaN, which ``map_fundamentals`` also uses for a
        missing beta.

        Cached per symbol per ET date (``_BETA_DAY_CACHE``): a finite beta is
        reused for the rest of the ET day instead of re-reading two EOD
        windows on every fundamentals refresh."""
        key = (str(symbol).upper(), _et_today(), _et_after_bar_cutoff())
        with _BETA_DAY_CACHE_LOCK:
            cached = _BETA_DAY_CACHE.get(key)
        if cached is not None:
            return cached
        try:
            from data.fmp_fundamentals import compute_beta as _compute_beta_fn

            stock_returns = self._daily_returns(symbol)
            market_returns = self._spy_returns()
            beta = float(_compute_beta_fn(stock_returns, market_returns))
        except Exception:  # pragma: no cover - defensive
            return float("nan")
        if math.isfinite(beta):
            with _BETA_DAY_CACHE_LOCK:
                for stale in [k for k in _BETA_DAY_CACHE if k[1] != key[1]]:
                    _BETA_DAY_CACHE.pop(stale, None)
                _BETA_DAY_CACHE[key] = beta
        return beta

    def _frozen_payload(self, symbol: str, payload: Any) -> bool:
        """True when a raw ``/quote`` payload has a usable price that is not
        current. An unusable payload is not "frozen": it has no price to drop."""
        row = _fmp_first_row(payload)
        if row is None:
            return False
        price = _usable_fmp_price(row.get("price"))
        if price is None:
            return False
        timestamp, ts_reason = parse_fmp_quote_timestamp(row.get("timestamp"))
        quote = Quote(
            symbol=str(symbol).strip().upper(), price=price, bid=float("nan"),
            ask=float("nan"), timestamp=timestamp, is_stale=not self.IS_REALTIME,
            source=self.SOURCE, timestamp_unavailable_reason=ts_reason,
        )
        return self._frozen_reason(quote) is not None

    def get_fundamentals(self, symbol: str) -> Dict[str, Any]:
        """Fetch every FMP fundamentals payload for ``symbol`` and delegate
        all math/scale conversion to ``data.fmp_fundamentals.map_fundamentals``.

        Never raises (ABC contract, CONSTRAINT #6): the entire body is
        wrapped in ``try/except Exception``, returning ``{}`` + a logged
        WARNING on any top-level failure. Each individual FMP call is ALSO
        isolated in its own ``try/except FMPUnavailable`` so one missing
        endpoint (an Ultimate-only one on the Starter plan, a transient
        outage, ...) degrades only its own fields to NaN rather than blanking
        the whole response.
        """
        try:
            from data import fmp_client
            from data.fmp_client import FMPUnavailable
            from data.fmp_fundamentals import FMP_FUNDAMENTAL_KEYS, map_fundamentals

            def _safe(fetch_fn, *args, **kwargs):
                try:
                    return fetch_fn(*args, **kwargs)
                except FMPUnavailable:
                    return None

            # The quote rides the provider's one /quote seam and may reuse a
            # usable answer from the last MARKET_DATA_QUOTE_TTL_SECONDS (FMP
            # PR 8): it only stamps ratios and refreshes cached marketCap, so
            # the age the composite quote cache already tolerates is enough.
            quote_entry = _safe(self._quote_payload_entry, symbol, _quote_reuse_seconds())
            quote, quote_at = (quote_entry[0], quote_entry[1]) if quote_entry is not None else (None, None)
            # A frozen quote prices nothing: not currentPrice, not the profile
            # fallback, not the price ratios. FMP still answered (not an outage).
            quote_answered = quote is not None
            price_frozen = quote is not None and self._frozen_payload(symbol, quote)
            if price_frozen:
                quote, quote_at = None, None
            # Slow-moving endpoints: cached for FUNDAMENTALS_STATIC_TTL_SECONDS
            # (dividends: FMP_DIVIDENDS_STATIC_TTL_SECONDS), memory + disk, so a
            # quote/TTM refresh does not refetch them.
            profile, profile_cached = self._static_payload(symbol, "profile", fmp_client.profile)
            if profile_cached:
                profile = self._refresh_cached_profile(profile, quote)
            # The TTM endpoints change on filings, so they share the static
            # cache (FMP PR 4). ratios-ttm also carries price-dependent ratios
            # (P/E, P/B, dividend yield): the fresh fetch is stamped with the
            # quote price it was paired with (at most MARKET_DATA_QUOTE_TTL_SECONDS
            # old, br25 br002), and a cached copy is rescaled to
            # the fresh quote (or those fields dropped), never served day-old.
            key_metrics_ttm, km_cached = self._static_payload(
                symbol, "key_metrics_ttm", fmp_client.key_metrics_ttm
            )
            def _fetch_ratios(s):
                payload = fmp_client.ratios_ttm(s)
                # Batch review 26 br001/br005: the stamp is read only from a CACHED copy.
                # An empty answer (ETFs have no TTM ratios) is never cached, and with the
                # static cache off nothing is: a stamp /quote then buys nothing.
                if _fmp_first_row(payload) is None or not _static_cache_on():
                    return payload
                stamp_quote, stamp_at = _ratios_stamp_quote(s)
                return _stamp_quote_price(payload, stamp_quote, stamp_at)

            def _ratios_stamp_quote(s):
                # Batch review 25 br002: the stamp is the price every later cache hit
                # rescales FROM, for the cached copy's whole life (days), so it must be
                # a quote about as fresh as FMP's own computation, not the up-to-65-min
                # fundamentals quote (start-of-cycle refreshes usually hold last cycle's).
                # Only a real ratios fetch gets here (rare per symbol), so one extra
                # /quote then is cheap. No fresh quote: unstamped, so not cached, never
                # mis-stamped (CONSTRAINT #4).
                try:
                    ttl = max(0.0, float(settings.MARKET_DATA_QUOTE_TTL_SECONDS))
                except (AttributeError, TypeError, ValueError):
                    ttl = 0.0
                if quote is not None and quote_at is not None and 0 <= _wall_clock() - quote_at <= ttl:
                    return quote, quote_at
                entry = None if price_frozen else _safe(self._quote_payload_entry, s, ttl)
                if entry is None or self._frozen_payload(s, entry[0]):
                    return None, None
                return entry[0], entry[1]

            ratios_ttm, ratios_cached = self._static_payload(symbol, "ratios_ttm", _fetch_ratios)
            ratios_check = None
            if ratios_cached:
                ratios_check = self._ratios_basis_check(symbol, ratios_ttm, quote)
                if ratios_check.suspect:
                    # The per-share basis may have changed since the cached payload was
                    # priced (a price move past split_basis.RESCALE_MAX_MOVE, a split or
                    # stock dividend on the calendar, or an unknown calendar and a fall).
                    # Refetch; if that fails, the cached copy's price ratios and per-share
                    # fields are dropped below, never rescaled.
                    refetched, _ = self._static_payload(symbol, "ratios_ttm", _fetch_ratios, refresh=True)
                    if refetched is not None:
                        ratios_ttm, ratios_cached = refetched, False
            if ratios_cached:
                ratios_ttm = self._refresh_cached_ratios(ratios_ttm, quote, ratios_check)
            if price_frozen:
                profile = _without_fields(profile, ("price",))
                ratios_ttm = _without_fields(
                    ratios_ttm, _PRICE_SCALED_RATIO_FIELDS + _PRICE_INVERSE_RATIO_FIELDS
                )
            # income-statement-ttm is not on this plan (measured 402s; it is in
            # fmp_client.NOT_IN_PLAN_PATHS), so it is not requested at all:
            # map_fundamentals takes trailing EPS from ratios-ttm's
            # netIncomePerShareTTM instead (data/fmp_fundamentals.py).
            income_statement_ttm = None
            dividends, _ = self._static_payload(symbol, "dividends", fmp_client.dividends)
            # /shares-float is no longer requested (FMP PR 6): its only product,
            # ``sharesOutstanding``, is read by nothing on the FMP path (the one
            # reader, processing_engine's short-interest proxy, needs
            # sharesShort fields no provider maps). map_fundamentals gives NaN.

            # An FMP outage (every per-symbol fetch raised FMPUnavailable)
            # still maps to a non-empty dict (shortName, sector 'N/A', NaN
            # metrics, plus whatever the static cache holds), which read as a
            # positive hit: the Yahoo fallback was never tried and the shell
            # was cached under the long TTL (audit w336). When the quote failed
            # and neither TTM endpoint was FRESHLY fetched (failed, or served
            # from the static cache) there is no fresh FMP data at all, so
            # return {} and let the chain fall back.
            km_fresh = key_metrics_ttm is not None and not km_cached
            ratios_fresh = ratios_ttm is not None and not ratios_cached
            if not quote_answered and not km_fresh and not ratios_fresh:
                logger.warning(
                    "FMPProvider.get_fundamentals(%s): quote, key-metrics-ttm and "
                    "ratios-ttm all failed -- returning empty so the fallback "
                    "chain is tried.", symbol,
                )
                return {}

            beta = self._compute_beta(symbol)

            result = map_fundamentals(
                symbol,
                quote=quote,
                profile=profile,
                key_metrics_ttm=key_metrics_ttm,
                ratios_ttm=ratios_ttm,
                income_statement_ttm=income_statement_ttm,
                dividends=dividends,
                beta=beta,
            )

            # A degraded-but-nonempty response (majority of numeric fields
            # NaN) is still "worked" from CompositeProvider's perspective — a
            # non-empty dict never triggers the fallback chain — so it is
            # worth a WARNING (not debug/info) to keep it visible in logs.
            numeric_keys = [
                k for k in FMP_FUNDAMENTAL_KEYS if k not in ("shortName", "sector")
            ]
            nan_count = sum(
                1 for k in numeric_keys
                if isinstance(result.get(k), float) and result.get(k) != result.get(k)
            )
            if numeric_keys and nan_count > len(numeric_keys) // 2:
                logger.warning(
                    "FMPProvider.get_fundamentals(%s): %d/%d numeric fields "
                    "are NaN -- a degraded-but-nonempty response (this will "
                    "NOT trigger the fallback chain, since the dict is not "
                    "empty).",
                    symbol, nan_count, len(numeric_keys),
                )
            return result
        except Exception as exc:  # noqa: BLE001 — dead-letter, never raise
            logger.warning(
                "FMPProvider.get_fundamentals(%s) failed: %s — returning empty dict",
                symbol, exc,
            )
            return {}


    def get_daily_bars_between(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """Daily OHLCV over ``[start, end]`` (both inclusive) via
        ``fmp_client.historical_eod_full_range``, which paginates past FMP's
        silent 5,000-row-per-request cap, with the ``FMP_BARS_ADJUSTMENT``
        variant (default ``dividend-adjusted``). Same shape contract as
        :meth:`get_intraday_bars` (``Open..Volume``, tz-naive midnight-normalized
        ascending index). Mirrors ``validation/harness.py::_spy_return_series_fmp``.
        Raises ``MarketDataError`` on any failure or an empty window.
        """
        try:
            from data import fmp_client

            variant = str(
                getattr(settings, "FMP_BARS_ADJUSTMENT", "dividend-adjusted")
                or "dividend-adjusted"
            )
            _warn_once_if_fmp_bars_adjustment_mismatched(variant)
            payload = fmp_client.historical_eod_full_range(
                symbol,
                variant=variant,
                from_date=start.isoformat(),
                to_date=end.isoformat(),
            )
            df = _fmp_bars_payload_to_df(payload)
            if df is None or df.empty:
                raise MarketDataError(
                    f"FMP returned no EOD bars for {symbol} between {start} and {end} "
                    f"(variant={variant!r})"
                )
            df.index = df.index.normalize()
            df.sort_index(inplace=True)
            window = df[(df.index >= pd.Timestamp(start)) & (df.index <= pd.Timestamp(end))]
            if window.empty:
                raise MarketDataError(
                    f"FMP returned no EOD bars for {symbol} between {start} and {end}"
                )
            return window
        except MarketDataError:
            raise
        except Exception as exc:  # noqa: BLE001 — converted to MarketDataError below
            raise MarketDataError(
                f"FMP ranged bars fetch failed for {symbol}: {exc}"
            ) from exc

    def get_dividends(self, symbol: str) -> pd.Series:
        """Split-adjusted dividend-per-share history via FMP ``/dividends``
        (``data.fmp_fundamentals._dividends_to_series``: ``adjDividend``,
        tz-naive ascending index) -- the same series
        :meth:`get_fundamentals` puts in ``info["_dividends_series"]``. An
        empty Series means FMP reported no dividends. Raises
        ``MarketDataError`` on any failure (``FMPUnavailable``, a non-list
        payload), never anything else.
        """
        try:
            from data import fmp_client
            from data.fmp_fundamentals import _dividends_to_series

            payload = fmp_client.dividends(symbol)
            if not isinstance(payload, list):
                raise MarketDataError(
                    f"FMP returned a malformed /dividends payload for {symbol} "
                    f"({type(payload).__name__})"
                )
            return _dividends_to_series(payload)
        except MarketDataError:
            raise
        except Exception as exc:  # noqa: BLE001 — converted to MarketDataError below
            raise MarketDataError(f"FMP dividends fetch failed for {symbol}: {exc}") from exc


# ---------------------------------------------------------------------------
# Per-symbol TTL jitter (staggered fundamentals expiry)
# ---------------------------------------------------------------------------
#
# Every symbol used to share one fundamentals expiry, so the whole universe
# expired in the same cycle and AsyncDataFetchStep went from ~15 s to ~112 s
# once every FUNDAMENTALS_CACHE_TTL_SECONDS (measured 2026-11-24). Each
# symbol's TTL is now scaled by a deterministic factor in (0.5, 1.0] taken
# from a stable hash of the symbol, so expiries spread over the last half of
# the window. The band is wide on purpose: at the live 18000 s TTL with hourly
# cycles a (0.8, 1.0] band spans one cycle, so expiries stayed in lockstep;
# (0.5, 1.0] spreads them over ~2.5 h (~2-3 cycles). An overnight gap longer
# than the TTL still expires every entry at the first morning cycle -- that
# is unavoidable for a TTL cache and only the first cycle pays it. zlib.crc32,
# not hash(): Python's str hash is salted per process, which would reshuffle
# the factors on every daemon restart and break the memory/disk agreement.

_FUNDAMENTALS_TTL_JITTER_FRACTION = 0.5


def _symbol_ttl_factor(symbol: str) -> float:
    """Deterministic per-symbol TTL multiplier in ``(0.5, 1.0]``."""
    import zlib

    digest = zlib.crc32(str(symbol).strip().upper().encode("utf-8")) & 0xFFFFFFFF
    frac = digest / float(2 ** 32)  # [0, 1)
    return 1.0 - _FUNDAMENTALS_TTL_JITTER_FRACTION * frac


def _jittered_ttl(symbol: str, base_ttl_seconds: float) -> float:
    """``base_ttl_seconds`` scaled by :func:`_symbol_ttl_factor`."""
    return float(base_ttl_seconds) * _symbol_ttl_factor(symbol)


# ---------------------------------------------------------------------------
# "No numeric data" test for a fundamentals payload
# ---------------------------------------------------------------------------

def fundamentals_payload_is_all_nan(payload: Any) -> bool:
    """True when ``payload`` is empty (or not a dict), or when it has numeric
    fields under public keys and not one of them is finite.

    A provider outage can still produce a NON-empty dict (FMP's mapper always
    emits ``shortName``/``sector``/``_source`` and NaN for every metric). That
    dict is "no data", not data: it must not be cached under the positive
    TTL, written to the disk cache or upserted into ``fundamentals_history``
    (audit w336). Keys starting with ``_`` (``_source``, ``_dividends_series``)
    are plumbing and ignored; strings and bools are not numbers, so a payload
    of text fields only (no numeric field at all) is not "all NaN" and is
    treated as before. Never raises.
    """
    if not isinstance(payload, dict) or not payload:
        return True
    saw_number = False
    for key, value in payload.items():
        if str(key).startswith("_") or isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) or hasattr(value, "dtype"):
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                continue
            saw_number = True
            if math.isfinite(number):
                return False
    return saw_number


# ---------------------------------------------------------------------------
# In-process TTL fundamentals cache
# ---------------------------------------------------------------------------

class _FundamentalsCache:
    """In-process TTL cache for fundamentals dicts (positive AND negative entries).

    Fundamentals are quarterly/slow-moving; caching for hours is safe.  We also
    cache "empty" responses so a symbol that returned 429 / unknown does not
    cause another vendor round-trip on every cycle within the TTL — this is
    the key behaviour that protects the free tier across back-to-back runs.

    Positive and negative responses use DIFFERENT TTLs. A provider that was
    rate-limited or briefly unavailable would otherwise incorrectly stay
    "no data" for the full positive-cache TTL (up to 6 h by default) even
    after it recovers — so negative (empty-dict) responses get a much
    shorter TTL (default 15 min, ``settings.FUNDAMENTALS_NEG_CACHE_TTL_SECONDS``)
    while positive results keep the longer, slow-moving-data TTL.

    The cache is per-process and never written to disk (same constraint as
    ``_QuoteCache``).
    """

    def __init__(
        self,
        ttl_seconds: int = 21_600,
        neg_ttl_seconds: Optional[int] = None,
        *,
        jitter: bool = False,
    ) -> None:
        self._ttl = max(1, int(ttl_seconds))
        # jitter=True scales each symbol's POSITIVE TTL by
        # _symbol_ttl_factor (0.5..1.0] so entries put in the same cycle
        # expire in different cycles. The short negative TTL is not jittered.
        self._jitter = bool(jitter)
        # Negative TTL defaults to settings.FUNDAMENTALS_NEG_CACHE_TTL_SECONDS
        # when not explicitly provided, so callers that don't know about the
        # split (e.g. older test fixtures) still get the shorter recovery
        # window rather than silently reusing the long positive TTL.
        if neg_ttl_seconds is None:
            try:
                from settings import settings as _settings
                neg_ttl_seconds = _settings.FUNDAMENTALS_NEG_CACHE_TTL_SECONDS
            except Exception:
                neg_ttl_seconds = 900
        self._neg_ttl = max(1, int(neg_ttl_seconds))
        self._store: Dict[str, tuple[Dict[str, Any], float, bool]] = {}

    def get(self, symbol: str) -> Optional[Dict[str, Any]]:
        entry = self._store.get(symbol)
        if entry is None:
            return None
        payload, cached_at, is_negative = entry
        if is_negative:
            ttl: float = self._neg_ttl
        elif getattr(self, "_jitter", False):
            ttl = _jittered_ttl(symbol, self._ttl)
        else:
            ttl = self._ttl
        if time.monotonic() - cached_at > ttl:
            # pop, not del: two threads expiring the same key must not KeyError.
            self._store.pop(symbol, None)
            return None
        # Defensive copy so callers cannot mutate the cached dict.
        return dict(payload)

    def put(self, symbol: str, payload: Dict[str, Any], age_seconds: float = 0.0) -> None:
        # A falsy/empty payload is treated as a negative (no-data) response
        # and gets the shorter negative TTL; any non-empty dict gets the
        # standard (longer) positive TTL. ``age_seconds`` back-dates the entry
        # (a payload read from the disk cache keeps its original expiry).
        # A non-empty payload whose numeric fields are all NaN (an outage's
        # shell) is negative too: the long positive TTL would pin it (w336).
        is_negative = not payload or fundamentals_payload_is_all_nan(payload)
        cached_at = time.monotonic() - max(0.0, float(age_seconds))
        self._store[symbol] = (dict(payload), cached_at, is_negative)

    def clear(self) -> None:
        self._store.clear()


# ---------------------------------------------------------------------------
# On-disk fundamentals cache (survives daemon restarts)
# ---------------------------------------------------------------------------
#
# The in-process cache above is lost on every restart, and a cold process
# re-fetched every symbol's fundamentals: ~2 minutes of serialized FMP calls
# in the first cycle (measured 2026-11-23: the data step took 104-124 s on a
# first run vs 1.7 s on the next one). Positive payloads are also written
# here, one JSON file per symbol under LOCAL_DATA_ROOT/cache/fundamentals,
# with the same FUNDAMENTALS_CACHE_TTL_SECONDS. JSON, not pickle: the
# ``_dividends_series`` pandas Series is encoded explicitly, and a payload
# holding anything else JSON can't represent is simply not persisted.
# Negative (empty) results are never written to disk.

_FUND_DISK_SERIES_TAG = "__pd_series__"
_fund_disk_lock = threading.Lock()


def _fund_disk_dir():
    from pathlib import Path

    return Path(settings.LOCAL_DATA_ROOT).expanduser() / "cache" / "fundamentals"


def _fund_disk_file(symbol: str):
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in symbol.upper())
    return _fund_disk_dir() / f"{safe}.json"


def _fund_disk_encode(value: Any) -> Any:
    if isinstance(value, pd.Series):
        return {
            _FUND_DISK_SERIES_TAG: {
                "index": [pd.Timestamp(i).isoformat() for i in value.index],
                "values": [None if pd.isna(v) else float(v) for v in value.tolist()],
                "name": value.name if isinstance(value.name, (str, type(None))) else None,
            }
        }
    raise TypeError(f"not persisted: {type(value).__name__}")


def _fund_disk_decode(obj: Dict[str, Any]) -> Any:
    tagged = obj.get(_FUND_DISK_SERIES_TAG) if isinstance(obj, dict) else None
    if isinstance(tagged, dict) and set(obj) == {_FUND_DISK_SERIES_TAG}:
        values = [float("nan") if v is None else float(v) for v in tagged.get("values", [])]
        index = pd.DatetimeIndex([pd.Timestamp(i) for i in tagged.get("index", [])])
        return pd.Series(values, index=index, name=tagged.get("name"), dtype="float64")
    return obj


def _fund_disk_get(symbol: str, ttl_seconds: float) -> Optional[Tuple[Dict[str, Any], float]]:
    """(payload, age_seconds) for a fresh on-disk entry, else None. Never raises."""
    import json

    try:
        path = _fund_disk_file(symbol)
        if not path.is_file():
            return None
        with path.open("r", encoding="utf-8") as fh:
            doc = json.load(fh, object_hook=_fund_disk_decode)
        age = time.time() - float(doc["saved_at"])
        payload = doc.get("payload")
        if age < 0 or age > ttl_seconds or not isinstance(payload, dict) or not payload:
            return None
        return payload, age
    except Exception as exc:  # noqa: BLE001 - a bad file is a cache miss
        logger.debug("Fundamentals disk cache read failed for %s: %s", symbol, exc)
        return None


def fund_disk_get_last_known_good(symbol: str) -> Optional[Tuple[Dict[str, Any], float]]:
    """``(payload, saved_at)`` of the on-disk fundamentals entry for ``symbol``
    with its TTL IGNORED, else None. Never raises.

    Only for the first-cycle last-known-good fill
    (``data/fundamentals_fallback.py``): the caller applies its own age limit
    (``FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS``) to ``saved_at`` (wall-clock
    epoch seconds) and strips the payload's price fields. Never used to serve
    a normal fetch; ``_fund_disk_get`` stays the TTL-bound reader. A future
    ``saved_at`` (clock skew) or an empty/non-dict payload is a miss.
    """
    import json

    try:
        path = _fund_disk_file(symbol)
        if not path.is_file():
            return None
        with path.open("r", encoding="utf-8") as fh:
            doc = json.load(fh, object_hook=_fund_disk_decode)
        saved_at = float(doc["saved_at"])
        payload = doc.get("payload")
        if not math.isfinite(saved_at) or saved_at > time.time() + 60.0:
            return None
        if not isinstance(payload, dict) or not payload:
            return None
        return payload, saved_at
    except Exception as exc:  # noqa: BLE001 - a bad file is a miss
        logger.debug("Fundamentals last-known-good disk read failed for %s: %s", symbol, exc)
        return None


def _fund_disk_put(symbol: str, payload: Dict[str, Any]) -> None:
    """Atomically write a positive payload. Never raises.

    A payload whose numeric fields are all NaN (an outage's shell, audit w336)
    is not positive and is never written."""
    import json
    import os
    import tempfile

    if not payload or fundamentals_payload_is_all_nan(payload):
        return
    try:
        text = json.dumps(
            {"saved_at": time.time(), "symbol": symbol.upper(), "payload": payload},
            default=_fund_disk_encode,
        )
    except (TypeError, ValueError) as exc:
        logger.debug("Fundamentals for %s not written to the disk cache: %s", symbol, exc)
        return
    try:
        path = _fund_disk_file(symbol)
        with _fund_disk_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(text)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
    except Exception as exc:  # noqa: BLE001 - the cache is best-effort
        logger.debug("Fundamentals disk cache write failed for %s: %s", symbol, exc)


def _fund_disk_clear() -> None:
    """Delete every on-disk fundamentals entry. Never raises."""
    try:
        directory = _fund_disk_dir()
        if directory.is_dir():
            for f in directory.glob("*.json"):
                try:
                    f.unlink()
                except OSError:
                    pass
    except Exception as exc:  # noqa: BLE001
        logger.debug("Fundamentals disk cache clear failed: %s", exc)
    _fund_static_disk_clear()


# ---------------------------------------------------------------------------
# Slow-moving FMP endpoints cache (profile / dividends / TTM ratios)
# ---------------------------------------------------------------------------
#
# FMPProvider.get_fundamentals makes six FMP calls per symbol (shares-float was
# dropped in FMP PR 6). Two of them change on a quarterly-or-slower clock
# (company profile, dividend history) and are cached per (symbol, endpoint) for
# FUNDAMENTALS_STATIC_TTL_SECONDS (default 3 days; dividends use
# FMP_DIVIDENDS_STATIC_TTL_SECONDS, default 7 days; same per-symbol jitter), in
# memory on the FMPProvider instance and here on disk (raw FMP JSON, one file
# per symbol+endpoint under the fundamentals disk-cache dir's ``static/``
# subdir, so the per-test redirect of ``_fund_disk_dir`` covers it). The quote
# is still fetched on every refresh. A failed fetch (None) is never cached.
# FMP PR 4: key-metrics-ttm and ratios-ttm (filing-driven) are cached the same
# way; ratios-ttm's price ratios follow the fresh quote (_refresh_cached_ratios).

_FMP_STATIC_ENDPOINTS: Tuple[str, ...] = ("profile", "dividends",
                                          "key_metrics_ttm", "ratios_ttm")


def _wall_clock() -> float:
    """Wall-clock seconds for the static-endpoint cache (patchable in tests)."""
    return time.time()


def _fund_static_disk_dir():
    return _fund_disk_dir() / "static"


def _fund_static_disk_file(symbol: str, endpoint: str):
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in symbol.upper())
    return _fund_static_disk_dir() / f"{safe}__{endpoint}.json"


def _fund_static_disk_get(
    symbol: str, endpoint: str, ttl_seconds: float
) -> Optional[Tuple[Any, float]]:
    """(payload, saved_at) for a fresh on-disk static entry, else None. Never raises."""
    import json

    try:
        path = _fund_static_disk_file(symbol, endpoint)
        if not path.is_file():
            return None
        with path.open("r", encoding="utf-8") as fh:
            doc = json.load(fh)
        saved_at = float(doc["saved_at"])
        age = _wall_clock() - saved_at
        if age < 0 or age > ttl_seconds or "payload" not in doc or doc["payload"] is None:
            return None
        return doc["payload"], saved_at
    except Exception as exc:  # noqa: BLE001 - a bad file is a cache miss
        logger.debug("Static fundamentals disk read failed for %s/%s: %s", symbol, endpoint, exc)
        return None


def _fund_static_disk_put(symbol: str, endpoint: str, payload: Any, saved_at: float) -> None:
    """Atomically write one raw static payload. Never raises."""
    import json
    import os
    import tempfile

    if payload is None:
        return
    try:
        text = json.dumps(
            {"saved_at": float(saved_at), "symbol": symbol.upper(),
             "endpoint": endpoint, "payload": payload}
        )
    except (TypeError, ValueError) as exc:
        logger.debug("Static %s for %s not written to disk: %s", endpoint, symbol, exc)
        return
    try:
        path = _fund_static_disk_file(symbol, endpoint)
        with _fund_disk_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(text)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
    except Exception as exc:  # noqa: BLE001 - the cache is best-effort
        logger.debug("Static fundamentals disk write failed for %s/%s: %s", symbol, endpoint, exc)


def _fund_static_disk_clear() -> None:
    """Delete every on-disk static-endpoint entry. Never raises."""
    try:
        directory = _fund_static_disk_dir()
        if directory.is_dir():
            for f in directory.glob("*.json"):
                try:
                    f.unlink()
                except OSError:
                    pass
    except Exception as exc:  # noqa: BLE001
        logger.debug("Static fundamentals disk cache clear failed: %s", exc)


# ---------------------------------------------------------------------------
# In-process TTL quote cache
# ---------------------------------------------------------------------------

class _QuoteCache:
    """In-process quote cache with a per-symbol TTL.

    Simple and never persisted. Guarded by a lock since the FMP quote pass's
    worker threads read and fill it (batch review 23 br008).  Quotes are
    intraday artefacts; a TTL of 30 s is sufficient to deduplicate back-to-back
    calls within a single refresh cycle without staling across runs.

    Parameters
    ----------
    ttl_seconds:
        Seconds after which a cached quote is considered expired and must be
        re-fetched.
    """

    def __init__(self, ttl_seconds: int = 30) -> None:
        self._ttl = ttl_seconds
        self._store: Dict[str, tuple[Quote, float]] = {}
        # symbol -> monotonic time no provider had a current quote for it.
        self._none_current: Dict[str, float] = {}
        self._lock = threading.Lock()

    def put_none_current(self, symbol: str) -> None:
        """FMP is frozen on ``symbol`` and no fallback had a current quote.
        Kept for the quote TTL so a fast caller does not re-request both."""
        with self._lock:
            self._none_current[symbol] = time.monotonic()

    def none_current(self, symbol: str) -> bool:
        with self._lock:
            at = self._none_current.get(symbol)
            if at is None:
                return False
            if time.monotonic() - at > self._ttl:
                self._none_current.pop(symbol, None)
                return False
            return True

    def get(self, symbol: str) -> Optional[Quote]:
        """Return the cached Quote or None if absent / expired."""
        with self._lock:
            entry = self._store.get(symbol)
            if entry is None:
                return None
            quote, cached_at = entry
            if time.monotonic() - cached_at > self._ttl:
                self._store.pop(symbol, None)
                return None
            return quote

    def put(self, quote: Quote) -> None:
        """Store a Quote, aged from when it was fetched: now, or its
        ``fetched_at`` when it was re-served from FMPProvider's quote memo in
        a cycle reuse window. A reused quote therefore never gets a fresh TTL
        here, so a reader outside the cycle never sees it older than the TTL."""
        cached_at = time.monotonic()
        fetched_at = getattr(quote, "fetched_at", None)
        if fetched_at is not None:
            try:
                age = _wall_clock() - float(fetched_at)
            except (TypeError, ValueError):
                age = float("nan")
            # Unreadable or negative age (e.g. a backward clock step): the
            # quote's age is unknown, so it is not cached at all.
            if not math.isfinite(age) or age < 0:
                return
            cached_at -= age
        with self._lock:
            self._store[quote.symbol] = (quote, cached_at)

    def invalidate(self, symbol: str) -> None:
        """Remove a symbol's entry (e.g. after a failed trade)."""
        with self._lock:
            self._store.pop(symbol, None)
            self._none_current.pop(symbol, None)

    def clear(self) -> None:
        """Wipe all cached quotes (e.g. on session restart)."""
        with self._lock:
            self._store.clear()
            self._none_current.clear()


class _BarsCache:
    """Thread-safe in-process TTL cache for intraday/daily bar DataFrames.

    Mirrors ``_QuoteCache`` (monotonic-clock TTL, in-process only, never
    persisted) but keyed by ``(symbol, lookback_days)`` and guarded by a lock,
    because bars are fetched per-ticker from the concurrent data-fetch worker
    pool. Daily-resolution bars change at most once per trading day, so a short
    TTL (default 300 s) safely de-duplicates the back-to-back fetches a single
    refresh cycle makes (e.g. HistoricalStore top-up + a forecasting refetch)
    without ever serving cross-day-stale data within a cycle.

    Stored frames are always returned as ``.copy()`` so a caller mutating its
    result can never corrupt the cached frame.
    """

    def __init__(self, ttl_seconds: int = 300) -> None:
        self._ttl = max(1, int(ttl_seconds))
        self._store: Dict[tuple[str, int, str], tuple[pd.DataFrame, float]] = {}
        self._lock = threading.Lock()

    def get(self, symbol: str, lookback_days: int, interval: str = "1d") -> Optional[pd.DataFrame]:
        """Return a COPY of the cached bars, or None if absent / expired."""
        key = (symbol, int(lookback_days), interval)
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            df, cached_at = entry
            if time.monotonic() - cached_at > self._ttl:
                del self._store[key]
                return None
            return df.copy()

    def put(self, symbol: str, lookback_days: int, df: pd.DataFrame, interval: str = "1d") -> None:
        """Store a COPY of the bars with the current monotonic timestamp."""
        key = (symbol, int(lookback_days), interval)
        with self._lock:
            self._store[key] = (df.copy(), time.monotonic())

    def invalidate(self, symbol: str) -> None:
        """Remove all cached lookback windows for a single symbol."""
        with self._lock:
            for key in [k for k in self._store if k[0] == symbol]:
                del self._store[key]

    def clear(self) -> None:
        """Wipe all cached bars (e.g. on session restart)."""
        with self._lock:
            self._store.clear()


# ---------------------------------------------------------------------------
# Composite provider — the main entrypoint for the rest of the app
# ---------------------------------------------------------------------------

class CompositeProvider(MarketDataProvider):
    """Auto-selecting composite that routes quotes/bars to one backend and
    fundamentals to the Yahoo-derived statement engine (with yfinance fallback).

    Provider selection order
    ~~~~~~~~~~~~~~~~~~~~~~~~
    1. ``MARKET_DATA_PROVIDER=fmp`` → ``FMPProvider`` (never auto-elected by
       ``FMP_API_KEY`` alone; quotes/bars then run through an ordered
       fallback chain — see ``_get_quote_via_fmp_chain`` /
       ``_get_bars_via_fmp_chain`` — gated by ``FMP_FALLBACK_ENABLED``)
    2. ``MARKET_DATA_PROVIDER=yfinance`` (or unset) → ``YFinanceProvider``

    Fundamentals come from the Yahoo-derived statement-computed engine
    (``YahooFundamentalsProvider``) as the primary source, with a raw yfinance
    ``.info`` fallback (``YFinanceProvider.get_fundamentals()``) when the primary
    returns nothing. ``FUNDAMENTALS_SOURCE=yfinance_info`` forces the raw
    ``.info`` provider as primary; ``FUNDAMENTALS_SOURCE=fmp`` routes through
    its own ordered fallback chain (``_get_fundamentals_via_fmp_chain``).

    Parameters
    ----------
    quote_ttl_seconds:
        TTL for the in-process quote cache.  Defaults to
        ``MARKET_DATA_QUOTE_TTL_SECONDS`` env-var (int), then 30 s.
    """

    def __init__(self, quote_ttl_seconds: Optional[int] = None) -> None:
        ttl = quote_ttl_seconds or int(settings.MARKET_DATA_QUOTE_TTL_SECONDS)
        self._cache = _QuoteCache(ttl_seconds=ttl)
        # Short-TTL cache for get_intraday_bars — bars are daily-resolution, so
        # a small default safely de-duplicates the back-to-back fetches a
        # single refresh cycle issues per symbol.
        self._bars_cache = _BarsCache(ttl_seconds=int(settings.MARKET_DATA_BARS_TTL_SECONDS))
        # Composite-level fundamentals cache wraps the primary-then-yfinance
        # chain so neither backend is re-hammered within the TTL window,
        # regardless of which source produced the final dict.
        self._fundamentals_cache = _FundamentalsCache(
            ttl_seconds=int(settings.FUNDAMENTALS_CACHE_TTL_SECONDS),
            neg_ttl_seconds=int(settings.FUNDAMENTALS_NEG_CACHE_TTL_SECONDS),
            jitter=True,
        )
        # Same TTLs for get_dividends (dividend history is as slow-moving as
        # the fundamentals it feeds).
        self._dividends_cache = _FundamentalsCache(
            ttl_seconds=int(settings.FUNDAMENTALS_CACHE_TTL_SECONDS),
            neg_ttl_seconds=int(settings.FUNDAMENTALS_NEG_CACHE_TTL_SECONDS),
            jitter=True,
        )
        self._quote_provider: MarketDataProvider = self._select_quote_provider()
        # Two-gate capability convention: MARKET_DATA_PROVIDER=fmp selects
        # FMPProvider as the underlying object, but FMP_QUOTES_ENABLED /
        # FMP_BARS_ENABLED each independently gate whether it actually SERVES
        # quotes vs. bars (they are separate settings on purpose -- an
        # operator may want FMP fundamentals live while quotes/bars stay on
        # the incumbent path). Pre-resolve once what serves a call whose gate
        # is off -- the exact same yfinance default the
        # non-FMP branch below would have produced -- so
        # _effective_quote_provider / _effective_bars_provider don't
        # reconstruct a provider on every call. None when MARKET_DATA_PROVIDER
        # isn't 'fmp' (the overwhelmingly common case): no wasted work.
        self._default_quote_provider: Optional[MarketDataProvider] = (
            self._select_default_quote_provider()
            if isinstance(self._quote_provider, FMPProvider)
            else None
        )
        # Fundamentals source: Yahoo-derived statement engine (primary), raw
        # yfinance .info when FUNDAMENTALS_SOURCE=yfinance_info, or FMP when
        # FUNDAMENTALS_SOURCE=fmp. FMP_API_KEY being set is NEVER sufficient
        # on its own -- an explicit FUNDAMENTALS_SOURCE=fmp is required, so
        # adding the key for one feed (e.g. the analyst feed) can never
        # silently change what every valuation metric is computed from.
        src = (settings.FUNDAMENTALS_SOURCE or "yahoo").strip().lower()
        if src == "fmp":
            fmp_key = (getattr(settings, "FMP_API_KEY", None) or "").strip()
            if not fmp_key:
                logger.warning(
                    "MarketData: FUNDAMENTALS_SOURCE=fmp but FMP_API_KEY is not "
                    "set -- falling back to the default fundamentals provider "
                    "(Yahoo-derived statement engine) for this entire process. "
                    "Add FMP_API_KEY to .env to restore FMP as primary."
                )
                self._fundamentals_provider = self._select_default_fundamentals_provider()
            elif isinstance(self._quote_provider, FMPProvider):
                # One FMPProvider for quotes and fundamentals (batch review 24
                # br001): its quote memo, in-flight table, static-endpoint and
                # bars caches are per instance, so with two the fundamentals
                # refresh never saw a marking/advisory quote, nor they its.
                self._fundamentals_provider = self._quote_provider
            else:
                self._fundamentals_provider = FMPProvider(api_key=fmp_key)
        else:
            self._fundamentals_provider = self._select_default_fundamentals_provider(src)
        # Same pre-resolution as _default_quote_provider above, for the
        # independent FMP_FUNDAMENTALS_ENABLED gate.
        self._default_fundamentals_provider: Optional[MarketDataProvider] = (
            self._select_default_fundamentals_provider()
            if isinstance(self._fundamentals_provider, FMPProvider)
            else None
        )
        # Log startup banner once
        self._log_startup_banner()

    # ------------------------------------------------------------------
    # Provider selection
    # ------------------------------------------------------------------

    def _select_quote_provider(self) -> MarketDataProvider:
        explicit = (settings.MARKET_DATA_PROVIDER or "").strip().lower()

        # FMP is selected ONLY by an explicit MARKET_DATA_PROVIDER=fmp — never
        # by FMP_API_KEY's mere presence. This is deliberate:
        # an operator adding FMP_API_KEY to light up the analyst/earnings
        # diagnostic feeds must never silently have their quote/bars source
        # change underneath them.
        if explicit == "fmp":
            fmp_key = (getattr(settings, "FMP_API_KEY", None) or "").strip()
            if not fmp_key:
                logger.warning(
                    "MarketData: MARKET_DATA_PROVIDER=fmp but FMP_API_KEY is not "
                    "set -- falling back to the default quote/bars provider "
                    "(yfinance) for this entire process. "
                    "Add FMP_API_KEY to .env to restore FMP as primary."
                )
                return self._select_default_quote_provider()
            provider = FMPProvider(api_key=fmp_key)
            variant = str(
                getattr(settings, "FMP_BARS_ADJUSTMENT", "dividend-adjusted")
                or "dividend-adjusted"
            )
            logger.info(
                "MarketData: MARKET_DATA_PROVIDER=fmp selected -- "
                "FMP_BARS_ADJUSTMENT=%r is the active daily-bars variant. "
                "Note this selects the FMPProvider OBJECT; whether it actually "
                "SERVES quotes/bars still depends on FMP_QUOTES_ENABLED / "
                "FMP_BARS_ENABLED respectively (see _log_startup_banner below "
                "for what's really active). Reminder: scripts/verify_fmp_bars.py "
                "should have been run and PASSED (max abs relative close diff "
                "< 1e-4 across KO/JNJ/AAPL) before FMP_BARS_ENABLED is set in a "
                "live environment -- an adjustment-convention mismatch corrupts "
                "every return series, indicator, GARCH fit and backtest "
                "PLAUSIBLY, without failing loudly.",
                variant,
            )
            return provider

        return self._select_default_quote_provider(explicit)

    def _select_default_quote_provider(self, explicit: str = "") -> MarketDataProvider:
        """The non-FMP ladder: yfinance, with no ``'fmp'`` branch.

        Two call sites: (1) :meth:`_select_quote_provider`, which passes the
        REAL ``MARKET_DATA_PROVIDER`` value through once it has already ruled
        out ``'fmp'`` (so an unknown value still raises). (2) ``__init__``,
        with the default empty-string argument, to pre-resolve what should
        serve a call when ``MARKET_DATA_PROVIDER=fmp`` but the specific
        capability gate (``FMP_QUOTES_ENABLED`` / ``FMP_BARS_ENABLED``) is
        off. ``'alpaca'`` was removed 2026-09-30 and is now an unknown value.
        """
        if explicit == "yfinance" or not explicit:
            return YFinanceProvider()

        raise RuntimeError(
            f"Unknown MARKET_DATA_PROVIDER value: {explicit!r}.  "
            "Valid values: 'fmp', 'yfinance' ('alpaca' was removed 2026-09-30)."
        )

    def _select_default_fundamentals_provider(self, src: str = "") -> MarketDataProvider:
        """The Yahoo-or-yfinance_info ladder, with no ``'fmp'`` branch.

        Same two-call-site pattern as :meth:`_select_default_quote_provider`:
        called from ``__init__``'s main fundamentals-selection branch with
        the real ``FUNDAMENTALS_SOURCE`` value (once ``'fmp'`` has already
        been ruled out), and again with the default empty-string argument to
        pre-resolve the ``FMP_FUNDAMENTALS_ENABLED``-off fallback.
        """
        if src == "yfinance_info":
            return YFinanceProvider()
        return YahooFundamentalsProvider()

    # ------------------------------------------------------------------
    # Effective-provider resolution (the FMP_*_ENABLED capability gates)
    # ------------------------------------------------------------------
    #
    # self._quote_provider / self._fundamentals_provider reflect PROVIDER
    # SELECTION (MARKET_DATA_PROVIDER / FUNDAMENTALS_SOURCE) only. When either
    # is an FMPProvider, whether it actually SERVES a given capability is a
    # second, independent decision -- FMP_QUOTES_ENABLED / FMP_BARS_ENABLED /
    # FMP_FUNDAMENTALS_ENABLED. The three properties below are the single
    # place that combines "which provider was selected" with "is this
    # specific capability's gate on", and everything else (get_latest_quote,
    # get_intraday_bars, get_fundamentals, the startup banner, and the
    # is_realtime/quote_source/source_name accessors) reads through them
    # rather than re-deriving the same logic in five places.
    #
    # getattr(self, "_quote_provider", None) (not a direct attribute read) is
    # deliberate: CompositeProvider is constructed via __new__ in some test
    # fixtures, which never run __init__ and so never set these attributes.

    @property
    def _effective_quote_provider(self) -> Optional[MarketDataProvider]:
        """Provider that actually serves ``get_latest_quote`` right now."""
        provider = getattr(self, "_quote_provider", None)
        if isinstance(provider, FMPProvider) and not bool(
            getattr(settings, "FMP_QUOTES_ENABLED", False)
        ):
            return getattr(self, "_default_quote_provider", None) or provider
        return provider

    def peek_recent_fmp_quote(self, symbol: str) -> Optional[Tuple[Any, float]]:
        """The cycle's own recent FMP ``/quote`` answer for ``symbol``
        (``(raw payload, fetched_at)``), or None.

        Only inside a pipeline cycle (the reuse window,
        :func:`current_quote_reuse_seconds`, is above zero there and 0
        everywhere else) and only when FMP actually serves quotes (the
        ``FMP_QUOTES_ENABLED`` gate). Read only: never makes a request. The
        caller applies its own validity and freshness rules to the payload."""
        window = current_quote_reuse_seconds()
        if window <= 0:
            return None
        provider = self._effective_quote_provider
        if not isinstance(provider, FMPProvider):
            return None
        try:
            return provider.peek_quote_payload(symbol, window)
        except Exception as exc:  # noqa: BLE001 -- a peek never breaks the caller
            logger.debug("CompositeProvider: quote memo peek for %s failed: %s", symbol, exc)
            return None

    @property
    def _effective_bars_provider(self) -> Optional[MarketDataProvider]:
        """Provider that actually serves ``get_intraday_bars`` right now.

        Independent of :attr:`_effective_quote_provider` — the same
        underlying ``self._quote_provider`` object can serve bars via FMP
        while quotes fall back to the incumbent path, or vice versa, since
        ``FMP_QUOTES_ENABLED`` and ``FMP_BARS_ENABLED`` are separate gates.
        """
        provider = getattr(self, "_quote_provider", None)
        if isinstance(provider, FMPProvider) and not bool(
            getattr(settings, "FMP_BARS_ENABLED", False)
        ):
            return getattr(self, "_default_quote_provider", None) or provider
        return provider

    @property
    def _effective_fundamentals_provider(self) -> Optional[MarketDataProvider]:
        """Provider that actually serves ``get_fundamentals`` right now."""
        provider = getattr(self, "_fundamentals_provider", None)
        if isinstance(provider, FMPProvider) and not bool(
            getattr(settings, "FMP_FUNDAMENTALS_ENABLED", False)
        ):
            return getattr(self, "_default_fundamentals_provider", None) or provider
        return provider

    def _log_startup_banner(self) -> None:
        # Read the provenance off the selected providers' class attributes
        # rather than isinstance-ing against a fixed list of classes: an
        # isinstance ladder silently mislabels any backend it doesn't know
        # about, and this banner is the operator's first (often only) look at
        # which source a run is actually using. Reads the EFFECTIVE providers
        # (not self._quote_provider/_fundamentals_provider directly) so the
        # banner never claims FMP is active for a capability whose
        # FMP_*_ENABLED gate is actually off.
        quote_provider = self._effective_quote_provider
        bars_provider = self._effective_bars_provider
        fundamentals_provider = self._effective_fundamentals_provider

        is_realtime = bool(getattr(quote_provider, "IS_REALTIME", False))
        quote_source = str(getattr(quote_provider, "SOURCE", "unknown"))
        bars_source = str(getattr(bars_provider, "SOURCE", "unknown"))
        latency_note = "real-time" if is_realtime else "delayed (unofficial)"
        fundamentals_note = str(getattr(fundamentals_provider, "SOURCE", "unknown"))

        if quote_source == bars_source:
            # The common case, including every pre-existing config: quotes
            # and bars come from the same backend. Wording unchanged from
            # before the capability gates existed.
            logger.info(
                "MarketData: quotes/bars via %s [source=%s, %s]; fundamentals via %s",
                type(quote_provider).__name__, quote_source, latency_note, fundamentals_note,
            )
        else:
            # MARKET_DATA_PROVIDER=fmp with only one of FMP_QUOTES_ENABLED /
            # FMP_BARS_ENABLED set -- quotes and bars now genuinely come from
            # different backends and must be reported separately rather than
            # claiming a single unified source.
            logger.info(
                "MarketData: quotes via %s [source=%s, %s]; bars via %s [source=%s]; "
                "fundamentals via %s",
                type(quote_provider).__name__, quote_source, latency_note,
                type(bars_provider).__name__, bars_source, fundamentals_note,
            )

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def get_latest_quote(self, symbol: str) -> Quote:
        """Return a cached or freshly-fetched Quote for ``symbol``.

        The in-process TTL cache (default 30 s) prevents redundant network
        calls within a single refresh cycle.  Raises ``MarketDataError`` on
        provider failure.
        """
        sym = symbol.upper()

        cached = self._cache.get(sym)
        if cached is not None:
            logger.debug("CompositeProvider: quote cache HIT for %s.", sym)
            return cached
        logger.debug("CompositeProvider: quote cache MISS for %s; fetching live.", sym)

        provider = self._effective_quote_provider
        if isinstance(provider, FMPProvider):
            if self._cache.none_current(sym):
                raise FrozenQuoteUnavailable(f"No current quote for {sym} (FMP quote frozen)")
            quote = self._get_quote_via_fmp_chain(sym)
        else:
            # ORIGINAL PATH — byte-identical to pre-FMP behavior when
            # MARKET_DATA_PROVIDER isn't 'fmp'. Also reached when it IS 'fmp'
            # but FMP_QUOTES_ENABLED is off, in which case `provider` is the
            # pre-resolved default (self._default_quote_provider), not
            # self._quote_provider -- so this still correctly serves from
            # yfinance rather than ever calling into FMP.
            quote = provider.get_latest_quote(sym)
        self._cache.put(quote)

        try:
            from settings import settings as _settings
            if bool(getattr(_settings, "MARKET_DATA_LATENCY_TRACKING_ENABLED", False)):
                import market_data_latency

                # A quote re-served from the FMP memo is not a vendor sample:
                # its age is reuse age, not feed latency (br005).
                if not getattr(quote, "reused", False):
                    market_data_latency.record_quote_latency(
                        sym, quote.source, quote.timestamp, quote.is_stale
                    )
        except Exception as exc:  # noqa: BLE001 — best-effort, never blocks a quote fetch
            logger.debug("CompositeProvider: latency sample write failed (non-critical): %s", exc)

        return quote

    def get_quotes_batch(self, symbols: List[str]) -> Dict[str, Quote]:
        """Bulk quote resolution for a whole symbol universe in as few
        network round-trips as possible (F6, docs/
        module_efficiency_redundancy_audit.md).

        Cache-first per symbol (the same TTL cache ``get_latest_quote`` uses
        — a symbol already fetched this cycle costs nothing here either),
        then ONE delegated batch call for every cache miss via
        ``self._effective_quote_provider.get_quotes_batch(...)`` — which
        resolves to ``FMPProvider``'s real ``/batch-quote`` override when FMP
        is the active provider, or the ABC's per-symbol-loop default
        otherwise (yfinance — no worse than today's manual loop, but
        centralized instead of re-implemented at every call site).

        Disclosed scope boundary, not a silent gap: unlike
        ``get_latest_quote``, this method does NOT record per-symbol latency samples. Both are tied to
        single-symbol *display-freshness* semantics (a live single-quote
        view wanting the freshest possible tick); this method's callers
        (portfolio-wide risk/scenario calculations resolving spot prices for
        many tickers at once) do not need microsecond WS freshness, and
        instrumenting a bulk fetch with N synthetic per-symbol latency
        samples would misrepresent what was actually N/batch_size real
        network calls, not N real ones.

        Per-symbol fallback for a still-missing FMP result (fixed 2026-09):
        ``FMPProvider.get_quotes_batch``'s own dead-letter contract drops a
        symbol from its response both when the WHOLE request fails
        (network error, cooldown open -- see ``docs/module_efficiency_
        redundancy_audit.md``'s deliberate "don't retry N individual FMP
        calls" rationale for THAT case) and, independently, when FMP's
        ``/batch-quote`` response simply omits one row for a symbol its
        ``/quote`` endpoint (or a fallback provider) can still resolve --
        e.g. a thinly-covered small-cap/BDC ticker. ``get_latest_quote``
        already has an yfinance fallback chain for exactly this
        (``_get_quote_via_fmp_chain``); a symbol still missing after the
        batch call is retried through that SAME chain, one symbol at a
        time (bounded by how many symbols this call ever passes -- this
        method's real callers are position-count/quick-trade sized, never
        a full-universe fan-out). When the WHOLE batch came back empty the
        retry skips FMP and starts at the yfinance tail, so a total
        FMP failure never turns into N extra single-symbol FMP requests;
        FMP's /quote is only retried for rows a successful batch omitted. Dead-lettered per symbol (CONSTRAINT #6): a
        fallback failure for one symbol never blanks the rest of a
        genuinely mixed-result batch.
        """
        if not symbols:
            return {}
        upper_symbols = [s.upper() for s in symbols]
        out = QuoteBatch()
        missing: List[str] = []
        provider = self._effective_quote_provider
        is_fmp = isinstance(provider, FMPProvider)
        for sym in upper_symbols:
            cached = self._cache.get(sym)
            if cached is not None:
                out[sym] = cached
            elif is_fmp and self._cache.none_current(sym):
                out.frozen_unavailable.add(sym)
            else:
                missing.append(sym)

        if missing:
            if is_fmp:
                provider._ensure_local_caches()
                provider._quote_tls.shared_cache = self._cache
            try:
                fetched = provider.get_quotes_batch(missing)
            finally:
                if is_fmp:
                    provider._quote_tls.shared_cache = None
            # Symbols FMP's per-symbol pass answered with no usable price: a
            # second FMP /quote seconds later returns the same answer (FMP PR 8).
            unusable = (
                provider.take_unusable_quotes() if isinstance(provider, FMPProvider) else set()
            )
            frozen = (
                provider.take_frozen_quotes() if isinstance(provider, FMPProvider) else set()
            )
            for sym, quote in fetched.items():
                # The FMP pass already stored each quote as it arrived (or
                # served it from this cache); storing it again would restart
                # its TTL and let a cached quote outlive it.
                if self._cache.get(quote.symbol) is not quote:
                    self._cache.put(quote)
                out[sym.upper()] = quote

            if isinstance(provider, FMPProvider):
                still_missing = [s for s in missing if s.upper() not in out]
                # A partial batch (FMP answered but omitted a row) may still
                # resolve via FMP's single-symbol /quote, so keep FMP in the
                # chain. A WHOLE-batch failure (nothing fetched) means FMP is
                # down or rate-limiting: go straight to yfinance
                # instead of issuing N more FMP requests.
                include_fmp = bool(fetched) or bool(frozen)
                for sym in still_missing:
                    is_frozen = sym.upper() in frozen
                    try:
                        quote = self._get_quote_via_fmp_chain(
                            sym,
                            include_primary=include_fmp and not is_frozen
                            and sym.upper() not in unusable,
                            **({"require_current": True} if is_frozen else {}),
                        )
                    except MarketDataError as exc:
                        if isinstance(exc, FrozenQuoteUnavailable):
                            out.frozen_unavailable.add(sym.upper())
                        logger.warning(
                            "CompositeProvider: batch fallback chain also "
                            "failed for %s (%s); leaving it out of the "
                            "batch result.", sym, exc,
                        )
                        continue
                    self._cache.put(quote)
                    out[sym.upper()] = quote

        return out

    def get_intraday_bars(
        self, symbol: str, lookback_days: int = 252, interval: str = "1d"
    ) -> pd.DataFrame:
        """Return OHLCV bars for the last ``lookback_days`` days.

        ``interval="1d"`` (default) is unchanged daily-resolution behavior;
        the shape is identical to ``DataEngine.fetch_technical_raw()`` so all
        downstream processing_engine / forecasting_engine code runs unchanged.
        ``interval="1h"`` is an opt-in hourly-resolution fetch (see
        ``settings.EXCURSION_INTRADAY_ENABLED``) — not consumed by the
        standard technical/forecasting pipeline, only by callers that
        explicitly request it (e.g. ``evaluation_engine.calculate_edge_ratio``).

        The result is cached in-process for ``MARKET_DATA_BARS_TTL_SECONDS``
        (default 300 s) keyed by ``(symbol, lookback_days, interval)`` so
        repeated requests within a single refresh cycle don't re-hit the
        network; the cache returns a defensive copy and never persists to disk.

        Raises ``MarketDataError`` on provider failure.
        """
        sym = symbol.upper()

        # Lazy-init for instances constructed via ``__new__`` (test fixtures).
        if not hasattr(self, "_bars_cache"):
            self._bars_cache = _BarsCache(
                ttl_seconds=int(settings.MARKET_DATA_BARS_TTL_SECONDS)
            )

        cached = self._bars_cache.get(sym, lookback_days, interval)
        if cached is not None:
            logger.debug(
                "CompositeProvider: bars cache HIT for %s (lookback=%d, interval=%s).",
                sym, lookback_days, interval,
            )
            return cached
        logger.debug(
            "CompositeProvider: bars cache MISS for %s (lookback=%d, interval=%s); fetching live.",
            sym, lookback_days, interval,
        )

        provider = self._effective_bars_provider
        if isinstance(provider, FMPProvider):
            bars = self._get_bars_via_fmp_chain(sym, lookback_days, interval)
        else:
            # ORIGINAL PATH — byte-identical to pre-FMP behavior when
            # MARKET_DATA_PROVIDER isn't 'fmp'. Also reached when it IS 'fmp'
            # but FMP_BARS_ENABLED is off (independent of FMP_QUOTES_ENABLED
            # -- see _effective_bars_provider), in which case `provider` is
            # the pre-resolved default, never FMP.
            bars = provider.get_intraday_bars(
                symbol=sym, lookback_days=lookback_days, interval=interval
            )
            _stamp_bars_source(bars, provider)
        self._bars_cache.put(sym, lookback_days, bars, interval)
        return bars

    def _build_fmp_fallback_tail(self) -> List[MarketDataProvider]:
        """Build the [YFinanceProvider] tail shared by the quote and bars FMP
        fallback chains, honoring ``FMP_FALLBACK_ENABLED``.

        Returns an empty list when ``settings.FMP_FALLBACK_ENABLED`` is
        ``False`` — the caller's chain then collapses to ``[FMPProvider]``
        only, and a primary failure propagates as ``MarketDataError`` with no
        fallback attempted.
        """
        tail: List[MarketDataProvider] = []
        if not bool(getattr(settings, "FMP_FALLBACK_ENABLED", True)):
            return tail
        tail.append(YFinanceProvider())
        return tail

    def _get_quote_via_fmp_chain(
        self, sym: str, *, include_primary: bool = True, require_current: bool = False
    ) -> Quote:
        """Ordered-chain quote fetch used ONLY when ``self._quote_provider``
        is an ``FMPProvider`` (i.e. ``MARKET_DATA_PROVIDER=fmp``).

        Chain: ``[FMPProvider, YFinanceProvider]``, unless ``settings.FMP_FALLBACK_ENABLED`` is
        ``False``, in which case the chain is ``[FMPProvider]`` only and a
        primary failure propagates as ``MarketDataError`` with no fallback
        attempted — the sibling of
        :meth:`_get_fundamentals_via_fmp_chain`, mirrored exactly.

        ``Quote.source`` already carries per-quote provenance (unlike the
        fundamentals dict, which needs a synthetic ``"_source"`` key bolted
        on), so the winning provider's own ``Quote`` is returned as-is. The
        module-level ``_PROVIDER_SERVE_COUNTS[("quote", source)]`` counter is
        bumped on success. Every fallback step logs a WARNING naming the
        provider, the symbol, and the exception — never DEBUG/INFO — so a
        silent fallback can never masquerade as success. The one exception is a
        frozen FMP quote, which the frozen-quote report already warns about once
        a day per symbol.

        A frozen FMP quote (:class:`FMPQuoteFrozen`, or ``require_current`` from
        the batch that found it) holds every substitute to the same age rule:
        an older or undated one is no quote (CONSTRAINT #4), and that answer is
        remembered for the quote TTL.
        """
        # include_primary=False skips FMP itself and goes straight to the
        # fallback tail -- used by get_quotes_batch after a WHOLE-batch FMP
        # failure, where re-hitting FMP's /quote once per symbol would add N
        # requests to an already failing/rate-limited host.
        chain: List[MarketDataProvider] = [self._quote_provider] if include_primary else []
        chain.extend(self._build_fmp_fallback_tail())

        last_exc: Optional[BaseException] = None
        for provider in chain:
            source = str(getattr(provider, "SOURCE", type(provider).__name__.lower()))
            try:
                quote = provider.get_latest_quote(sym)
            except FMPQuoteFrozen as exc:
                require_current, last_exc = True, exc
                logger.debug("CompositeProvider: %s; trying next in chain.", exc)
                continue
            except Exception as exc:  # defense-in-depth; providers already dead-letter internally
                last_exc = exc
                logger.warning(
                    "CompositeProvider: quote provider %s raised for %s (%s); "
                    "trying next in chain.",
                    source, sym, exc,
                )
                continue
            if require_current:
                stale = FMPProvider._frozen_reason(quote)
                if stale is not None:
                    last_exc = MarketDataError(f"{source} quote is not current either: {stale}")
                    logger.warning("CompositeProvider: %s: %s.", sym, last_exc)
                    continue
                quote = _dc_replace(quote, replaces_frozen=True)
            _bump_provider_serve_count("quote", source)
            return quote

        error: type = MarketDataError
        if require_current:
            self._cache.put_none_current(sym)
            error = FrozenQuoteUnavailable
        raise error(
            f"All quote providers in the FMP fallback chain failed for {sym}: {last_exc}"
        ) from last_exc

    def _get_bars_via_fmp_chain(
        self, sym: str, lookback_days: int, interval: str
    ) -> pd.DataFrame:
        """Ordered-chain bars fetch — the sibling of
        :meth:`_get_quote_via_fmp_chain`, same chain and same
        ``FMP_FALLBACK_ENABLED`` gate, used ONLY when ``self._quote_provider``
        is an ``FMPProvider``.

        Bars have no per-row source field, so the winning provider's
        ``SOURCE`` is stamped on the returned frame as ``bars.attrs["source"]``
        (the analogue of ``Quote.source`` / the fundamentals dict's
        ``"_source"`` key; ``data/historical_store.py`` stores it as
        ``price_bars.source``), alongside
        ``_PROVIDER_SERVE_COUNTS[("bars", source)]`` and the WARNING logged on
        every fallback step. ``_BarsCache`` copies keep ``attrs``.

        **Frozen primary (daily bars only).** FMP can answer with a NON-EMPTY
        frame that stopped updating (a symbol-level vendor freeze: ET's
        frame ended on 2026-11-11 for days). When the chain has a fallback
        tail (``FMP_FALLBACK_ENABLED``) and FMP's daily frame leaves MORE
        than ``_PRIMARY_BARS_STALE_SESSIONS`` completed NYSE sessions missing
        (``data.historical_store._completed_sessions_after``, the store's own
        NYSE calendar and clock seam), it is treated as a failed fetch and
        the next provider is tried. A fallback frame is used only when its
        last bar is STRICTLY later than FMP's; it then replaces FMP's frame
        WHOLE for this call (never a yfinance tail spliced onto FMP history:
        each vendor back-adjusts from its own last bar, so a distribution in
        the gap would put a fake return step at the seam). It is stamped
        ``attrs["source"] = "yfinance"`` plus
        ``attrs[SUBSTITUTED_BARS_ATTR]`` (the frozen primary and both last-bar
        dates), which makes ``HistoricalStore`` serve it without persisting
        it. One WARNING names the symbol and both last bars. When no
        fallback is fresher (or every fallback fails), FMP's own frame is
        returned unchanged -- the store keeps reporting it as stale, since
        a frozen frame can also be a genuine halt. With the fallback tail
        disabled, or for intraday intervals, nothing here changes.

        **Primary and skip stamps (PR 1b).** Every frame returned here also
        carries ``attrs[BARS_PRIMARY_ATTR]`` (the primary's ``SOURCE``,
        ``"fmp"``), and a frame a fallback served carries
        ``attrs[PRIMARY_SKIP_ATTR]``: why FMP was passed over
        (:func:`_primary_bars_skip_reason`: ``no_data``, ``value_refused``,
        ``outage``, ``error``; ``frozen`` for a substitute).
        ``HistoricalStore`` stores a non-primary frame only for ``no_data``
        (a literal ``[]``) or ``value_refused`` (a ``dead_param_value``
        skip); any other is served and never stored.
        """
        from data.historical_store import (
            BARS_PRIMARY_ATTR,
            PRIMARY_SKIP_ATTR,
            SUBSTITUTED_BARS_ATTR,
        )

        primary = self._quote_provider
        chain: List[MarketDataProvider] = [primary]
        tail = self._build_fmp_fallback_tail()
        chain.extend(tail)
        check_primary_staleness = bool(tail) and interval == "1d"
        primary_source = str(getattr(primary, "SOURCE", type(primary).__name__.lower()))
        # Why the chain moved past the primary (PR 1b): stamped on a frame a
        # fallback serves, so the bar store can tell "FMP has no data for this
        # symbol" (storable) from an outage or an error (served, never stored).
        primary_skip: Optional[str] = None

        def _stamp(frame: pd.DataFrame, served_by: MarketDataProvider) -> None:
            _stamp_bars_source(frame, served_by)
            if not isinstance(frame, pd.DataFrame):
                return
            frame.attrs[BARS_PRIMARY_ATTR] = primary_source
            if served_by is primary:
                frame.attrs.pop(PRIMARY_SKIP_ATTR, None)
            else:
                frame.attrs[PRIMARY_SKIP_ATTR] = primary_skip or "error"

        last_exc: Optional[BaseException] = None
        # (bars, provider, source, last bar day) of a primary frame judged
        # frozen, kept so it can still be served when no fallback is fresher.
        stale_primary: Optional[Tuple[pd.DataFrame, Any, str, pd.Timestamp]] = None
        for provider in chain:
            source = str(getattr(provider, "SOURCE", type(provider).__name__.lower()))
            try:
                bars = provider.get_intraday_bars(
                    symbol=sym, lookback_days=lookback_days, interval=interval
                )
            except Exception as exc:  # defense-in-depth; providers already dead-letter internally
                last_exc = exc
                if provider is primary:
                    primary_skip = _primary_bars_skip_reason(exc)
                logger.warning(
                    "CompositeProvider: bars provider %s raised for %s (%s); "
                    "trying next in chain.",
                    source, sym, exc,
                )
                continue

            if check_primary_staleness and provider is primary:
                last_day, missing = _primary_bars_staleness(bars)
                if (
                    last_day is not None and missing is not None
                    and missing > _PRIMARY_BARS_STALE_SESSIONS
                ):
                    logger.info(
                        "CompositeProvider: bars provider %s answered %s with a "
                        "frame whose last bar (%s) leaves %d completed NYSE "
                        "session(s) missing (> %d); trying next in chain for a "
                        "fresher whole frame.",
                        source, sym, last_day.date(), missing,
                        _PRIMARY_BARS_STALE_SESSIONS,
                    )
                    stale_primary = (bars, provider, source, last_day)
                    primary_skip = "frozen"
                    continue

            if stale_primary is not None:
                _p_bars, _p_provider, p_source, p_last = stale_primary
                cand_last = _last_bar_day(bars)
                if cand_last is None or cand_last <= p_last:
                    logger.info(
                        "CompositeProvider: bars provider %s's frame for %s ends "
                        "%s, not later than %s's %s; not substituting.",
                        source, sym,
                        cand_last.date() if cand_last is not None else "n/a",
                        p_source, p_last.date(),
                    )
                    continue
                # NOTE: no same-instrument overlap check is made here (does
                # yfinance's frame agree with FMP's on the dates both cover?).
                # The substitute is served for this call only and never
                # stored, so a mismatch cannot reach price_bars; that check is
                # deferred to the PR that persists substitutes (after the
                # 30/30 feature-freeze gate).
                _bump_provider_serve_count("bars", source)
                _stamp(bars, provider)
                bars.attrs[SUBSTITUTED_BARS_ATTR] = {
                    "primary_source": p_source,
                    "primary_last_bar_date": p_last.strftime("%Y-%m-%d"),
                    "served_last_bar_date": cand_last.strftime("%Y-%m-%d"),
                }
                # One WARNING per (symbol, both last bars) per process: the
                # bar store re-requests the full window after a small top-up,
                # and a freeze lasts days, so repeats of the same substitution
                # log at INFO.
                level = (
                    logging.WARNING
                    if _first_substitution_report(sym, p_last, cand_last)
                    else logging.INFO
                )
                logger.log(
                    level,
                    "CompositeProvider: %s bars for %s are frozen (last bar %s); "
                    "serving the WHOLE %s frame instead (last bar %s) for this "
                    "call -- not spliced onto %s history and not persisted to "
                    "price_bars.",
                    p_source, sym, p_last.date(), source, cand_last.date(), p_source,
                )
                return bars

            _bump_provider_serve_count("bars", source)
            _stamp(bars, provider)
            return bars

        if stale_primary is not None:
            bars, provider, source, last_day = stale_primary
            logger.warning(
                "CompositeProvider: %s bars for %s are frozen (last bar %s) and "
                "no fallback provider served a fresher frame (%s); keeping the "
                "%s frame, which the bar store reports as stale (it may be a "
                "genuine trading halt).",
                source, sym, last_day.date(),
                f"last error: {last_exc}" if last_exc is not None else "none fresher",
                source,
            )
            _bump_provider_serve_count("bars", source)
            _stamp(bars, provider)
            return bars

        raise MarketDataError(
            f"All bars providers in the FMP fallback chain failed for {sym}: {last_exc}"
        ) from last_exc

    def _fundamentals_fallback_chain(self) -> List[MarketDataProvider]:
        """The Yahoo-derived and yfinance fallbacks, built once per provider.

        They used to be rebuilt on every fundamentals call, so the Yahoo
        provider's SPY-returns cache never hit: each symbol that fell back
        re-downloaded SPY history (codebase review 2026-11-22).
        """
        chain = getattr(self, "_fundamentals_fallbacks", None)
        if chain is None:
            chain = [YahooFundamentalsProvider(), YFinanceProvider()]
            self._fundamentals_fallbacks = chain
        return list(chain)

    def _get_fundamentals_via_fmp_chain(self, sym: str) -> Dict[str, Any]:
        """Ordered-chain fundamentals fetch used ONLY when
        ``self._fundamentals_provider`` is an ``FMPProvider`` (i.e.
        ``FUNDAMENTALS_SOURCE=fmp``).

        Chain: ``[FMPProvider, YahooFundamentalsProvider, YFinanceProvider]``,
        unless ``settings.FMP_FALLBACK_ENABLED`` is ``False``, in which case
        the chain is ``[FMPProvider]`` only and a primary failure/empty
        result returns ``{}`` with no fallback attempted.

        The first provider to return a non-empty dict wins; before returning,
        the dict is tagged ``fund["_source"] = provider.SOURCE`` (per-response
        provenance — see ``data/historical_store.py::_source_name``) and the
        module-level ``_PROVIDER_SERVE_COUNTS[("fundamentals", source)]``
        counter is incremented. Every fallback step logs a WARNING naming the
        provider, the symbol, and the reason (not debug/info) so a silent
        fallback can never masquerade as success.
        """
        chain: List[MarketDataProvider] = [self._fundamentals_provider]
        if bool(getattr(settings, "FMP_FALLBACK_ENABLED", True)):
            chain.extend(self._fundamentals_fallback_chain())

        for provider in chain:
            source = str(getattr(provider, "SOURCE", type(provider).__name__.lower()))
            try:
                fund = provider.get_fundamentals(sym) or {}
            except Exception as exc:  # defense-in-depth; providers already dead-letter internally
                logger.warning(
                    "CompositeProvider: fundamentals provider %s raised for %s "
                    "(%s); trying next in chain.",
                    source, sym, exc,
                )
                continue
            if fund and not fundamentals_payload_is_all_nan(fund):
                tagged = dict(fund)
                tagged["_source"] = source
                _bump_provider_serve_count("fundamentals", source)
                return tagged
            logger.warning(
                "CompositeProvider: fundamentals provider %s returned nothing "
                "for %s (%s); trying next in chain.",
                source, sym, "empty" if not fund else "every numeric field NaN",
            )
        return {}

    def get_fundamentals(self, symbol: str) -> Dict[str, Any]:
        """Return fundamental metrics shaped as a yfinance .info dict.

        Source priority depends on ``FUNDAMENTALS_SOURCE``:

        * **Default (``"yahoo"``) or ``"yfinance_info"``** — BYTE-IDENTICAL to
          pre-FMP behavior: the Yahoo-derived statement-computed engine (or
          raw yfinance ``.info`` when ``FUNDAMENTALS_SOURCE=yfinance_info``) →
          raw yfinance ``.info`` emergency fallback when the primary returns
          nothing. This branch's code is untouched by the FMP integration.
        * **``"fmp"``** — an ordered chain via
          :meth:`_get_fundamentals_via_fmp_chain`: FMP → Yahoo → yfinance
          (or FMP-only when ``FMP_FALLBACK_ENABLED=False``).

        Always returns a dict, never raises. Results — including empty dicts
        — are cached for ``FUNDAMENTALS_CACHE_TTL_SECONDS`` (default 6h) so
        the underlying payloads are not re-fetched within the window.
        """
        # Lazy-init for instances constructed via ``__new__`` (test fixtures).
        if not hasattr(self, "_fundamentals_cache"):
            self._fundamentals_cache = _FundamentalsCache(
                ttl_seconds=int(settings.FUNDAMENTALS_CACHE_TTL_SECONDS),
                neg_ttl_seconds=int(settings.FUNDAMENTALS_NEG_CACHE_TTL_SECONDS),
                jitter=True,
            )

        sym = symbol.upper()

        cached = self._fundamentals_cache.get(sym)
        if cached is not None:
            logger.debug("CompositeProvider: fundamentals cache HIT for %s.", sym)
            return cached
        on_disk = _fund_disk_get(
            sym, _jittered_ttl(sym, int(settings.FUNDAMENTALS_CACHE_TTL_SECONDS))
        )
        if on_disk is not None:
            payload, age = on_disk
            logger.debug("CompositeProvider: fundamentals disk-cache HIT for %s (%.0fs old).", sym, age)
            self._fundamentals_cache.put(sym, payload, age_seconds=age)
            return dict(payload)
        logger.debug("CompositeProvider: fundamentals cache MISS for %s; fetching live.", sym)

        provider = self._effective_fundamentals_provider
        if isinstance(provider, FMPProvider):
            fund = self._get_fundamentals_via_fmp_chain(sym)
        else:
            # ORIGINAL PATH — byte-identical to pre-FMP behavior when
            # FUNDAMENTALS_SOURCE isn't 'fmp'. Untouched on purpose: existing
            # tests pin this exact log wording and the exact returned-dict
            # shape (no "_source" tagging here), and "flag-off is
            # byte-identical" is the single most important invariant of the
            # whole FMP integration. Also reached when FUNDAMENTALS_SOURCE IS
            # 'fmp' but FMP_FUNDAMENTALS_ENABLED is off, in which case
            # `provider` is the pre-resolved default (YahooFundamentalsProvider
            # or YFinanceProvider), never self._fundamentals_provider (FMP).
            fund = provider.get_fundamentals(sym) or {}
            if not fund:
                # emergency fallback to raw yfinance .info (keeps its own
                # dividendYield normalization)
                logger.warning(
                    "CompositeProvider: primary fundamentals provider (%s) returned "
                    "nothing for %s; falling back to raw yfinance .info.",
                    self.source_name, sym,
                )
                fund = YFinanceProvider().get_fundamentals(sym)
                if not fund:
                    logger.warning(
                        "CompositeProvider: yfinance .info fallback also returned "
                        "nothing for %s; caching empty result.", sym,
                    )
        self._fundamentals_cache.put(sym, fund)
        _fund_disk_put(sym, fund)
        return fund

    def get_daily_bars_between(self, symbol: str, start: Any, end: Any) -> pd.DataFrame:
        """Daily OHLCV over the calendar window ``[start, end]`` (both
        inclusive; ``date``/``str``/``Timestamp`` accepted), same shape
        contract as :meth:`get_intraday_bars`.

        For callers that need a historical window rather than "the last N
        trading days" (backtests, the validation harness, the dual-momentum
        allocator), which used to call ``yf.download``/``yf.Ticker().history``
        with ``start``/``end`` directly.

        Chain, when bars are FMP-served (``MARKET_DATA_PROVIDER=fmp`` with
        ``FMP_BARS_ENABLED``, the defaults): ``FMPProvider.get_daily_bars_between``
        (exact window, paginated), then -- only when ``FMP_FALLBACK_ENABLED``
        -- ``YFinanceProvider.get_daily_bars_between`` (a date-bounded
        ``Ticker.history``). Otherwise the effective bars provider alone.
        WARNING per fallback step and the ``("bars", source)`` serve counter,
        like the other chains. Not cached. Raises ``MarketDataError`` when
        every provider fails or the window is empty.
        """
        start_ts = pd.Timestamp(start).normalize()
        end_ts = pd.Timestamp(end).normalize()
        if start_ts.tzinfo is not None:
            start_ts = start_ts.tz_localize(None)
        if end_ts.tzinfo is not None:
            end_ts = end_ts.tz_localize(None)
        if end_ts < start_ts:
            raise MarketDataError(
                f"get_daily_bars_between({symbol}): end {end_ts.date()} is before start {start_ts.date()}"
            )
        sym = symbol.upper()

        def _fetch(provider: Any) -> pd.DataFrame:
            ranged = getattr(provider, "get_daily_bars_between", None)
            if callable(ranged):
                return ranged(sym, start_ts.date(), end_ts.date())
            # A provider without a ranged call (none today): request enough
            # trading days back from today to reach `start` -- ~0.69 per
            # calendar day, padded to 0.75 + 10 -- and slice to the window.
            calendar_days = max(1, (pd.Timestamp(date.today()) - start_ts).days)
            lookback = int(math.ceil(calendar_days * 0.75)) + 10
            bars = provider.get_intraday_bars(symbol=sym, lookback_days=lookback, interval="1d")
            if bars is None or bars.empty:
                raise MarketDataError(f"no daily bars for {sym}")
            window = bars[(bars.index >= start_ts) & (bars.index <= end_ts)]
            if window.empty:
                raise MarketDataError(
                    f"no daily bars for {sym} between {start_ts.date()} and {end_ts.date()}"
                )
            return window

        primary = self._effective_bars_provider
        steps: List[MarketDataProvider] = []
        if isinstance(primary, FMPProvider):
            steps.append(primary)
            steps.extend(self._build_fmp_fallback_tail())
        else:
            steps.append(primary if primary is not None else YFinanceProvider())

        last_exc: Optional[BaseException] = None
        for provider in steps:
            source = str(getattr(provider, "SOURCE", type(provider).__name__.lower()))
            try:
                bars = _fetch(provider)
            except Exception as exc:  # providers raise MarketDataError; defense-in-depth
                last_exc = exc
                logger.warning(
                    "CompositeProvider: bars provider %s raised for %s (%s); "
                    "trying next in chain.",
                    source, sym, exc,
                )
                continue
            _bump_provider_serve_count("bars", source)
            return bars

        raise MarketDataError(
            f"All bars providers failed for {sym} between {start_ts.date()} and "
            f"{end_ts.date()}: {last_exc}"
        ) from last_exc

    def get_dividends(self, symbol: str) -> Optional[pd.Series]:
        """Dividend-per-share history (split-adjusted, tz-naive ascending
        ``DatetimeIndex``), or ``None`` when no provider could answer.

        Chain: ``[FMPProvider, YFinanceProvider]`` when fundamentals are
        FMP-served (``FUNDAMENTALS_SOURCE=fmp`` with ``FMP_FUNDAMENTALS_ENABLED``,
        the defaults), ``[FMPProvider]`` alone when ``FMP_FALLBACK_ENABLED`` is
        ``False``, and ``[YFinanceProvider]`` when the operator configured
        non-FMP fundamentals (the pre-2026-11 behavior of
        ``DataEngine.fetch_fundamentals_raw``). Same observability as the
        other chains: a WARNING per fallback step and the
        ``("dividends", source)`` serve counter on success.

        An empty Series is a real answer ("no dividends reported") and is
        cached for ``FUNDAMENTALS_CACHE_TTL_SECONDS``; ``None`` (every
        provider failed) is cached for ``FUNDAMENTALS_NEG_CACHE_TTL_SECONDS``
        so a failing symbol is not re-requested every cycle. Never raises.
        Callers on the pipeline path should read ``_dividends_series`` from
        an FMP fundamentals dict first (``data_engine._dividends_for``); this
        is the fallback for dicts without one.
        """
        if not hasattr(self, "_dividends_cache"):
            self._dividends_cache = _FundamentalsCache(
                ttl_seconds=int(settings.FUNDAMENTALS_CACHE_TTL_SECONDS),
                neg_ttl_seconds=int(settings.FUNDAMENTALS_NEG_CACHE_TTL_SECONDS),
                jitter=True,
            )
        sym = symbol.upper()
        cached = self._dividends_cache.get(sym)
        if cached is not None:
            series = cached.get("series")
            return series.copy() if isinstance(series, pd.Series) else None

        primary = self._effective_fundamentals_provider
        chain: List[Any] = []
        if isinstance(primary, FMPProvider):
            chain.append(primary)
            if bool(getattr(settings, "FMP_FALLBACK_ENABLED", True)):
                chain.append(YFinanceProvider())
        else:
            chain.append(YFinanceProvider())

        for provider in chain:
            source = str(getattr(provider, "SOURCE", type(provider).__name__.lower()))
            try:
                series = provider.get_dividends(sym)
            except Exception as exc:  # providers raise MarketDataError; defense-in-depth
                logger.warning(
                    "CompositeProvider: dividends provider %s raised for %s (%s); "
                    "trying next in chain.",
                    source, sym, exc,
                )
                continue
            if not isinstance(series, pd.Series):
                logger.warning(
                    "CompositeProvider: dividends provider %s returned nothing "
                    "for %s; trying next in chain.",
                    source, sym,
                )
                continue
            _bump_provider_serve_count("dividends", source)
            self._dividends_cache.put(sym, {"series": series})
            return series.copy()

        self._dividends_cache.put(sym, {})
        return None

    # ------------------------------------------------------------------
    # Convenience accessors
    # ------------------------------------------------------------------

    @property
    def source_name(self) -> str:
        """Provider name string for the active fundamentals source.

        Downstream (e.g. ``data/historical_store.py``) reads this to label the
        provenance of cached fundamentals rows. Reads through
        :attr:`_effective_fundamentals_provider` so this never claims FMP
        when ``FUNDAMENTALS_SOURCE=fmp`` but ``FMP_FUNDAMENTALS_ENABLED`` is
        actually off.
        """
        provider = self._effective_fundamentals_provider
        return getattr(
            provider,
            "source_name",
            type(provider).__name__.lower(),
        )

    @property
    def is_realtime(self) -> bool:
        """True when the active quote provider delivers real-time data.

        Reads the provider's own ``IS_REALTIME`` class attribute rather than
        isinstance-ing against a concrete provider class.

        Reads through :attr:`_effective_quote_provider` (not
        ``self._quote_provider`` directly) so this never claims FMP's
        real-time-ness when ``MARKET_DATA_PROVIDER=fmp`` but
        ``FMP_QUOTES_ENABLED`` is actually off; that property's own
        ``getattr(self, "_quote_provider", None)`` already handles
        ``CompositeProvider`` instances constructed via ``__new__`` in some
        tests (no ``_quote_provider`` assigned by ``__init__``).
        """
        return bool(getattr(self._effective_quote_provider, "IS_REALTIME", False))

    @property
    def quote_source(self) -> str:
        """Provider name string, e.g. "fmp" or "yfinance".

        This string is dashboard / Google Sheet attribution, so it has to be
        the provider's own name and not a two-way guess. The previous
        implementation was a hardcoded two-way ternary. Reads through
        :attr:`_effective_quote_provider` for the same reason as
        :attr:`is_realtime` above.
        """
        return str(getattr(self._effective_quote_provider, "SOURCE", "unknown"))

    def invalidate_quote(self, symbol: str) -> None:
        """Evict a symbol's quote from the TTL cache (e.g. after a fill)."""
        self._cache.invalidate(symbol.upper())

    def clear_quote_cache(self) -> None:
        """Wipe the entire in-process quote cache (e.g. on session restart)."""
        self._cache.clear()

    def invalidate_bars(self, symbol: str) -> None:
        """Evict a symbol's cached bars (all lookback windows) from the TTL cache."""
        if hasattr(self, "_bars_cache"):
            self._bars_cache.invalidate(symbol.upper())

    def clear_bars_cache(self) -> None:
        """Wipe the entire in-process bars cache (e.g. on session restart)."""
        if hasattr(self, "_bars_cache"):
            self._bars_cache.clear()

    def clear_fundamentals_cache(self) -> None:
        """Wipe the in-process fundamentals cache (e.g. on session restart)."""
        if hasattr(self, "_fundamentals_cache"):
            self._fundamentals_cache.clear()
        # A forced refresh must not be answered from the on-disk copy.
        _fund_disk_clear()
        if hasattr(self, "_dividends_cache"):
            self._dividends_cache.clear()
        # Also reset the inner provider's caches so a forced refresh actually
        # re-issues the network calls. Both are guarded — harmless when the
        # active provider doesn't expose them (e.g. the Yahoo provider's
        # SPY market-return cache).
        provider = getattr(self, "_fundamentals_provider", None)
        inner_cache = getattr(provider, "_cache", None)
        if inner_cache is not None:
            inner_cache.clear()
        clear_spy = getattr(provider, "clear_spy_cache", None)
        if callable(clear_spy):
            clear_spy()
        clear_static = getattr(provider, "clear_static_cache", None)
        if callable(clear_static):
            clear_static()


# ---------------------------------------------------------------------------
# Module-level helper
# ---------------------------------------------------------------------------

def _isnan(v: float) -> bool:
    """Return True for float('nan') without importing math."""
    return v != v


# ---------------------------------------------------------------------------
# Provider serve-count telemetry
# ---------------------------------------------------------------------------
# Ground-truth "who actually served this response" counter, keyed
# (kind, source) e.g. ("fundamentals", "fmp") / ("fundamentals", "yahoo_computed").
# Generic across every provider kind on purpose — not FMP-specific — so it is
# equally useful (and testable) against today's Yahoo/yfinance fundamentals
# chain once quotes/bars grow their own chains in wave 2. Module-level and
# lock-guarded because data_engine.py calls get_fundamentals under an
# 8-thread pool.

_provider_serve_counts_lock = threading.Lock()
_PROVIDER_SERVE_COUNTS: Dict[Tuple[str, str], int] = {}


def _bump_provider_serve_count(kind: str, source: str) -> None:
    """Increment the ``(kind, source)`` serve counter by one (thread-safe)."""
    with _provider_serve_counts_lock:
        key = (kind, source)
        _PROVIDER_SERVE_COUNTS[key] = _PROVIDER_SERVE_COUNTS.get(key, 0) + 1


def _primary_bars_skip_reason(exc: BaseException) -> str:
    """Why the FMP bars chain moved past its primary, from the primary's
    exception (``data.historical_store.PRIMARY_SKIP_ATTR``; PR 1b).

    * ``no_data``: FMP answered a literal empty list (:class:`EmptyBarsPayload`).
    * ``value_refused``: the request was skipped because its symbol is latched
      as outside the plan (``FMPRequestSkipped`` with cause
      ``dead_param_value``, e.g. ``^VIX``), anywhere in the exception chain.
    * ``outage``: ``fmp_client.is_outage`` (rate limit, quota, 5xx,
      transport, an open cooldown).
    * ``error``: anything else, including a malformed payload, a rejected key
      and a first-time value refusal that is not latched yet.

    Only ``no_data`` and ``value_refused`` let the bar store keep the
    fallback's rows. Never raises (an unreadable exception is ``error``).
    """
    try:
        if isinstance(exc, EmptyBarsPayload):
            return "no_data"
        from data import fmp_client

        chain: List[BaseException] = []
        seen: set = set()
        cur: Optional[BaseException] = exc
        while cur is not None and id(cur) not in seen and len(chain) < 8:
            seen.add(id(cur))
            chain.append(cur)
            cur = cur.__cause__  # explicit `raise ... from` links only
        for err in chain:
            if (
                isinstance(err, fmp_client.FMPRequestSkipped)
                and getattr(err, "cause", None) == "dead_param_value"
            ):
                return "value_refused"
        if any(fmp_client.is_outage(err) for err in chain):
            return "outage"
    except Exception as classify_exc:  # noqa: BLE001 - unknown cause: never storable
        logger.debug("_primary_bars_skip_reason: could not classify %r (%s).", exc, classify_exc)
    return "error"


def _stamp_bars_source(bars: Any, provider: Any) -> None:
    """Record which bars backend served *bars*: ``bars.attrs["source"] =
    provider.SOURCE`` (e.g. ``"fmp"``, ``"yfinance"``).

    ``CompositeProvider.source_name`` names the FUNDAMENTALS provider, so a
    bars consumer (``data/historical_store.py`` -> ``price_bars.source``)
    needs this to know whether FMP or the yfinance fallback served the rows.
    No-op for a non-DataFrame result; never raises.
    """
    if not isinstance(bars, pd.DataFrame):
        return
    try:
        bars.attrs["source"] = str(
            getattr(provider, "SOURCE", type(provider).__name__.lower())
        )
    except Exception as exc:  # noqa: BLE001 - provenance is best-effort
        logger.debug("_stamp_bars_source: could not stamp attrs (%s).", exc)



# A primary (FMP) DAILY bars frame whose last bar leaves MORE than this many
# COMPLETED NYSE sessions missing is treated as a failed fetch inside the
# FMP_FALLBACK_ENABLED bars chain (``CompositeProvider._get_bars_via_fmp_chain``).
# Two sessions of slack absorb an EOD feed that lags a day or two, which the
# bar store already reports as stale on its own. A fixed algorithm constant,
# not a setting (no new flag for a bug fix).
_PRIMARY_BARS_STALE_SESSIONS = 2


_substitution_reports_lock = threading.Lock()
_SUBSTITUTION_REPORTS: set = set()
_SUBSTITUTION_REPORTS_MAX = 4096


def _first_substitution_report(
    sym: str, primary_last: pd.Timestamp, served_last: pd.Timestamp
) -> bool:
    """True the first time this process substitutes *sym*'s frozen frame with
    this pair of last bars (so the WARNING fires once per freeze state, not
    on every chain call). Bounded: cleared when it grows past
    ``_SUBSTITUTION_REPORTS_MAX`` entries. Never raises."""
    key = (sym, str(primary_last), str(served_last))
    try:
        with _substitution_reports_lock:
            if key in _SUBSTITUTION_REPORTS:
                return False
            if len(_SUBSTITUTION_REPORTS) >= _SUBSTITUTION_REPORTS_MAX:
                _SUBSTITUTION_REPORTS.clear()
            _SUBSTITUTION_REPORTS.add(key)
            return True
    except Exception:  # noqa: BLE001 - logging dedupe must never break a fetch
        return True


def _last_bar_day(bars: Any) -> Optional[pd.Timestamp]:
    """The ET trading date (tz-naive midnight) of *bars*' last row with a
    usable price (a newer row with none does not make a frame fresher), or
    ``None`` for a non-DataFrame, no such row or a non-date index.
    A tz-aware index (yfinance) is converted to America/New_York first.
    Never raises."""
    try:
        if not isinstance(bars, pd.DataFrame) or bars.empty:
            return None
        if not isinstance(bars.index, pd.DatetimeIndex):
            return None
        if "Close" in bars.columns:
            bars = bars[usable_rows(bars)]
            if bars.empty:
                return None
        last = pd.Timestamp(bars.index.max())
        if pd.isna(last):
            return None
        if last.tzinfo is not None:
            last = last.tz_convert("America/New_York").tz_localize(None)
        return last.normalize()
    except Exception as exc:  # noqa: BLE001 - freshness probe must never break a fetch
        logger.debug("_last_bar_day: unreadable bars index (%s).", exc)
        return None


def _primary_bars_staleness(bars: Any) -> Tuple[Optional[pd.Timestamp], Optional[int]]:
    """``(last bar day, completed NYSE sessions missing after it)`` for a
    daily *bars* frame, using the bar store's NYSE calendar and clock seam
    (``data.historical_store._completed_sessions_after`` / ``_now_et``) so
    there is one calendar. ``(None, None)`` when it can't be judged (the
    frame is then treated as fresh: the pre-existing behavior). Never
    raises."""
    last_day = _last_bar_day(bars)
    if last_day is None:
        return None, None
    try:
        from data import historical_store as _hs

        return last_day, int(_hs._completed_sessions_after(last_day, _hs._now_et()))
    except Exception as exc:  # noqa: BLE001 - never block a fetch on a calendar error
        logger.debug("_primary_bars_staleness: calendar check failed (%s).", exc)
        return last_day, None

def get_provider_serve_counts() -> Dict[Tuple[str, str], int]:
    """Snapshot copy of every ``(kind, source) -> count`` serve counter.

    The ground-truth operator/test query for "did the chain actually fall
    back on me?" — complements ``data/historical_store.py::_source_name``'s
    per-response ``"_source"`` tagging with an in-process aggregate.
    """
    with _provider_serve_counts_lock:
        return dict(_PROVIDER_SERVE_COUNTS)


def reset_provider_serve_counts() -> None:
    """Clear every serve counter. Tests call this for isolation; a long-lived
    process never needs to (the counters are cheap and monotonic)."""
    with _provider_serve_counts_lock:
        _PROVIDER_SERVE_COUNTS.clear()


# ---------------------------------------------------------------------------
# Module-level singleton — lazily initialised on first import access
# ---------------------------------------------------------------------------

_default_provider: Optional[CompositeProvider] = None
# Guards the first build of the module singletons below. get_bars_bulk calls
# get_provider() from up to DATA_FETCH_MAX_CONCURRENCY worker threads; without
# the lock a cold process built one CompositeProvider per racing thread and
# kept only the last, discarding the others' quote/bars/fundamentals caches
# (bug sweep 2026-11: docs/known_issues/market_data_provider_singleton_race_2026_11.md).
_SINGLETON_INIT_LOCK = threading.Lock()


def get_provider() -> CompositeProvider:
    """Return the module-level ``CompositeProvider`` singleton.

    Selects FMP or yfinance from ``MARKET_DATA_PROVIDER``.
    Constructing on first call so import-time side effects are avoided
    (tests can set env vars before calling this).
    """
    global _default_provider
    provider = _default_provider
    if provider is None:
        with _SINGLETON_INIT_LOCK:
            provider = _default_provider
            if provider is None:
                provider = CompositeProvider()
                _default_provider = provider
    return provider


def reset_provider() -> None:
    """Force-reset the singleton (useful in tests to re-evaluate env vars)."""
    global _default_provider
    _default_provider = None


# ---------------------------------------------------------------------------
# Options Data Provider (Tiered/Injection Point)
# ---------------------------------------------------------------------------

class OptionsDataProvider(ABC):
    """Abstract base class for fetching options chain data."""
    @abstractmethod
    def fetch_options_chain(self, symbol: str, expiration: Optional[str] = None) -> Any:
        """Fetch option chain (if expiration provided) or expirations list."""
        pass


class YFinanceOptionsProvider(OptionsDataProvider):
    """Options provider backed by yfinance."""
    def fetch_options_chain(self, symbol: str, expiration: Optional[str] = None) -> Any:
        try:
            import yfinance as yf
            t = yf.Ticker(symbol)
            if expiration is None:
                return list(t.options)
            else:
                return t.option_chain(expiration)
        except Exception as e:
            logger.error("YFinanceOptionsProvider fetch failed for %s (exp=%s): %s", symbol, expiration, e)
            return [] if expiration is None else None


class YFinanceOptionChain:
    """One ``yfinance.Ticker``'s option chain, so an expiry costs one request
    after the expiry list. Both methods raise on failure (a caller recording
    quotes must tell a failure from an empty chain)."""

    def __init__(self, symbol: str) -> None:
        import yfinance as yf

        self._ticker = yf.Ticker(symbol)

    def expirations(self) -> List[str]:
        return list(self._ticker.options)

    def chain(self, expiration: str) -> Any:
        """``(calls, puts, underlying)``; ``underlying`` is Yahoo's quote dict
        (``regularMarketPrice``, ``regularMarketTime``, ``bid``, ``ask``)."""
        return self._ticker.option_chain(expiration)


class CompositeOptionsProvider(OptionsDataProvider):
    """Top-level options provider that routes to the configured backend.
    Currently uses YFinanceOptionsProvider, but structured to support swapping
    in other providers (e.g., FMP) in the future.
    """
    def __init__(self):
        # In the future, read env vars (e.g., OPTIONS_DATA_PROVIDER) to select provider
        self._provider = YFinanceOptionsProvider()

    def fetch_options_chain(self, symbol: str, expiration: Optional[str] = None) -> Any:
        return self._provider.fetch_options_chain(symbol, expiration)

    def open_chain(self, symbol: str) -> YFinanceOptionChain:
        return YFinanceOptionChain(symbol)


_default_options_provider: Optional[CompositeOptionsProvider] = None

def get_options_provider() -> CompositeOptionsProvider:
    """Return the module-level CompositeOptionsProvider singleton."""
    global _default_options_provider
    provider = _default_options_provider
    if provider is None:
        with _SINGLETON_INIT_LOCK:
            provider = _default_options_provider
            if provider is None:
                provider = CompositeOptionsProvider()
                _default_options_provider = provider
    return provider

def reset_options_provider() -> None:
    """Force-reset the options provider singleton."""
    global _default_options_provider
    _default_options_provider = None
