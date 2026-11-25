"""Liquidity inputs for paper fills: ADV, daily volatility, market cap.

Used by ``execution/fmp_paper_broker.py`` for the participation cap and the
square-root market-impact term in ``execution/cost_model.py::TieredCostModel``
(.claude/paper_volume_aware_fills_implementation_plan.md).

Sources, in order, all already used by the platform (no new vendor):

* **Daily bars** via ``data/market_data.py::get_provider().get_daily_bars_between``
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
(CONSTRAINT #6). Results are cached per (symbol, ET date); a result that is
missing something is cached for only ``_UNKNOWN_TTL_SECONDS`` so a transient
outage is retried, not frozen for the day.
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
_UNKNOWN_TTL_SECONDS = 600.0

_CACHE: Dict[Tuple[str, str], Tuple[float, "LiquidityInfo"]] = {}
_CACHE_LOCK = threading.Lock()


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


def _fetch_daily_bars(symbol: str):
    """Daily OHLCV ending yesterday (ET). Seam: the root conftest stubs it."""
    from data.market_data import get_provider

    today = _et_today().date()
    end = today - timedelta(days=1)
    start = end - timedelta(days=_BARS_LOOKBACK_CALENDAR_DAYS)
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
        vol_col = pd.to_numeric(df.get("Volume"), errors="coerce") if "Volume" in df else None
        close = pd.to_numeric(df.get("Close"), errors="coerce") if "Close" in df else None
        adv = sessions = dvol = None
        if vol_col is not None:
            v = vol_col.tail(ADV_SESSIONS)
            v = v[np.isfinite(v) & (v > 0)]
            if len(v) >= MIN_SESSIONS:
                adv, sessions = float(v.mean()), int(len(v))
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


def _lookup(symbol: str, need_market_cap: bool) -> LiquidityInfo:
    notes: List[str] = []
    adv = sessions = dvol = None
    adv_src = vol_src = None
    try:
        bars = _fetch_daily_bars(symbol)
        adv, sessions, dvol, bar_notes = _from_bars(bars)
        notes.extend(bar_notes)
        adv_src = "daily_bars" if adv is not None else None
        vol_src = "daily_bars" if dvol is not None else None
    except Exception as exc:  # noqa: BLE001
        notes.append(f"daily bars unavailable: {type(exc).__name__}: {exc}")

    mcap = mcap_src = None
    profile_checked = False
    if adv is None or need_market_cap:
        profile_checked = True
        try:
            prof = _fetch_profile(symbol)
        except Exception as exc:  # noqa: BLE001
            prof = None
            notes.append(f"FMP profile failed: {type(exc).__name__}: {exc}")
        if isinstance(prof, dict):
            if adv is None:
                p_adv = _pos(prof.get("averageVolume"))
                if p_adv is not None:
                    adv, adv_src = p_adv, "fmp_profile"
                else:
                    notes.append("FMP profile has no averageVolume")
            p_cap = _pos(prof.get("marketCap"))
            if p_cap is not None:
                mcap, mcap_src = p_cap, "fmp_profile"
            elif need_market_cap:
                notes.append("FMP profile has no marketCap")
        elif prof is None:
            notes.append("FMP profile unavailable")
    if adv is None:
        notes.append("ADV unknown")
    if dvol is None:
        notes.append("daily volatility unknown")
    return LiquidityInfo(
        symbol=symbol, adv_shares=adv, adv_source=adv_src, adv_sessions=sessions,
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
    key = (sym, day)
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
    if hit is not None:
        stored_at, info = hit
        recent = (now - stored_at) < _UNKNOWN_TTL_SECONDS
        liquidity_ok = info.complete or recent
        cap_ok = (not need_market_cap) or (
            info.profile_checked and (info.market_cap is not None or recent)
        )
        if liquidity_ok and cap_ok:
            return info
    try:
        info = _lookup(sym, need_market_cap)
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
        info = LiquidityInfo(symbol=sym, notes=[f"liquidity lookup failed: {exc}"])
    with _CACHE_LOCK:
        # Drop other days' entries so the cache stays one day's universe.
        for k in [k for k in _CACHE if k[1] != day]:
            _CACHE.pop(k, None)
        _CACHE[key] = (now, info)
    if not info.complete:
        logger.info("paper liquidity %s: %s", sym, "; ".join(info.notes) or "incomplete")
    return info


def reset_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()
