"""Last-known-good fundamentals for a timed-out fundamentals batch.

The first daemon cycle of an ET day re-downloads every symbol's fundamentals
(the overnight gap outlives every cache TTL) and can run past
``DATA_FETCH_TASK_TIMEOUT_SECONDS``. ``main_orchestrator._salvage_partial``
keeps a timed-out batch only at ``DATA_FETCH_PARTIAL_MIN_COVERAGE``; below it
the cycle scored with no fundamentals at all
(``docs/known_issues/fundamentals_first_cycle_timeout_2026_12.md``).

This module fills the symbols that did NOT finish from a copy the platform
already holds, at most ``settings.FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS``
calendar days old (ET dates; 0 turns the fill off):

1. the per-symbol disk cache ``LOCAL_DATA_ROOT/cache/fundamentals/<SYM>.json``
   with its TTL ignored (full payload, dividend history included);
2. else the newest live ``fundamentals_history`` row (its ``raw_json``;
   the stringified ``_dividends_series`` there is dropped, never parsed).

What a filled payload may say, field by field:

* Price fields (``currentPrice``, ``previousClose``, ``regularMarketPrice``,
  ...) are REMOVED. ``compile_dashboard``'s decision ``Price`` then falls back
  to today's technical close; a days-old price never becomes the decision
  price.
* Price-dependent fields (``trailingPE``, ``priceToBook``, ``marketCap``:
  proportional to the price; ``dividendYield``: inverse) are RESTAMPED to
  today's technical close with the factor ``today_close / as_of_price``, the
  same rule the live path applies to a cached ratios-ttm payload
  (``CompositeProvider._refresh_cached_ratios``). Without a usable as-of price
  or today's close, or when ``data/split_basis.py``'s rule refuses it (a move past
  25%, a split or stock dividend on the split calendar since the copy was priced, or,
  with the calendar unknown, a fall of more than 5%: the per-share basis may have
  changed), they are set to NaN ("not reported"). NaN, not removed, so the processing
  step's ``fundamentals_history`` overlay (``info.setdefault``) cannot put an
  unscaled stored value back.
* Per-share fields (``trailingEps``, ``bookValue``; and, when the copy has
  them, ``forwardEps``, ``dividendRate``, ``trailingAnnualDividendRate``,
  ``lastDividendValue``) are kept as the as-of value when the restamp worked,
  but set to NaN whenever it gave up (price basis ``"dropped"``): after a
  split they are on the old per-share basis while today's price is on the new
  one, so scoring them against it (graham_value) would be wrong. NaN for the
  same reason as above: the overlay must not refill them. A disk-cache fill
  with basis ``"dropped"`` also gets an empty dividend Series (per-share
  history on an unknown basis).
* Everything else (margins, ROE, debt/equity, payout ratio, beta, sector,
  name; dividend history while the basis is restamped) changes on filings, not
  on the price, and is kept as the as-of value.

Each filled ``info`` is tagged ``_stale_as_of`` (ISO UTC timestamp of the copy),
``_stale_source`` (``"disk_cache"`` | ``"fundamentals_history"``) and
``_stale_price_basis`` (``"restamped"`` | ``"dropped"``). A symbol with no
copy young enough stays absent: never a default, never 0 (CONSTRAINT #4).

Read-only: nothing here writes a file, a DB row or calls a vendor.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

logger = logging.getLogger(__name__)

_ET = ZoneInfo("America/New_York")

SOURCE_DISK_CACHE = "disk_cache"
SOURCE_FUNDAMENTALS_HISTORY = "fundamentals_history"

#: Keys a provider ``info`` dict uses for a share price. All are removed from
#: a filled payload. The first three are the ones the pipeline reads
#: (``FundamentalDataDTO.from_raw_dict``: currentPrice / previousClose;
#: ``ProcessingEngine.calculate_fundamental_metrics``: regularMarketPrice /
#: previousClose); the rest are yfinance ``.info`` siblings removed so no
#: later reader can pick a stale price up either.
PRICE_KEYS: Tuple[str, ...] = (
    "currentPrice", "previousClose", "regularMarketPrice",
    "regularMarketPreviousClose", "regularMarketOpen", "regularMarketDayHigh",
    "regularMarketDayLow", "open", "dayHigh", "dayLow", "bid", "ask", "price",
    "preMarketPrice", "postMarketPrice", "navPrice",
)
#: Order in which the as-of price is read before the price keys are removed.
_AS_OF_PRICE_KEYS: Tuple[str, ...] = ("currentPrice", "regularMarketPrice", "previousClose")
#: Proportional to the share price.
PRICE_SCALED_KEYS: Tuple[str, ...] = ("trailingPE", "priceToBook", "marketCap")
#: Inversely proportional to the share price.
PRICE_INVERSE_KEYS: Tuple[str, ...] = ("dividendYield",)
#: Per-share fields on the copy's per-share basis (batch review 17 br007). When the restamp gives up
#: (price basis "dropped": no as-of price or close, or a basis change the split rule of
#: ``data/split_basis.py`` refuses) they are set to NaN too, only where the copy has the key. ``trailingEps`` and ``bookValue``
#: are the ones the pipeline reads (``FundamentalDataDTO.from_raw_dict``; the FMP mapper
#: ``map_fundamentals`` emits no other per-share key); the dividend per-share keys are yfinance-shaped
#: siblings a disk copy may carry.
PER_SHARE_KEYS: Tuple[str, ...] = (
    "trailingEps", "forwardEps", "bookValue", "dividendRate", "trailingAnnualDividendRate",
    "lastDividendValue",
)


def _positive_finite(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) and out >= 1e-12 else None


def _et_date(ts_utc: datetime):
    if ts_utc.tzinfo is None:
        ts_utc = ts_utc.replace(tzinfo=timezone.utc)
    return ts_utc.astimezone(_ET).date()


def _within_age(as_of_utc: datetime, now_utc: datetime, max_age_days: int) -> bool:
    """True when ``as_of_utc`` is not in the future and its ET calendar date is
    at most ``max_age_days`` before ``now_utc``'s ET date."""
    if as_of_utc > now_utc + timedelta(minutes=1):
        return False
    return (_et_date(now_utc) - _et_date(as_of_utc)).days <= max_age_days


