"""
cache/cache_store.py
====================
Disk-persisted, SQLite-backed cache for all slow-changing data consumed by the
InvestYo Quant Platform.

Every data category has a natural refresh cadence (INTRADAY to YEARLY).  This
module enforces those cadences so the system never re-fetches data that hasn't
changed, while still picking up fresh values when the TTL elapses.

Public API
----------
Cache                 – core SQLite-backed get / set / invalidate / clear
CacheEntry            – immutable value-object returned by Cache.get()
Cadence               – enum of refresh cadences
CADENCE_TTL           – single dict mapping Cadence → timedelta (tune here)
CADENCE_REGISTRY      – maps logical data-type names to their Cadence
cached                – @cached(namespace, cadence) decorator for fetch funcs
get_default_cache()   – process-wide singleton Cache (path:
                        {LOCAL_DATA_ROOT}/api_cache/cache.db)

Architecture notes
------------------
* SQLite WAL mode: concurrent readers never block each other.
* threading.RLock: only one writer at a time.
* Values are JSON-serialised; DataFrames / Series go through a custom
  encoder.  OHLCV history blobs are gzip-compressed JSON for compactness.
* Secrets must NEVER be passed as cache values — callers are responsible.
* `get_history_incremental` fetches only the new bars since the last cached
  date (the "delta") rather than re-downloading full history on every refresh.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Optional

import pandas as pd

from settings import settings

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# INCREMENTAL-HISTORY OVERLAP CHECK
# ─────────────────────────────────────────────────────────────────────────────

#: Bars re-fetched behind the last cached bar on every delta refresh. They are
#: compared with the cached values: a dividend-adjusted (or split-adjusted)
#: series is restated backwards on every ex-date or split, so a delta fetched
#: after one is on a different adjustment basis than the cached history, and
#: concatenating the two would stitch two bases together (a split shows up as
#: a fake return at the seam). Audit w214.
HISTORY_OVERLAP_BARS: int = 5

#: Relative tolerance for "the same bar": anything above float noise means
#: the vendor restated history.
HISTORY_OVERLAP_RTOL: float = 1e-6

#: Price columns compared on the overlap (case-insensitive). When a frame has
#: none of them, every numeric column the two frames share is compared.
_HISTORY_PRICE_COLUMNS = frozenset(
    {"open", "high", "low", "close", "adj close", "adj_close", "adjclose"}
)


def _overlap_columns(cached: pd.DataFrame, fresh: pd.DataFrame) -> list:
    shared = [c for c in cached.columns if c in fresh.columns]
    prices = [c for c in shared if str(c).strip().lower() in _HISTORY_PRICE_COLUMNS]
    if prices:
        return prices
    return [
        c for c in shared
        if pd.api.types.is_numeric_dtype(cached[c]) and pd.api.types.is_numeric_dtype(fresh[c])
    ]


def _history_basis_changed(cached: pd.DataFrame, fresh: pd.DataFrame) -> bool:
    """True when a re-fetched bar that was already complete in the cache
    (every overlapping date except the last cached one, which may have been a
    still-forming session) differs from its cached value beyond
    ``HISTORY_OVERLAP_RTOL``. NaN on one side and a number on the other is a
    difference; NaN on both is not."""
    import numpy as np

    if cached.empty or fresh.empty:
        return False
    settled = cached.index[:-1]
    common = settled.intersection(fresh.index)
    if len(common) == 0:
        return False
    for col in _overlap_columns(cached, fresh):
        a = pd.to_numeric(cached.loc[common, col], errors="coerce").to_numpy(dtype=float)
        b = pd.to_numeric(
            fresh.loc[~fresh.index.duplicated(keep="last")].loc[common, col], errors="coerce"
        ).to_numpy(dtype=float)
        if not np.isclose(a, b, rtol=HISTORY_OVERLAP_RTOL, atol=0.0, equal_nan=True).all():
            return True
    return False


def _empty_history_namespace(namespace: str) -> str:
    """``cache_entries`` namespace for ``get_history_incremental``'s
    short-lived empty-history markers (br013)."""
    return f"{namespace}__empty_history"


def _normalize_history_index(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df.index = pd.to_datetime(df.index)
    # Strip timezone so index types are compatible for concat.
    if df.index.tz is not None:
        df.index = df.index.tz_convert(None)
    return df


# ─────────────────────────────────────────────────────────────────────────────
# CADENCE DEFINITIONS  (single place to tune all TTLs)
# ─────────────────────────────────────────────────────────────────────────────

class Cadence(Enum):
    """Refresh-cadence category.  TTLs are defined in CADENCE_TTL below."""
    INTRADAY  = "INTRADAY"
    DAILY     = "DAILY"
    WEEKLY    = "WEEKLY"
    MONTHLY   = "MONTHLY"
    QUARTERLY = "QUARTERLY"
    YEARLY    = "YEARLY"


# One place to tune freshness for every cadence.
CADENCE_TTL: dict[Cadence, timedelta] = {
    Cadence.INTRADAY:  timedelta(minutes=5),
    Cadence.DAILY:     timedelta(hours=20),
    Cadence.WEEKLY:    timedelta(days=7),
    Cadence.MONTHLY:   timedelta(days=30),
    Cadence.QUARTERLY: timedelta(days=90),
    Cadence.YEARLY:    timedelta(days=365),
}


# Maps each logical data category to its natural refresh cadence.
# Change a single line here to retune a category's freshness policy.
CADENCE_REGISTRY: dict[str, Cadence] = {
    "quotes":              Cadence.INTRADAY,
    "daily_bars":          Cadence.DAILY,
    "macro_regime_inputs": Cadence.DAILY,
    "analyst_ratings":     Cadence.WEEKLY,
    "earnings_calendar":   Cadence.WEEKLY,
    "fundamentals":        Cadence.QUARTERLY,
    "financials":          Cadence.QUARTERLY,
    "dividends_meta":      Cadence.QUARTERLY,
    "company_profile":     Cadence.YEARLY,
}


# ─────────────────────────────────────────────────────────────────────────────
# CACHE ENTRY  (frozen value-object)
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class CacheEntry:
    """Immutable snapshot of a single cached item returned by Cache.get()."""

    value: Any
    fetched_at: datetime    # tz-aware UTC timestamp of the original fetch
    expires_at: datetime    # tz-aware UTC timestamp after which the entry is stale
    cadence: Cadence

    @property
    def age_seconds(self) -> float:
        """Elapsed wall-clock seconds since this entry was fetched."""
        return (datetime.now(timezone.utc) - self.fetched_at).total_seconds()

    @property
    def is_fresh(self) -> bool:
        """True when the entry has not yet crossed its expires_at timestamp."""
        return datetime.now(timezone.utc) < self.expires_at


# ─────────────────────────────────────────────────────────────────────────────
# SERIALISATION HELPERS
# ─────────────────────────────────────────────────────────────────────────────

class _Encoder(json.JSONEncoder):
    """JSON encoder that handles pandas DataFrames, Series, and datetimes."""

    def default(self, obj: Any) -> Any:
        if isinstance(obj, pd.DataFrame):
            return {"__type__": "DataFrame", "data": obj.to_json(orient="split")}
        if isinstance(obj, pd.Series):
            return {"__type__": "Series", "data": obj.to_json(orient="split")}
        if isinstance(obj, datetime):
            return {"__type__": "datetime", "iso": obj.isoformat()}
        return super().default(obj)


def _object_hook(d: dict) -> Any:
    """Inverse of _Encoder — restores DataFrames, Series, and datetimes."""
    t = d.get("__type__")
    if t == "DataFrame":
        return pd.read_json(io.StringIO(d["data"]), orient="split")
    if t == "Series":
        return pd.read_json(io.StringIO(d["data"]), orient="split", typ="series")
    if t == "datetime":
        return datetime.fromisoformat(d["iso"])
    return d


def _to_json(value: Any) -> str:
    """Serialize *value* to a JSON string."""
    return json.dumps(value, cls=_Encoder)


def _from_json(raw: str) -> Any:
    """Deserialize a JSON string produced by _to_json."""
    return json.loads(raw, object_hook=_object_hook)


def _df_to_blob(df: pd.DataFrame) -> bytes:
    """Serialize a DataFrame to gzip-compressed JSON bytes (no pyarrow dependency)."""
    # Normalise the index to tz-naive strings so the round-trip is deterministic
    # regardless of whether the source (yfinance, FRED) was tz-aware.
    df_copy = df.copy()
    if not df_copy.empty:
        idx = pd.to_datetime(df_copy.index)
        if idx.tz is not None:
            idx = idx.tz_convert(None)
        df_copy.index = idx
    json_str = df_copy.to_json(orient="split", date_format="iso")
    return gzip.compress(json_str.encode("utf-8"))


def _blob_to_df(blob: bytes) -> pd.DataFrame:
    """Deserialize a blob produced by _df_to_blob back to a DataFrame."""
    json_str = gzip.decompress(blob).decode("utf-8")
    df = pd.read_json(io.StringIO(json_str), orient="split")
    # Ensure a proper DatetimeIndex regardless of pandas version inference.
    if not df.empty:
        df.index = pd.to_datetime(df.index)
    return df


def _make_key(*args: Any, **kwargs: Any) -> str:
    """Build a deterministic cache key from function arguments.

    Short keys (≤ 128 chars) are used verbatim; longer ones are SHA-256-hashed
    to keep the SQLite index tight.
    """
    parts = [repr(a) for a in args]
    parts += [f"{k}={repr(v)}" for k, v in sorted(kwargs.items())]
    raw = "|".join(parts)
    return raw if len(raw) <= 128 else hashlib.sha256(raw.encode()).hexdigest()


# ─────────────────────────────────────────────────────────────────────────────
# CORE CACHE CLASS
# ─────────────────────────────────────────────────────────────────────────────

class Cache:
    """SQLite-backed, thread-safe, disk-persisted key-value cache.

    All values are JSON-serialised via _Encoder / _object_hook.  OHLCV history
    is stored in a separate ``history_cache`` table as gzip-compressed JSON blobs
    to avoid the per-row overhead of individual entries.

    Parameters
    ----------
    db_path : Path
        Filesystem path to the SQLite file.  The parent directory is created
        automatically if it does not exist.

    Thread safety
    -------------
    A per-instance ``threading.RLock`` serialises writes.  SQLite WAL mode
    allows concurrent reads from multiple threads or processes.
    """

    _DDL = """
    CREATE TABLE IF NOT EXISTS cache_entries (
        namespace   TEXT NOT NULL,
        key         TEXT NOT NULL,
        value       TEXT NOT NULL,
        fetched_at  TEXT NOT NULL,
        expires_at  TEXT NOT NULL,
        cadence     TEXT NOT NULL,
        PRIMARY KEY (namespace, key)
    );
    CREATE TABLE IF NOT EXISTS history_cache (
        symbol          TEXT NOT NULL,
        namespace       TEXT NOT NULL,
        cadence         TEXT NOT NULL,
        last_fetched_at TEXT NOT NULL,
        last_bar_date   TEXT,
        data            BLOB NOT NULL,
        PRIMARY KEY (symbol, namespace)
    );
    """

    def __init__(self, db_path: Path) -> None:
        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = db_path
        self._lock = threading.RLock()
        # isolation_level=None → autocommit; we manage transactions manually.
        self._conn = sqlite3.connect(
            str(db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(self._DDL)
        logger.debug("Cache initialised at %s", db_path)

    # ------------------------------------------------------------------ #
    # Key-value API                                                        #
    # ------------------------------------------------------------------ #

    def get(self, namespace: str, key: str) -> Optional[CacheEntry]:
        """Return a fresh CacheEntry or None (missing / expired).

        Parameters
        ----------
        namespace : str
            Logical group, e.g. ``"fundamentals"``.
        key : str
            Within-namespace identifier, e.g. a ticker symbol.

        Returns
        -------
        CacheEntry | None
            ``None`` when the entry is absent or its ``expires_at`` is in the past.
        """
        # Python's sqlite3.Connection is not thread-safe even with
        # check_same_thread=False (that flag only suppresses the exception).
        # The lock serialises all access — reads included — to prevent cursor
        # state corruption under concurrent calls.
        with self._lock:
            row = self._conn.execute(
                "SELECT value, fetched_at, expires_at, cadence "
                "FROM cache_entries WHERE namespace=? AND key=?",
                (namespace, key),
            ).fetchone()

        if row is None:
            return None

        value_raw, fetched_at_iso, expires_at_iso, cadence_name = row
        expires_at = datetime.fromisoformat(expires_at_iso)

        if datetime.now(timezone.utc) >= expires_at:
            logger.debug("Cache expired: %s/%s", namespace, key)
            return None

        return CacheEntry(
            value=_from_json(value_raw),
            fetched_at=datetime.fromisoformat(fetched_at_iso),
            expires_at=expires_at,
            cadence=Cadence(cadence_name),
        )

    def set(
        self,
        namespace: str,
        key: str,
        value: Any,
        cadence: Cadence,
        expires_at: Optional[datetime] = None,
    ) -> None:
        """Persist *value* in the cache.

        Parameters
        ----------
        namespace, key : str
            Cache address.
        value : Any
            JSON-serialisable value.  NEVER pass secrets — they will be
            written to disk in plain text.
        cadence : Cadence
            Used to compute ``expires_at`` when not supplied explicitly.
        expires_at : datetime | None
            Override the cadence-derived TTL (e.g. expire on a known
            next-earnings date).  Must be tz-aware UTC when supplied.
        """
        now = datetime.now(timezone.utc)
        if expires_at is None:
            expires_at = now + CADENCE_TTL[cadence]

        value_json = _to_json(value)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO cache_entries "
                    "(namespace, key, value, fetched_at, expires_at, cadence) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        namespace,
                        key,
                        value_json,
                        now.isoformat(),
                        expires_at.isoformat(),
                        cadence.value,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        logger.debug("Cache set: %s/%s (cadence=%s)", namespace, key, cadence.name)

    def invalidate(self, namespace: str, key: str) -> None:
        """Remove a single entry from the cache."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM cache_entries WHERE namespace=? AND key=?",
                (namespace, key),
            )
        logger.debug("Cache invalidated: %s/%s", namespace, key)

    def clear(self, namespace: Optional[str] = None) -> None:
        """Remove all entries, optionally scoped to a single namespace.

        Parameters
        ----------
        namespace : str | None
            When ``None``, clears the entire cache (both tables).
            When provided, clears only entries in that namespace.
        """
        with self._lock:
            if namespace is None:
                self._conn.execute("DELETE FROM cache_entries")
                self._conn.execute("DELETE FROM history_cache")
                logger.info("Cache cleared entirely.")
            else:
                self._conn.execute(
                    "DELETE FROM cache_entries WHERE namespace=?", (namespace,)
                )
                self._conn.execute(
                    "DELETE FROM history_cache WHERE namespace=?", (namespace,)
                )
                # The namespace's empty-history markers go with its history.
                self._conn.execute(
                    "DELETE FROM cache_entries WHERE namespace=?",
                    (_empty_history_namespace(namespace),),
                )
                logger.info("Cache cleared for namespace=%s", namespace)

    # ------------------------------------------------------------------ #
    # Incremental time-series history                                      #
    # ------------------------------------------------------------------ #

    def get_history_incremental(
        self,
        symbol: str,
        fetch_fn: Callable[..., pd.DataFrame],
        cadence: Cadence = Cadence.DAILY,
        namespace: str = "daily_bars",
    ) -> pd.DataFrame:
        """Load OHLCV history for *symbol*, fetching only the delta on refresh.

        On the first call (cold cache) the full history is downloaded once via
        ``fetch_fn(symbol)`` and persisted.  A full fetch that returns an empty
        frame (e.g. a delisted symbol) is never persisted as history; instead a
        marker in ``cache_entries`` (namespace ``f"{namespace}__empty_history"``)
        answers with an empty frame for ``min(CADENCE_TTL[cadence],
        EMPTY_RESULT_TTL)``, so the full history is not re-downloaded on every
        call.  A ``None`` result (a failed fetch) caches nothing.  On subsequent calls only bars
        from ``HISTORY_OVERLAP_BARS`` bars before the last cached date are
        requested via ``fetch_fn(symbol, start="YYYY-MM-DD")``. The re-fetched
        bars that were already settled in the cache are compared with it: if
        any price differs (the vendor restated an adjusted series after an
        ex-date or split), the cache is discarded and the full history is
        re-fetched; otherwise the delta is merged onto the cached series
        (re-fetched bars win, so a partial last bar is replaced),
        de-duplicated on the DatetimeIndex, and re-persisted.

        Parameters
        ----------
        symbol : str
            Ticker symbol; used as the primary key in the ``history_cache`` table.
        fetch_fn : Callable
            Signature: ``fetch_fn(symbol: str, start: str | None = None) -> pd.DataFrame``
            where *start* is an ISO date string.  When *start* is ``None`` the
            function should return the full desired history.  If ``fetch_fn``
            does not accept a ``start`` keyword, it is called without it and
            the full history is re-fetched.
        cadence : Cadence
            Controls how often to check for new bars.  Entries younger than
            the cadence TTL are returned as-is (no network call).
        namespace : str
            Cache namespace; defaults to ``"daily_bars"``.

        Returns
        -------
        pd.DataFrame
            Full merged history with a (tz-naive) DatetimeIndex, de-duplicated
            and sorted ascending.
        """
        now = datetime.now(timezone.utc)

        with self._lock:
            row = self._conn.execute(
                "SELECT cadence, last_fetched_at, last_bar_date, data "
                "FROM history_cache WHERE symbol=? AND namespace=?",
                (symbol, namespace),
            ).fetchone()

        if row is not None:
            _, last_fetched_iso, last_bar_date_str, blob = row
            last_fetched_at = datetime.fromisoformat(last_fetched_iso)
            ttl = CADENCE_TTL[cadence]
            cached_df = _blob_to_df(blob)

            if now - last_fetched_at < ttl:
                # Still within the cadence window — no network call needed.
                logger.info(
                    "Cache hit (history): %s/%s — %d bars, last bar %s",
                    namespace, symbol, len(cached_df), last_bar_date_str,
                )
                return cached_df

            # Cadence window elapsed: fetch only the delta.
            if last_bar_date_str:
                # Start HISTORY_OVERLAP_BARS bars BEFORE the last cached bar:
                # the last bar itself may have been cached while its session
                # was still in progress (partial), and the keep="last"
                # de-duplication below lets the re-fetched bar replace it; the
                # earlier, settled bars are compared with the cache to detect
                # an adjustment-basis change (see _history_basis_changed).
                sorted_cached = cached_df.sort_index()
                if not sorted_cached.empty:
                    k = min(HISTORY_OVERLAP_BARS + 1, len(sorted_cached))
                    start_dt = pd.Timestamp(sorted_cached.index[-k])
                else:
                    start_dt = pd.Timestamp(last_bar_date_str)
                start_str = start_dt.strftime("%Y-%m-%d")
                logger.info(
                    "Fetching history delta from %s for %s (namespace=%s)",
                    start_str, symbol, namespace,
                )
                delta_is_full = False
                try:
                    delta_df = fetch_fn(symbol, start=start_str)
                except TypeError:
                    # fetch_fn doesn't accept the start kwarg — full re-fetch.
                    logger.debug(
                        "fetch_fn for %s does not accept 'start'; falling back to full fetch",
                        symbol,
                    )
                    delta_df = fetch_fn(symbol)
                    delta_is_full = True

                if delta_df is None:
                    # None is the failed-fetch signal (sw255, 2026-11): serve
                    # the cached series but persist nothing, so
                    # last_fetched_at is not advanced and the next call
                    # retries instead of treating the failure as a fresh
                    # fetch for the whole cadence window.
                    logger.warning(
                        "History delta fetch failed for %s (namespace=%s): "
                        "returning the cached series, not persisting.",
                        symbol, namespace,
                    )
                    return cached_df
                if not delta_df.empty:
                    delta_df = _normalize_history_index(delta_df)
                    if _history_basis_changed(sorted_cached, delta_df):
                        # The vendor restated history (ex-date / split): the
                        # cache is on a stale adjustment basis. Discard it and
                        # take one consistent full series instead of a stitch.
                        logger.warning(
                            "History basis changed for %s (namespace=%s): cached "
                            "bars differ from the re-fetched overlap; discarding "
                            "the cache and re-fetching the full history.",
                            symbol, namespace,
                        )
                        full = delta_df if delta_is_full else fetch_fn(symbol)
                        if full is None or full.empty:
                            # Fail closed: never persist a stitched series. The
                            # cache row is left untouched (last_fetched_at is
                            # not advanced), so the next call retries.
                            logger.warning(
                                "Full re-fetch for %s (namespace=%s) returned no "
                                "data; returning the cached series unchanged and "
                                "not persisting.", symbol, namespace,
                            )
                            return cached_df
                        merged = _normalize_history_index(full)
                        merged = merged[~merged.index.duplicated(keep="last")].sort_index()
                    else:
                        merged = pd.concat([cached_df, delta_df])
                        merged = merged[~merged.index.duplicated(keep="last")].sort_index()
                else:
                    merged = cached_df
            else:
                # No last_bar_date recorded: fall back to full re-fetch.
                logger.info("Full history fetch (no last bar date): %s", symbol)
                full = fetch_fn(symbol)
                merged = pd.DataFrame() if full is None else full.copy()
                if not merged.empty:
                    merged.index = pd.to_datetime(merged.index)
                    if merged.index.tz is not None:
                        merged.index = merged.index.tz_convert(None)

            if not merged.empty:
                self._persist_history(symbol, namespace, cadence, merged, now)
            return merged

        # Cold cache. A live empty-history marker (a recent full fetch that
        # came back empty, e.g. a delisted symbol) answers without a network
        # call; it expires within EMPTY_RESULT_TTL, so it never pins "no data"
        # for the cadence window.
        marker_ns = _empty_history_namespace(namespace)
        if self.get(marker_ns, symbol) is not None:
            logger.info(
                "Cache hit (empty-history marker): %s/%s — returning an empty frame",
                namespace, symbol,
            )
            return pd.DataFrame()

        # Full fetch.
        logger.info("Cold cache: full history fetch for %s (namespace=%s)", symbol, namespace)
        df = fetch_fn(symbol)
        if df is None:
            # None is the failed-fetch signal: nothing is cached, so the next
            # call retries.
            logger.warning("History fetch failed for %s (namespace=%s): not cached", symbol, namespace)
            return pd.DataFrame()
        df = df.copy()
        if not df.empty:
            df.index = pd.to_datetime(df.index)
            if df.index.tz is not None:
                df.index = df.index.tz_convert(None)
        if df.empty:
            # A genuinely empty full history. The empty frame itself is never
            # written to history_cache (that would serve "no data" for the
            # whole cadence window and block the cold path: f0335). Only a
            # short-lived marker is stored (br013), so a delisted symbol does
            # not re-download its full history on every call.
            ttl = min(CADENCE_TTL[cadence], EMPTY_RESULT_TTL)
            self.set(
                marker_ns, symbol, {"empty_history": True}, cadence,
                expires_at=now + ttl,
            )
            logger.warning(
                "Empty history fetch for %s (namespace=%s): not cached as history; "
                "empty-history marker stored for %s", symbol, namespace, ttl,
            )
            return df
        self._persist_history(symbol, namespace, cadence, df, now)
        return df

    def _persist_history(
        self,
        symbol: str,
        namespace: str,
        cadence: Cadence,
        df: pd.DataFrame,
        now: datetime,
    ) -> None:
        """Write (or overwrite) a symbol's history blob in ``history_cache``."""
        last_bar_date: Optional[str] = None
        if not df.empty:
            last_bar_date = pd.Timestamp(df.index.max()).strftime("%Y-%m-%d")

        blob = _df_to_blob(df)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO history_cache "
                    "(symbol, namespace, cadence, last_fetched_at, last_bar_date, data) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (symbol, namespace, cadence.value, now.isoformat(), last_bar_date, blob),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        logger.debug(
            "History persisted: %s/%s — %d bars, last bar %s",
            namespace, symbol, len(df), last_bar_date,
        )

    def close(self) -> None:
        """Release the underlying SQLite connection."""
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass


# ─────────────────────────────────────────────────────────────────────────────
# MODULE-LEVEL SINGLETON
# ─────────────────────────────────────────────────────────────────────────────

_DEFAULT_DB_PATH: Path = settings.LOCAL_DATA_ROOT / "api_cache" / "cache.db"
_default_cache: Optional[Cache] = None
_default_cache_lock: threading.Lock = threading.Lock()


def get_default_cache(db_path: Path = _DEFAULT_DB_PATH) -> Cache:
    """Return (or create) the process-wide singleton Cache instance.

    The first call initialises the SQLite DB at *db_path*.  Subsequent calls
    reuse the same object regardless of *db_path* (the path is only honoured
    on the very first call).  For testing, use monkeypatch / ``_inject_cache``
    to substitute a temp-file instance.
    """
    global _default_cache
    with _default_cache_lock:
        if _default_cache is None:
            _default_cache = Cache(db_path)
    return _default_cache


def _inject_cache(cache: Optional[Cache]) -> None:
    """Replace the module-level singleton (for testing only).

    Pass ``None`` to reset to an uninitialised state so the next call to
    ``get_default_cache()`` creates a fresh instance.
    """
    global _default_cache
    with _default_cache_lock:
        _default_cache = cache


# ─────────────────────────────────────────────────────────────────────────────
# @cached DECORATOR
# ─────────────────────────────────────────────────────────────────────────────

