"""
pilots/var_es.py
================
Read helper for the Pilots API's ``GET /risk/var-es``: one-day historical
Value-at-Risk and Expected Shortfall for each held position and for the
weighted portfolio.

Contract
--------
* **Math** -- ``validation.var_es.var_es_from_returns`` (``historical``), the
  same function the MCP tool ``get_var_es_metrics`` calls. VaR/ES are daily
  RETURNS signed as returns (a loss is negative); ``*_dollars`` multiply them
  by the market value they apply to.
* **Positions** -- the latest stored Robinhood account snapshot
  (``HistoricalStore(readonly=True).latest_account_snapshot()``, the same row
  ``GET /portfolio`` serves). Main account only, never a login. ``as_of`` is
  that snapshot's ``fetched_at``. (The MCP tool takes one ticker and has no
  positions source; its sibling stress tool reads the same cached snapshot.)
* **Bars** -- ``HistoricalStore(readonly=True).get_bars`` with an offline
  provider that never answers, so a stale store serves its stored rows
  (marked stale) and NO network top-up ever runs from an API request. A
  served frame's stale / partial-last-bar markers are reported per position.
* **Window** -- ``lookback`` is the number of trailing daily returns used.
  A position with fewer than ``lookback`` stored returns, no stored bars, a
  non-positive market value, or a degenerate return series is listed in
  ``unavailable`` with a reason and left out of the portfolio (graduated
  degrade: weights are renormalised over the positions that remain, and
  ``coverage_fraction`` says how much market value that is). Nothing is ever
  zero-filled (CONSTRAINT #4).
* **Portfolio** -- fixed current weights (``market_value / covered value``)
  applied to the date-aligned (inner-join, never forward-filled) returns of
  the included positions, trailing ``lookback`` common dates.
* **Cache** -- results are cached in-process for ``CACHE_TTL_SECONDS`` keyed
  by ``(confidence, lookback, db_path)``; ``cached`` says whether this
  response came from it.

Never raises (CONSTRAINT #6). Dependency-light: every project/pandas import is
lazy, inside a function (``tests/test_pilots_strategy_matrix.py``).
"""
from __future__ import annotations

import copy
import logging
import math
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

__all__ = [
    "var_es_view",
    "clear_cache",
    "CACHE_TTL_SECONDS",
    "POSITIONS_SOURCE",
    "CONFIDENCE_MIN_EXCLUSIVE",
    "CONFIDENCE_MAX",
    "LOOKBACK_MIN",
    "LOOKBACK_MAX",
]

CACHE_TTL_SECONDS = 300.0
POSITIONS_SOURCE = "robinhood_account_snapshot"
METHOD = "historical"

#: Input bounds the API enforces (422 outside them).
CONFIDENCE_MIN_EXCLUSIVE = 0.5
CONFIDENCE_MAX = 0.999
LOOKBACK_MIN = 60
LOOKBACK_MAX = 1260

#: Extra calendar days fetched beyond ``lookback`` trading days (holidays,
#: a stale symbol a few sessions behind the others).
_CALENDAR_BUFFER_DAYS = 45

_cache_lock = threading.Lock()
_cache: Dict[Tuple[float, int, Optional[str]], Tuple[float, Dict[str, Any]]] = {}


class _OfflineBarsProvider:
    """A bars provider that never answers, so ``HistoricalStore.get_bars``
    serves only what is stored (it would otherwise resolve the live
    FMP/yfinance provider when the store is behind)."""

    SOURCE = "offline"

    def get_intraday_bars(self, symbol: str, lookback_days: int = 0) -> None:  # noqa: ARG002
        return None


def clear_cache() -> None:
    """Drop every cached result (tests; also safe in production)."""
    with _cache_lock:
        _cache.clear()


def _finite(x: Any) -> Optional[float]:
    if x is None or isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _calendar_days(lookback: int) -> int:
    return int(math.ceil(lookback * 365.0 / 252.0)) + _CALENDAR_BUFFER_DAYS