def _parse_iso_utc(text: str) -> Optional[datetime]:
    try:
        ts = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def today_close_from_bars(frame: Any) -> Optional[float]:
    """Last finite, positive ``Close`` of a bars frame (what the dashboard's
    ``Price_Tech`` is), else None. Never raises."""
    try:
        if not isinstance(frame, pd.DataFrame) or frame.empty or "Close" not in frame:
            return None
        closes = pd.to_numeric(frame["Close"], errors="coerce").dropna()
        if closes.empty:
            return None
        return _positive_finite(closes.iloc[-1])
    except Exception:  # noqa: BLE001 - a bad frame is "no price"
        return None


def _prepare_info(
    raw: Dict[str, Any],
    today_close: Optional[float],
    *,
    symbol: str = "",
    as_of_utc: Optional[datetime] = None,
    now_utc: Optional[datetime] = None,
) -> Tuple[Dict[str, Any], str]:
    """A copy of ``raw`` with price keys removed and price-dependent fields
    restamped to ``today_close`` (or NaN). Returns ``(info, price_basis)``.

    Whether the restamp is allowed is ``data.split_basis.check_price_basis``, the rule the
    live path shares, with ``allow_fetch=False``: this salvage path never calls a vendor,
    it reads the day's split calendar only if the live path already stored it."""
    info = dict(raw)
    as_of_price = None
    for key in _AS_OF_PRICE_KEYS:
        as_of_price = _positive_finite(info.get(key))
        if as_of_price is not None:
            break
    for key in PRICE_KEYS:
        info.pop(key, None)
    # Internal plumbing that does not belong in a filled payload: the series is
    # passed separately (or dropped), the price stamp is a market_data detail.
    info.pop("_dividends_series", None)
    info.pop("_stockpyQuotePrice", None)
    info.pop("_stockpyQuoteAt", None)
    from data import split_basis

    check = split_basis.check_price_basis(
        symbol, as_of_utc, as_of_price, today_close,
        now_utc=now_utc or datetime.now(timezone.utc), allow_fetch=False,
    )
    factor = check.factor
    nan = float("nan")
    for key in PRICE_SCALED_KEYS:
        if key in info:
            val = _finite(info.get(key))
            info[key] = val * factor if (val is not None and factor is not None) else nan
    for key in PRICE_INVERSE_KEYS:
        if key in info:
            val = _finite(info.get(key))
            info[key] = val / factor if (val is not None and factor is not None) else nan
    if factor is None:
        # The basis is unknown (a split, or no price to compare): EPS and book value per share on the
        # copy's basis would be scored against today's price. Present-as-NaN, like the keys above, so
        # the fundamentals_history overlay (``info.setdefault``) cannot put the stored value back.
        for key in PER_SHARE_KEYS:
            if key in info:
                info[key] = nan
    return info, ("restamped" if factor is not None else "dropped")


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _read_disk(symbols: Iterable[str]) -> Dict[str, Tuple[Dict[str, Any], datetime]]:
    from data.market_data import fund_disk_get_last_known_good

    out: Dict[str, Tuple[Dict[str, Any], datetime]] = {}
    for sym in symbols:
        hit = fund_disk_get_last_known_good(sym)
        if hit is None:
            continue
        payload, saved_at = hit
        out[sym] = (payload, datetime.fromtimestamp(saved_at, tz=timezone.utc))
    return out