#: TTL for a genuinely empty ``@cached`` answer (a non-dividend payer, a name
#: with no analyst ratings), capped at the cadence's own TTL. Long enough that
#: an empty-by-nature lookup does not hit the vendor on every call, short
#: enough that an empty answer from a failed fetch heals within the hour
#: instead of being served for the full 7/90/365-day TTL (the f0335 bug;
#: batch review 13, br013). ``Cache.get_history_incremental`` uses the same cap
#: for its empty-history marker.
EMPTY_RESULT_TTL = timedelta(hours=1)


def _is_empty_result(value: Any) -> bool:
    """True for None and empty frames/containers (``@cached`` stores an empty
    one only for ``EMPTY_RESULT_TTL``; None is never stored)."""
    if value is None:
        return True
    empty = getattr(value, "empty", None)
    if isinstance(empty, bool):
        return empty
    if isinstance(value, (dict, list, tuple, set, frozenset, str, bytes)):
        return len(value) == 0
    return False


def cached(
    namespace: str,
    cadence: Cadence,
    key_fn: Optional[Callable[..., str]] = None,
) -> Callable:
    """Decorate any fetch function with transparent cache lookup and storage.

    Usage
    -----
    ::

        @cached("fundamentals", Cadence.QUARTERLY)
        def fetch_fundamentals(symbol: str) -> dict:
            ...  # slow network call

        data = fetch_fundamentals("AAPL")          # first call: network
        data = fetch_fundamentals("AAPL")          # second call: cache hit
        data = fetch_fundamentals("AAPL", force=True)  # bypass cache

    Parameters
    ----------
    namespace : str
        Cache namespace (e.g. ``"fundamentals"``).
    cadence : Cadence
        Determines the TTL for newly stored entries.
    key_fn : Callable | None
        Optional ``(*args, **kwargs) -> str`` override for building the
        cache key.  Defaults to a repr-based hash of all arguments.

    Notes
    -----
    * A ``force=True`` keyword argument may be passed to the decorated
      function to bypass the cache and force a fresh fetch.
    * The ``force`` kwarg is consumed by the wrapper and is NOT forwarded
      to the underlying function.
    """
    def decorator(fn: Callable) -> Callable:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            force: bool = kwargs.pop("force", False)

            key = key_fn(*args, **kwargs) if key_fn is not None else _make_key(*args, **kwargs)
            store = get_default_cache()

            if not force:
                entry = store.get(namespace, key)
                if entry is not None:
                    logger.info(
                        "Cache hit: %s/%s (age=%.0fs, cadence=%s)",
                        namespace, key, entry.age_seconds, cadence.name,
                    )
                    return entry.value

            if force:
                logger.info("Cache forced refresh: %s/%s", namespace, key)
            else:
                logger.debug("Cache miss: %s/%s (cadence=%s)", namespace, key, cadence.name)

            value = fn(*args, **kwargs)
            if value is None:
                # None is the failed-fetch signal: never stored, so the next
                # call retries.
                logger.info("Cache skip (None result): %s/%s", namespace, key)
                return value
            if _is_empty_result(value):
                # A genuinely empty answer is cached, but only briefly
                # (negative cache): never for the cadence's full 7/90/365-day
                # TTL, where an empty answer from a failed fetch would be
                # served as a hit for days (f0335), and never not at all,
                # which re-hit the vendor on every call (br013).
                ttl = min(CADENCE_TTL[cadence], EMPTY_RESULT_TTL)
                logger.info("Cache store (empty result, %s TTL): %s/%s", ttl, namespace, key)
                store.set(namespace, key, value, cadence,
                          expires_at=datetime.now(timezone.utc) + ttl)
                return value
            store.set(namespace, key, value, cadence)
            return value

        # Expose metadata so tests and Gravity can inspect decoration.
        wrapper._cache_namespace = namespace  # type: ignore[attr-defined]
        wrapper._cache_cadence = cadence      # type: ignore[attr-defined]
        return wrapper

    return decorator