def _base(confidence: float, lookback: int) -> Dict[str, Any]:
    return {
        "available": False,
        "reason": None,
        "method": METHOD,
        "confidence": confidence,
        "lookback": lookback,
        "positions_source": POSITIONS_SOURCE,
        "as_of": None,
        "snapshot_age_hours": None,
        "computed_at": datetime.now(timezone.utc).isoformat(),
        "cached": False,
        "portfolio": None,
        "positions": [],
        "unavailable": [],
    }


def _date_iso(ts: Any) -> Optional[str]:
    try:
        import pandas as pd

        return pd.Timestamp(ts).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return None


def _compute(confidence: float, lookback: int, db_path: Optional[str]) -> Dict[str, Any]:
    out = _base(confidence, lookback)

    try:
        from data.historical_store import (
            PARTIAL_BAR_ATTR,
            STALE_BARS_ATTR,
            HistoricalStore,
        )

        kwargs: Dict[str, Any] = {"readonly": True}
        if db_path is not None:
            kwargs["db_path"] = db_path
        store = HistoricalStore(**kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.warning("var_es_view: historical store unavailable: %s", exc)
        out["reason"] = f"historical store unavailable ({type(exc).__name__}: {exc})"
        return out

    try:
        snap = store.latest_account_snapshot(raise_on_error=True)
    except Exception as exc:  # noqa: BLE001
        # A read FAILURE, not "nothing stored": say so (CONSTRAINT #4).
        logger.warning("var_es_view: account snapshot read failed: %s", exc)
        out["reason"] = f"account snapshot read failed ({type(exc).__name__}: {exc})"
        return out
    if snap is None:
        out["reason"] = (
            "no stored Robinhood account snapshot (positions unknown); "
            "the daemon stores one when it reads the account"
        )
        return out

    fetched_at = getattr(snap, "fetched_at", None)
    if isinstance(fetched_at, datetime):
        fa = fetched_at if fetched_at.tzinfo else fetched_at.replace(tzinfo=timezone.utc)
        out["as_of"] = fa.isoformat()
        out["snapshot_age_hours"] = round(
            (datetime.now(timezone.utc) - fa).total_seconds() / 3600.0, 3
        )

    positions = dict(getattr(snap, "positions", None) or {})
    if not positions:
        out["reason"] = "the latest account snapshot holds no positions"
        return out

    import pandas as pd

    from validation.var_es import var_es_from_returns

    provider = _OfflineBarsProvider()
    cal_days = _calendar_days(lookback)
    included: List[Dict[str, Any]] = []
    series: Dict[str, Any] = {}
    unavailable: List[Dict[str, Any]] = []

    for raw_sym in sorted(positions):
        pos = positions[raw_sym]
        sym = str(getattr(pos, "symbol", None) or raw_sym).upper().strip()
        mv = _finite(getattr(pos, "market_value", None))
        if mv is None or mv <= 0:
            unavailable.append({
                "symbol": sym, "market_value": mv,
                "reason": "no positive market value in the account snapshot",
            })
            continue
        try:
            df = store.get_bars(sym, lookback_days=cal_days, provider=provider)
        except Exception as exc:  # noqa: BLE001 - per-symbol dead-letter
            logger.warning("var_es_view: bars read failed for %s: %s", sym, exc)
            unavailable.append({
                "symbol": sym, "market_value": mv,
                "reason": f"stored bars unreadable ({type(exc).__name__})",
            })
            continue
        if df is None or df.empty or "Close" not in df.columns:
            unavailable.append({
                "symbol": sym, "market_value": mv, "reason": "no stored price bars",
            })
            continue
        rets = df["Close"].astype(float).pct_change()
        rets = rets[rets.notna() & rets.abs().ne(float("inf"))]
        if len(rets) < lookback:
            unavailable.append({
                "symbol": sym, "market_value": mv,
                "reason": (
                    f"insufficient history: {len(rets)} stored daily returns, "
                    f"need {lookback}"
                ),
            })
            continue
        window = rets.iloc[-lookback:]
        res = var_es_from_returns(window, confidence=confidence, method=METHOD)
        if not res.available:
            unavailable.append({"symbol": sym, "market_value": mv, "reason": res.reason})
            continue
        attrs = getattr(df, "attrs", {}) or {}
        included.append({
            "symbol": sym,
            "market_value": mv,
            "weight": None,  # filled below, over the included positions
            "var_return": res.var,
            "es_return": res.es,
            "var_dollars": res.var * mv,
            "es_dollars": res.es * mv,
            "sample_size": res.sample_size,
            "tail_count": res.tail_count,
            "window_start": _date_iso(window.index[0]),
            "window_end": _date_iso(window.index[-1]),
            "stale_last_bar_date": attrs.get(STALE_BARS_ATTR),
            "partial_last_bar_date": attrs.get(PARTIAL_BAR_ATTR),
        })
        series[sym] = rets

    total_mv = sum(p["market_value"] for p in included) + sum(
        u["market_value"] for u in unavailable if u.get("market_value") and u["market_value"] > 0
    )
    covered_mv = sum(p["market_value"] for p in included)
    for p in included:
        p["weight"] = p["market_value"] / covered_mv if covered_mv > 0 else None
    out["positions"] = included
    out["unavailable"] = unavailable

    if not included:
        out["reason"] = "no position has enough stored history to measure"
        return out

    aligned = pd.concat(
        {s: series[s] for s in (p["symbol"] for p in included)}, axis=1, join="inner"
    ).dropna()
    if len(aligned) < lookback:
        out["reason"] = (
            f"only {len(aligned)} dates common to every measured position, "
            f"need {lookback}"
        )
        return out
    aligned = aligned.iloc[-lookback:]
    weights = pd.Series({p["symbol"]: p["weight"] for p in included}, dtype=float)
    port_rets = aligned[weights.index].mul(weights, axis=1).sum(axis=1)
    pres = var_es_from_returns(port_rets, confidence=confidence, method=METHOD)
    if not pres.available:
        out["reason"] = f"portfolio returns unusable: {pres.reason}"
        return out

    out["portfolio"] = {
        "var_return": pres.var,
        "es_return": pres.es,
        "var_dollars": pres.var * covered_mv,
        "es_dollars": pres.es * covered_mv,
        "sample_size": pres.sample_size,
        "tail_count": pres.tail_count,
        "window_start": _date_iso(aligned.index[0]),
        "window_end": _date_iso(aligned.index[-1]),
        "covered_market_value": covered_mv,
        "total_market_value": total_mv,
        "coverage_fraction": covered_mv / total_mv if total_mv > 0 else None,
        "n_positions": len(included) + len(unavailable),
        "n_included": len(included),
    }
    out["available"] = True
    return out


def var_es_view(
    confidence: float = 0.95,
    lookback: int = 252,
    *,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """The ``GET /risk/var-es`` payload (see the module docstring).

    ``db_path`` is test-only injection. Never raises."""
    conf = float(confidence)
    lb = int(lookback)
    key = (conf, lb, db_path)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and hit[0] > now:
            payload = copy.deepcopy(hit[1])
            payload["cached"] = True
            return payload

    try:
        payload = _compute(conf, lb, db_path)
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
        logger.warning("var_es_view failed: %s", exc)
        payload = _base(conf, lb)
        payload["reason"] = f"VaR/ES computation failed ({type(exc).__name__}: {exc})"
        return payload  # a failure is not cached: the next request retries

    if not payload.get("available"):
        # Only a measured result is cached. An unavailable one (no snapshot
        # yet, store locked, short history) is re-checked on the next request,
        # so a snapshot the daemon stores is picked up at once instead of the
        # card repeating a stale "unavailable" for CACHE_TTL_SECONDS.
        return payload
    with _cache_lock:
        _cache[key] = (now + CACHE_TTL_SECONDS, copy.deepcopy(payload))
    return payload
