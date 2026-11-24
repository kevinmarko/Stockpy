"""In-memory TTL cache for the read-only bar frames the API processes fetch.

``api/metrics_api.py``, ``api/data_api.py`` and
``pilots/retrospective_composer.py`` read daily bars through
``HistoricalStore(readonly=True).get_bars(...)``. A readonly store never
writes, so once an NYSE session has elapsed since the last stored bar it
live-fetches the missing delta from the provider on EVERY call, and the same
symbol is asked for again and again by page loads. This module keeps each
successful frame for ``settings.API_BAR_CACHE_TTL_SECONDS`` (default 900 s;
``0`` disables it), keyed by ``(SYMBOL, lookback_days, ET calendar date)`` so
a new trading day never serves yesterday's frame.

Deliberately NOT inside ``data/historical_store.py``: the pipeline's write-mode
stores and every other caller keep their exact behavior.

Rules:

* Only a non-empty frame is cached. An empty frame, ``None``, a raised
  exception, a frame carrying ``historical_store.STALE_BARS_ATTR`` (the
  provider failed and the store served behind-the-market rows) or one
  carrying ``historical_store.PARTIAL_BAR_ATTR`` (its last bar is a
  mid-session snapshot that should be replaced by the final bar) is returned
  to the caller as-is and NOT cached, so the next request retries.
* :func:`invalidate_symbol` drops every cached frame of one symbol; a write
  path (``POST /data/backfill/{symbol}``) calls it after persisting bars so
  reads in that process are not up to a TTL behind the store. A fetch that
  was already in flight when the symbol was invalidated is not cached
  (per-symbol generation counter). The cache is per process: invalidating in
  ``api/data_api.py`` does not reach ``api/metrics_api.py``'s copy, which
  still expires by TTL / ET date.
* Single-flight: concurrent misses on the same key wait (bounded by
  ``_SINGLE_FLIGHT_WAIT_SECONDS``) for the one in-flight fetch instead of
  each fetching. A follower whose leader produced nothing cacheable (or that
  timed out) fetches for itself, so it is never worse than no cache.
* Every hit returns ``df.copy()``; the stored frame is never handed out, so a
  caller that mutates its frame cannot corrupt later requests.
* Lock-guarded dict, ``pop(key, None)`` expiry, bounded by
  ``_MAX_ENTRIES`` (oldest entry evicted first). The fetch itself runs
  outside the lock.

Reset with :func:`reset_api_bar_cache` (tests).
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

from settings import settings

logger = logging.getLogger(__name__)

_ET = ZoneInfo("America/New_York")
_MAX_ENTRIES = 512
# Mirror data.historical_store.STALE_BARS_ATTR / PARTIAL_BAR_ATTR; resolved
# lazily below so this module does not import the store at load time.
_STALE_ATTR_FALLBACK = "stale_last_bar_date"
_PARTIAL_ATTR_FALLBACK = "partial_last_bar_date"
# Upper bound a follower waits for another thread's in-flight fetch of the
# same key before fetching itself.
_SINGLE_FLIGHT_WAIT_SECONDS = 30.0

_Key = Tuple[str, int, str]
_cache: Dict[_Key, Tuple[float, Any]] = {}
# key -> Event set when the leader's fetch for that key finishes.
_inflight: Dict[_Key, threading.Event] = {}
# SYMBOL -> invalidation generation; bumped by invalidate_symbol().
_generation: Dict[str, int] = {}
_lock = threading.Lock()


def _et_date() -> str:
    return datetime.now(_ET).date().isoformat()


def _ttl_seconds() -> float:
    try:
        ttl = float(settings.API_BAR_CACHE_TTL_SECONDS)
    except (AttributeError, TypeError, ValueError):
        return 0.0
    # NaN never passes a clamp: a non-finite TTL disables the cache.
    if ttl != ttl or ttl <= 0 or ttl == float("inf"):
        return 0.0
    return ttl


def _stale_attr() -> str:
    try:
        from data.historical_store import STALE_BARS_ATTR

        return STALE_BARS_ATTR
    except Exception:  # noqa: BLE001 - fall back to the known literal
        return _STALE_ATTR_FALLBACK


def _partial_attr() -> str:
    try:
        from data.historical_store import PARTIAL_BAR_ATTR

        return PARTIAL_BAR_ATTR
    except Exception:  # noqa: BLE001 - fall back to the known literal
        return _PARTIAL_ATTR_FALLBACK


def _cacheable(df: Any) -> bool:
    if df is None:
        return False
    try:
        if getattr(df, "empty", True):
            return False
        attrs = getattr(df, "attrs", None) or {}
        return not attrs.get(_stale_attr()) and not attrs.get(_partial_attr())
    except Exception:  # noqa: BLE001
        return False


def _key(symbol: str, lookback_days: int) -> _Key:
    return (str(symbol).strip().upper(), int(lookback_days), _et_date())


def _fresh_hit(key: _Key, ttl: float) -> Optional[Any]:
    """A copy of the cached frame when still inside the TTL; expired entries
    are dropped. Caller holds ``_lock``."""
    hit = _cache.get(key)
    if hit is None:
        return None
    if time.monotonic() - hit[0] < ttl:
        return hit[1].copy()
    _cache.pop(key, None)
    return None


def get_bars_cached(
    symbol: str,
    lookback_days: int,
    fetch: Callable[[], Any],
) -> Optional[Any]:
    """Return the cached frame for ``(symbol, lookback_days, today ET)`` as a
    copy, or call ``fetch()`` and cache its result when it is a non-empty,
    non-stale, non-partial frame. Concurrent misses on one key share a single
    fetch (single-flight).

    ``fetch`` exceptions propagate unchanged (nothing is cached), so each
    caller keeps its own dead-letter handling.
    """
    ttl = _ttl_seconds()
    if ttl <= 0:
        return fetch()

    key = _key(symbol, lookback_days)
    with _lock:
        hit = _fresh_hit(key, ttl)
        if hit is not None:
            return hit
        event = _inflight.get(key)
        leader = event is None
        if leader:
            event = threading.Event()
            _inflight[key] = event
        gen = _generation.get(key[0], 0)

    if not leader:
        event.wait(_SINGLE_FLIGHT_WAIT_SECONDS)
        with _lock:
            hit = _fresh_hit(key, ttl)
        if hit is not None:
            return hit
        # The leader produced nothing cacheable, failed, or is still running
        # past the bound: fetch for ourselves (never worse than no cache).
        return fetch()

    try:
        df = fetch()
        if _cacheable(df):
            stored = df.copy()
            with _lock:
                # Skip the store when the symbol was invalidated mid-fetch: the
                # frame may predate the write that invalidated it.
                if _generation.get(key[0], 0) == gen:
                    _cache[key] = (time.monotonic(), stored)
                    while len(_cache) > _MAX_ENTRIES:
                        oldest = next(iter(_cache))
                        _cache.pop(oldest, None)
        # The caller gets the fetched frame itself; the cache holds its own copy.
        return df
    finally:
        with _lock:
            if _inflight.get(key) is event:
                _inflight.pop(key, None)
        event.set()


def invalidate_symbol(symbol: str) -> int:
    """Drop every cached frame of ``symbol`` (all lookbacks, all dates) and
    make any fetch of it already in flight skip caching. Returns the number of
    frames dropped. Never raises."""
    try:
        sym = str(symbol).strip().upper()
    except Exception:  # noqa: BLE001
        return 0
    with _lock:
        _generation[sym] = _generation.get(sym, 0) + 1
        doomed = [k for k in _cache if k[0] == sym]
        for k in doomed:
            _cache.pop(k, None)
    return len(doomed)


def reset_api_bar_cache() -> None:
    """Drop every cached frame (tests)."""
    with _lock:
        _cache.clear()
        _inflight.clear()
        _generation.clear()


def api_bar_cache_size() -> int:
    """Number of cached frames (observability / tests)."""
    with _lock:
        return len(_cache)