def _read_history(symbols: List[str], since_utc: datetime) -> Dict[str, Tuple[Dict[str, Any], datetime]]:
    if not symbols:
        return {}
    try:
        from data.historical_store import HistoricalStore

        rows = HistoricalStore(readonly=True).latest_live_fundamentals_raw(
            symbols, fetched_since_utc=since_utc,
        )
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
        logger.warning("Fundamentals last-known-good: fundamentals_history unavailable: %s", exc)
        return {}
    out: Dict[str, Tuple[Dict[str, Any], datetime]] = {}
    for sym, (raw, fetched_at, _source) in rows.items():
        ts = _parse_iso_utc(fetched_at)
        if ts is not None:
            out[sym] = (raw, ts)
    return out


def last_known_good_fills(
    symbols: Iterable[str],
    *,
    max_age_days: int,
    tech_raw: Optional[Dict[str, Any]] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Dict[str, Any]]:
    """``{symbol: {"info": ..., "dividends": ..., "as_of": iso, "source": ...}}``
    for each of ``symbols`` (keys as given) that has a last-known-good copy
    within ``max_age_days`` ET calendar days. ``max_age_days <= 0`` -> ``{}``.

    ``tech_raw`` (``{symbol: bars frame}``, this cycle's technical batch) gives
    today's close for the restamp; a symbol without one gets its
    price-dependent fields set to NaN. Never raises.
    """
    try:
        max_age = int(max_age_days)
    except (TypeError, ValueError):
        return {}
    if max_age <= 0:
        return {}
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    wanted: Dict[str, str] = {}
    for sym in symbols:
        if sym and str(sym).upper() not in wanted:
            wanted[str(sym).upper()] = str(sym)
    if not wanted:
        return {}
    closes: Dict[str, Optional[float]] = {}
    for key, frame in (tech_raw or {}).items():
        closes[str(key).upper()] = today_close_from_bars(frame)

    out: Dict[str, Dict[str, Any]] = {}
    try:
        disk = _read_disk(wanted)
        chosen: Dict[str, Tuple[Dict[str, Any], datetime, str]] = {}
        for up, (payload, ts) in disk.items():
            if _within_age(ts, now, max_age):
                chosen[up] = (payload, ts, SOURCE_DISK_CACHE)
        rest = [up for up in wanted if up not in chosen]
        # Earliest UTC instant whose ET date can still pass the age rule.
        since = now - timedelta(days=max_age + 2)
        for up, (raw, ts) in _read_history(rest, since).items():
            if up in wanted and up not in chosen and _within_age(ts, now, max_age):
                chosen[up] = (raw, ts, SOURCE_FUNDAMENTALS_HISTORY)
        for up, (payload, ts, source) in chosen.items():
            info, basis = _prepare_info(
                payload, closes.get(up), symbol=up, as_of_utc=ts, now_utc=now,
            )
            if source == SOURCE_DISK_CACHE and isinstance(payload.get("_dividends_series"), pd.Series):
                dividends = payload["_dividends_series"]
            else:
                # fundamentals_history's raw_json stringified the Series: the
                # dividend history is "not measured" for this fill (an empty
                # Series -> NaN growth downstream), never a parsed string.
                dividends = pd.Series(dtype="float64")
            if basis == "dropped":
                # Per-share dividend history on an unknown basis (a split rescales it): not measured.
                dividends = pd.Series(dtype="float64")
            as_of = ts.astimezone(timezone.utc).isoformat()
            info["_stale_as_of"] = as_of
            info["_stale_source"] = source
            info["_stale_price_basis"] = basis
            out[wanted[up]] = {
                "info": info, "dividends": dividends, "as_of": as_of, "source": source,
            }
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6: no fill, never a crash
        logger.warning("Fundamentals last-known-good fill failed: %s", exc)
        return {}
    return out
