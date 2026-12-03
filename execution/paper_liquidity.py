"""Liquidity inputs for paper fills: ADV, daily volatility, market cap.

Used by ``execution/fmp_paper_broker.py`` for the participation cap and the
square-root market-impact term in ``execution/cost_model.py::TieredCostModel``
(.claude/paper_volume_aware_fills_implementation_plan.md).

Sources, in order, all already used by the platform (no new vendor):

* **Daily bars**, from the first store that can serve: the daemon's ``price_bars``,
  then the FMP EOD bar store (offline read, ``_eod_store_daily_bars``), then
  ``data/market_data.py::get_provider().get_daily_bars_between``
  (FMP-first, yfinance fallback): ADV = mean ``Volume`` of the last
  ``ADV_SESSIONS`` complete sessions (window ends *yesterday*, so today's
  partial bar never shrinks it), daily volatility = std of the close-to-close
  log returns over the same sessions. At least ``MIN_SESSIONS`` usable sessions
  are required, otherwise that value is unknown.
* **FMP profile** (``fmp_client.company_profile``): ``averageVolume`` when the
  bars gave no ADV, and ``marketCap`` when the caller has none (FMP's stable
  ``/quote`` carries ``marketCap`` but no average volume).

A value that cannot be measured is ``None`` with a reason in ``notes``; nothing
is guessed (CONSTRAINT #4). Every fetch failure degrades to "unknown"
(CONSTRAINT #6).

Caching (per symbol, per ET date, bars and profile cached separately):

* an answer from the source -- including an answer that the data is missing
  (too few sessions, a profile without ``averageVolume`` or ``marketCap``) --
  is kept for the whole ET day (negative cache: no refetch per fill);
* a *failed* fetch (an exception, EMPTY or None daily bars -- the provider
  returns an empty frame for an outage as well as for "no data", so it cannot
  be read as a real answer without turning the cap off all day -- or
  ``company_profile`` returning None, which covers both an outage and "no key
  / disabled") is retried after ``_RETRY_FAILED_SECONDS``;
* a cold lookup is single-flight per (kind, symbol): concurrent fills of the
  same symbol wait for one fetch instead of each fetching, at most
  ``_LOCK_WAIT_SECONDS`` (like ``ExtendedQuoteBook.get(wait_seconds)``); past
  that the waiter gets "unknown" (uncached) rather than hanging on a slow
  fetch.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

ADV_SESSIONS = 20
MIN_SESSIONS = 10
_BARS_LOOKBACK_CALENDAR_DAYS = 45
_RETRY_FAILED_SECONDS = 600.0
# Longest a fill waits for another thread's in-flight cold lookup of the same
# (kind, symbol) before going on with "unknown".
_LOCK_WAIT_SECONDS = 10.0

# (kind, symbol, et_day) -> (stored_monotonic, failed, value)
_CACHE: Dict[Tuple[str, str, str], Tuple[float, bool, Any]] = {}
_CACHE_LOCK = threading.Lock()
# Per-(kind, symbol, day) locks for single-flight cold lookups.
_KEY_LOCKS: Dict[Tuple[str, str, str], threading.Lock] = {}


@dataclass(frozen=True)
class LiquidityInfo:
    symbol: str
    adv_shares: Optional[float] = None
    adv_source: Optional[str] = None  # "daily_bars" | "fmp_profile"
    adv_sessions: Optional[int] = None
    daily_vol: Optional[float] = None
    vol_source: Optional[str] = None  # "daily_bars"
    market_cap: Optional[float] = None
    market_cap_source: Optional[str] = None  # "fmp_profile"
    profile_checked: bool = False
    notes: List[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return self.adv_shares is not None and self.daily_vol is not None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "adv_shares": self.adv_shares,
            "adv_source": self.adv_source,
            "adv_sessions": self.adv_sessions,
            "daily_vol": self.daily_vol,
            "vol_source": self.vol_source,
            "profile_market_cap": self.market_cap,
            "notes": list(self.notes),
        }


def _pos(x: Any) -> Optional[float]:
    if x is None or isinstance(x, bool):
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and f > 0 else None


def _et_today() -> datetime:
    from zoneinfo import ZoneInfo

    return datetime.now(timezone.utc).astimezone(ZoneInfo("America/New_York"))


# A stored frame whose last bar is older than this many calendar days before
# the window's end (a long weekend is 4) is stale: the provider is asked instead.
_STORED_MAX_LAST_BAR_AGE_DAYS = 5


def _servable_window(bars, start, end):
    """``bars`` cut to ``[start, end]`` (tz-naive, ascending) when it can serve
    the liquidity read -- at least ``MIN_SESSIONS + 1`` bars with the last one
    within ``_STORED_MAX_LAST_BAR_AGE_DAYS`` calendar days of ``end`` -- else
    ``None``. The one rule both stored tiers (``price_bars`` and the FMP EOD bar
    store) share, so a name is judged the same whichever store holds it."""
    import pandas as pd

    if bars is None or len(bars) == 0 or "Close" not in bars.columns:
        return None
    idx = pd.DatetimeIndex(bars.index)
    if idx.tz is not None:
        idx = idx.tz_convert(None)
    bars = bars.set_axis(idx)
    bars = bars[(idx.normalize() >= pd.Timestamp(start)) & (idx.normalize() <= pd.Timestamp(end))]
    if len(bars) < MIN_SESSIONS + 1:
        return None
    if (pd.Timestamp(end) - pd.DatetimeIndex(bars.index).max().normalize()).days > _STORED_MAX_LAST_BAR_AGE_DAYS:
        return None
    return bars.sort_index()


def _stored_daily_bars(symbol: str, start, end):
    """The symbol's STORED daily bars in ``[start, end]`` (offline, no network,
    no write: ``HistoricalStore.read_stored_bars``) when they can serve the
    liquidity read (:func:`_servable_window`), else ``None`` (the next tier
    answers). Never raises."""
    try:
        from data.historical_store import HistoricalStore

        lookback = (_et_today().date() - start).days + 1
        bars = HistoricalStore(readonly=True).read_stored_bars(symbol, lookback_days=lookback)
        return _servable_window(bars, start, end)
    except Exception as exc:  # noqa: BLE001 - the next tier below
        logger.debug("paper liquidity: stored bars for %s unreadable: %s", symbol, exc)
        return None


#: A one-day as-traded/adjusted close ratio move beyond this factor is a split
#: (a dividend moves it by a few percent at most). Same bound as
#: ``scripts/lab_sleeve_build.py::SPLIT_EVIDENCE_FACTOR`` (not imported: scripts
#: are not a library for execution code).
_SPLIT_EVIDENCE_FACTOR = 1.2
_RAW_VOLUME_SOURCE = "non-split-adjusted"


def _volume_sessions(bars) -> int:
    """Finite positive ``Volume`` values among the last ``ADV_SESSIONS`` rows."""
    import numpy as np
    import pandas as pd

    if bars is None or "Volume" not in bars.columns:
        return 0
    v = pd.to_numeric(bars["Volume"], errors="coerce").tail(ADV_SESSIONS)
    return int((np.isfinite(v) & (v > 0)).sum())


def _with_raw_volume(store, sym: str, bars, start_s: str, read_end: str):
    """``bars`` with ``Volume`` taken by date from the store's non-split-adjusted
    variant, or ``None`` (the provider answers) when that cannot be shown to be
    the volume the provider path would have served.

    The provider path takes volume from the ``FMP_BARS_ADJUSTMENT`` endpoint
    (``_fmp_bars_payload_to_df``, the ``volume`` field as reported). Absent a
    split that equals the as-traded volume, so the fill is only made when the
    last ``ADV_SESSIONS + 1`` sessions show no split: the as-traded/adjusted
    close ratio is flat to dividend size. A missing raw close, a split, or too
    few finite volumes returns ``None``; nothing is invented (CONSTRAINT #4)."""
    import numpy as np
    import pandas as pd

    from data import eod_bar_store as ebs

    raw = store.read(sym, ebs.UNIVERSE_VARIANT, start_s, read_end)
    if raw is None or len(raw) == 0 or "Close" not in raw.columns or "Volume" not in raw.columns:
        return None
    ridx = pd.DatetimeIndex(raw.index)
    if ridx.tz is not None:
        ridx = ridx.tz_convert(None)
    raw = raw.set_axis(ridx.normalize())
    raw = raw[~raw.index.duplicated(keep="last")]
    win = bars.index[-(ADV_SESSIONS + 1):]
    pair = pd.DataFrame({
        "a": pd.to_numeric(bars["Close"].reindex(win), errors="coerce"),
        "r": pd.to_numeric(raw["Close"].reindex(win.normalize()), errors="coerce").to_numpy(),
    }, index=win)
    if not (np.isfinite(pair["a"]) & np.isfinite(pair["r"]) & (pair["a"] > 0) & (pair["r"] > 0)).all():
        return None
    ratio = (pair["r"] / pair["r"].shift(1)) / (pair["a"] / pair["a"].shift(1))
    move = np.abs(np.log(ratio.iloc[1:].astype("float64")))
    if not bool((move <= math.log(_SPLIT_EVIDENCE_FACTOR)).all()):
        return None
    filled = bars.copy()
    own = pd.to_numeric(filled["Volume"], errors="coerce") if "Volume" in filled.columns else pd.Series(np.nan, index=filled.index)
    rvol = pd.to_numeric(raw["Volume"].reindex(filled.index.normalize()), errors="coerce").set_axis(filled.index)
    filled["Volume"] = own.where(np.isfinite(own) & (own > 0), rvol)
    if _volume_sessions(filled) < MIN_SESSIONS:
        return None
    filled.attrs["volume_source"] = _RAW_VOLUME_SOURCE
    return filled


def _eod_store_daily_bars(symbol: str, start, end):
    """The symbol's bars from the FMP EOD bar store (``data/eod_bar_store.py``,
    the nightly lab scheduler's cache) when they can serve the liquidity read,
    else ``None`` (the provider then answers). Never raises.

    Offline by construction: only the store's public reader
    (``EodBarStore.read``, ``allow_fetch=False``: no request, no job admission,
    no row written; opening the store runs only its idempotent schema/WAL
    setup, hence the existence check below), never ``historical_eod_full_range``
    (``tests/test_fmp_eod_single_store_guard.py``). Used only when

    * the store is enabled and ``FMP_BARS_ADJUSTMENT`` is the store's returns
      variant -- the provider path fetches ``FMP_BARS_ADJUSTMENT`` from the
      same FMP endpoint, so the stored dividend-adjusted series is the one the
      provider would have returned (ADV and volatility unchanged); any other
      setting keeps the provider;
    * the store file already exists (opening it creates the file and schema, so
      a machine without the store must not get one from a liquidity read);
    * the symbol's coverage is ``ok`` and answers some session; the read stops
      at ``min(end, checked_through)`` and the shared freshness rule then
      judges the last bar against ``end``, as it does for ``price_bars``.

    Only final bars dated at or before ``end`` (yesterday, ET) are read: nothing
    from today or later reaches an ADV or a volatility."""
    try:
        from data import eod_bar_store as ebs
        from settings import settings

        variant = ebs.RETURNS_VARIANT
        if not ebs.store_enabled():
            return None
        if str(getattr(settings, "FMP_BARS_ADJUSTMENT", variant) or variant) != variant:
            return None
        store = ebs.get_store()
        if store.db_path is None or not store.db_path.exists():
            return None
        sym = str(symbol).strip().upper()
        cov = store.coverage(variant, sym)
        if cov is None or cov.status != ebs.STATUS_OK or not cov.checked_through:
            return None
        end_s = end.isoformat() if hasattr(end, "isoformat") else str(end)[:10]
        start_s = start.isoformat() if hasattr(start, "isoformat") else str(start)[:10]
        read_end = min(end_s, str(cov.checked_through)[:10])
        bars = _servable_window(store.read(sym, variant, start_s, read_end), start, end)
        if bars is None or _volume_sessions(bars) >= MIN_SESSIONS:
            return bars
        # Imported dividend-adjusted history carries no Volume (batch review 18
        # br001): fill it from the as-traded variant when that is provably the
        # same series, else let the provider answer.
        return _with_raw_volume(store, sym, bars, start_s, read_end)
    except Exception as exc:  # noqa: BLE001 - the provider below (EodBarsUnavailable included)
        logger.debug("paper liquidity: EOD store bars for %s unavailable: %s", symbol, exc)
        return None


def _fetch_daily_bars(symbol: str):
    """Daily OHLCV ending yesterday (ET). Seam: the root conftest stubs it.

    Stored bars first, then the provider only when no store can serve:

    1. the daemon's ``price_bars`` (batch review 14, br004: the 45-day provider
       window per symbol was re-downloaded after every daemon restart, the
       cache here being in-memory only);
    2. the FMP EOD bar store (:func:`_eod_store_daily_bars`): the paper lab
       trades about 500 names, most not in the daemon's universe, so step 1
       misses and each fill day re-downloaded their bars although the nightly
       lab scheduler already holds them;
    3. the provider (live FMP, yfinance fallback)."""
    today = _et_today().date()
    end = today - timedelta(days=1)
    start = end - timedelta(days=_BARS_LOOKBACK_CALENDAR_DAYS)
    stored = _stored_daily_bars(symbol, start, end)
    if stored is not None:
        return stored
    stored = _eod_store_daily_bars(symbol, start, end)
    if stored is not None:
        return stored
    from data.market_data import get_provider

    return get_provider().get_daily_bars_between(symbol, start, end)


def _fetch_profile(symbol: str) -> Optional[Dict[str, Any]]:
    """FMP company profile dict or None. Seam: the root conftest stubs it."""
    from data import fmp_client

    return fmp_client.company_profile(symbol)


def _from_bars(bars: Any) -> Tuple[Optional[float], Optional[int], Optional[float], List[str]]:
    """``(adv, sessions, daily_vol, notes)`` from a daily OHLCV frame."""
    notes: List[str] = []
    try:
        import numpy as np
        import pandas as pd

        if bars is None or len(bars) == 0:
            return None, None, None, ["daily bars empty"]
        df = bars.tail(ADV_SESSIONS + 1)
        volume_source = getattr(bars, "attrs", {}).get("volume_source")
        vol_col = pd.to_numeric(df.get("Volume"), errors="coerce") if "Volume" in df else None
        close = pd.to_numeric(df.get("Close"), errors="coerce") if "Close" in df else None
        adv = sessions = dvol = None
        if vol_col is not None:
            v = vol_col.tail(ADV_SESSIONS)
            v = v[np.isfinite(v) & (v > 0)]
            if len(v) >= MIN_SESSIONS:
                adv, sessions = float(v.mean()), int(len(v))
                if volume_source:
                    notes.append(f"ADV volume from the {volume_source} EOD variant (no split in the window)")
            else:
                notes.append(f"daily bars: {len(v)} sessions with volume (< {MIN_SESSIONS})")
        else:
            notes.append("daily bars have no Volume column")
        if close is not None:
            c = close[np.isfinite(close) & (close > 0)]
            r = np.log(c).diff().dropna()
            if len(r) >= MIN_SESSIONS:
                s = float(r.std(ddof=1))
                dvol = s if math.isfinite(s) and s >= 1e-12 else None
                if dvol is None:
                    notes.append("daily bars: degenerate return volatility")
            else:
                notes.append(f"daily bars: {len(r)} returns (< {MIN_SESSIONS})")
        else:
            notes.append("daily bars have no Close column")
        return adv, sessions, dvol, notes
    except Exception as exc:  # noqa: BLE001 - unknown, never raise
        return None, None, None, [f"daily bars unreadable: {exc}"]


def _cached(kind: str, sym: str, day: str, fetch, on_timeout=None):
    """``(failed, value)`` for one (kind, symbol, day): from the cache when it
    holds a source answer for today or a failure younger than
    ``_RETRY_FAILED_SECONDS``, else from ``fetch()`` (single-flight).
    ``fetch`` returns ``(failed, value)`` and never raises. A caller that
    waits more than ``_LOCK_WAIT_SECONDS`` for another thread's in-flight
    fetch gets ``on_timeout()`` (``(True, <unknown value>)``), not cached."""
    key = (kind, sym, day)

    def _hit():
        with _CACHE_LOCK:
            got = _CACHE.get(key)
        if got is None:
            return None
        stored_at, failed, value = got
        if failed and (time.monotonic() - stored_at) >= _RETRY_FAILED_SECONDS:
            return None
        return failed, value

    got = _hit()
    if got is not None:
        return got
    with _CACHE_LOCK:
        lock = _KEY_LOCKS.setdefault(key, threading.Lock())
    if not lock.acquire(timeout=_LOCK_WAIT_SECONDS):
        logger.info(
            "paper liquidity %s %s: lookup still in flight after %.0fs; going on with unknown",
            kind, sym, _LOCK_WAIT_SECONDS,
        )
        if on_timeout is not None:
            return on_timeout()
        return True, None
    try:
        got = _hit()  # another thread may have fetched while we waited
        if got is not None:
            return got
        failed, value = fetch()
        with _CACHE_LOCK:
            # Keep one ET day's entries only.
            for k in [k for k in _CACHE if k[2] != day]:
                _CACHE.pop(k, None)
            for k in [k for k in _KEY_LOCKS if k[2] != day and k != key]:
                _KEY_LOCKS.pop(k, None)
            _CACHE[key] = (time.monotonic(), failed, value)
        return failed, value
    finally:
        lock.release()


def _bars_answer(sym: str):
    try:
        bars = _fetch_daily_bars(sym)
    except Exception as exc:  # noqa: BLE001 - a failed fetch: retried later
        return True, (None, None, None, [f"daily bars unavailable: {type(exc).__name__}: {exc}"])
    try:
        empty = bars is None or len(bars) == 0
    except Exception:  # noqa: BLE001 - unreadable: _from_bars reports it
        empty = False
    if empty:
        # The provider gives no explicit "this symbol has no data" signal: an
        # empty frame is also what an outage returns. Caching it for the ET
        # day would leave the participation cap off all day (fail-open), so it
        # is a failure, retried after _RETRY_FAILED_SECONDS.
        return True, (None, None, None, [
            f"daily bars empty (retried after {_RETRY_FAILED_SECONDS:.0f}s)"
        ])
    return False, _from_bars(bars)


def _profile_answer(sym: str):
    try:
        prof = _fetch_profile(sym)
    except Exception as exc:  # noqa: BLE001
        return True, (None, None, [f"FMP profile failed: {type(exc).__name__}: {exc}"])
    if not isinstance(prof, dict):
        # company_profile returns None for an outage AND for no key/disabled;
        # it can't be told apart, so it is treated as a failure (retried).
        return True, (None, None, ["FMP profile unavailable"])
    notes: List[str] = []
    p_adv = _pos(prof.get("averageVolume"))
    p_cap = _pos(prof.get("marketCap"))
    if p_adv is None:
        notes.append("FMP profile has no averageVolume")
    if p_cap is None:
        notes.append("FMP profile has no marketCap")
    return False, (p_adv, p_cap, notes)


def _lookup(sym: str, need_market_cap: bool, day: str) -> LiquidityInfo:
    notes: List[str] = []
    _failed, (adv, sessions, dvol, bar_notes) = _cached(
        "bars", sym, day, lambda: _bars_answer(sym),
        on_timeout=lambda: (True, (None, None, None, ["daily bars lookup in progress (wait timed out)"])),
    )
    notes.extend(bar_notes)
    adv_src = "daily_bars" if adv is not None else None
    vol_src = "daily_bars" if dvol is not None else None

    mcap = mcap_src = None
    profile_checked = False
    if adv is None or need_market_cap:
        profile_checked = True
        _pf, (p_adv, p_cap, p_notes) = _cached(
            "profile", sym, day, lambda: _profile_answer(sym),
            on_timeout=lambda: (True, (None, None, ["FMP profile lookup in progress (wait timed out)"])),
        )
        if adv is None and p_adv is not None:
            adv, adv_src = p_adv, "fmp_profile"
        if p_cap is not None:
            mcap, mcap_src = p_cap, "fmp_profile"
        notes.extend(
            n for n in p_notes
            if (n != "FMP profile has no marketCap" or need_market_cap)
            and (n != "FMP profile has no averageVolume" or adv is None)
        )
    if adv is None:
        notes.append("ADV unknown")
    if dvol is None:
        notes.append("daily volatility unknown")
    return LiquidityInfo(
        symbol=sym, adv_shares=adv, adv_source=adv_src, adv_sessions=sessions,
        daily_vol=dvol, vol_source=vol_src, market_cap=mcap, market_cap_source=mcap_src,
        profile_checked=profile_checked, notes=notes,
    )


def get_liquidity(symbol: str, *, need_market_cap: bool = False) -> LiquidityInfo:
    """Liquidity inputs for ``symbol`` (blocking I/O on a cache miss; call it
    through ``asyncio.to_thread`` from async code). Never raises."""
    sym = str(symbol or "").strip().upper()
    if not sym:
        return LiquidityInfo(symbol=sym, notes=["empty symbol"])
    try:
        day = _et_today().date().isoformat()
    except Exception:  # noqa: BLE001
        day = datetime.now(timezone.utc).date().isoformat()
    try:
        info = _lookup(sym, need_market_cap, day)
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
        info = LiquidityInfo(symbol=sym, notes=[f"liquidity lookup failed: {exc}"])
    if not info.complete:
        logger.debug("paper liquidity %s: %s", sym, "; ".join(info.notes) or "incomplete")
    return info


def reset_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()
        _KEY_LOCKS.clear()
