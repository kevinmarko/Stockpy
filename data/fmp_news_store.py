"""Persisted per-symbol FMP company-news store (FMP PR 3).

One SQLite file at ``LOCAL_DATA_ROOT/fmp_news/news.db`` (never the trading DB)
holds every ``/news/stock`` article the platform has fetched for a symbol, plus
how much of the timeline that store is known to cover. Both news consumers read
it, and only what changed is downloaded:

* the news catalyst signal (``signals/news_catalyst.py::_fetch_company_headlines_fmp``)
* the sentiment ingestion source ``FMPNewsSource`` (``data/sentiment_sources.py``)

Before this store each consumer re-downloaded page 0 of its whole window (up to
``FMP_NEWS_PAGE_LIMIT`` articles, ~50 KB) for every symbol every cycle, and the
two consumers did it independently. FMP bills a rolling 30-day byte window
(``data/fmp_usage.py``), and news was the largest daemon cost.

How :meth:`FMPNewsStore.ensure_fresh` decides what to fetch
------------------------------------------------------------
``news_coverage`` keeps, per symbol, ``[covered_from, covered_to]``: every
article FMP listed with a publish time in that interval at ``covered_to`` is
stored.

0. **Batch refresh** (FMP PR 5, :meth:`FMPNewsStore.refresh_batch`, called once
   per cycle by the news catalyst before its per-symbol reads): the *warm*
   symbols (usable coverage, not recent, not lagging more than
   :data:`BATCH_MAX_LAG_SECONDS`) are refreshed together, ``FMP_NEWS_BATCH_SYMBOLS``
   per request stream. FMP's ``/news/stock?symbols=A,B,C`` returns one
   newest-first stream across the symbols (each row carries its ``symbol``), so
   one walk replaces one request per symbol. Coverage advances for the symbols
   of a batch only when the walk was complete and in order; any other outcome
   changes no coverage and those symbols fall through to the steps below,
   unchanged. Cold, gap, full-walk-due and lagging symbols are never
   batched, nor is a symbol whose batch walk hit ``FMP_NEWS_MAX_PAGES`` earlier
   the same ET day (its rows would be re-downloaded every busy cycle), nor
   the members of a batch whose stream carried a row labelled with a
   non-member symbol (a persistent mislabel would fail it every cycle). FMP
   answers only for the first 25 symbols of ``symbols=``
   (:data:`FMP_NEWS_SYMBOLS_PER_REQUEST_MAX`), so a batch never exceeds that.
   A batch holds its members' locks across its pages (up to
   ``FMP_NEWS_MAX_PAGES`` requests): a concurrent :meth:`ensure_fresh` on one
   of them waits for the lock. With a deadline it waits until the deadline and
   then serves the stored rows with no coverage claim (``lock_timeout``);
   without one it waits for the batch to finish (then finds the symbol recent).

Then, under a per-symbol lock (steps 1-3, the per-symbol path):

1. **Recent** -- coverage reaches the window and ended less than
   :data:`RECENT_FETCH_SECONDS` ago (the other consumer fetched it this
   cycle): no request at all. A caller that needs completeness through a later
   instant (``require_through``, ``FMPNewsSource``) skips this step when the
   coverage ends before that instant.
2. **Newest gap** -- coverage reaches the window: one small page
   (``FMP_NEWS_INCREMENTAL_PAGE_LIMIT``, default 20) with ``from`` = the US/
   Eastern date of ``covered_to - 1 day``. Paging stops at the first page that is
   short, or at a page holding an article already stored *inside* the covered
   interval while every page so far has been newest-first and in order across
   page boundaries (then everything older is covered). A walk that pages
   through ``FMP_NEWS_MAX_PAGES`` without getting there falls through to a full
   walk.
3. **Full walk** -- no coverage, coverage that does not reach the window, or
   the symbol's safety re-walk is due (``NEWS_HEADLINE_FULL_REFRESH_SECONDS``,
   jittered per symbol to 0.5-1.0x, default weekly, to pick up articles FMP
   indexes late or edits): ``FMP_NEWS_PAGE_LIMIT`` pages from the US/Eastern
   date of the window start until a short page. Coverage is recorded only for a
   walk that completed (a short or empty page), or, for a walk that hit
   ``FMP_NEWS_MAX_PAGES`` with every page newest-first and in order, for the
   part it did walk (``[oldest article reached, now]``, flagged ``capped``; the
   newest-gap step then keeps that bounded window current instead of re-walking
   it every cycle). A walk cut by an FMP error or the caller's deadline records
   nothing new.

A call serves at most ``FMP_NEWS_PAGE_LIMIT x FMP_NEWS_MAX_PAGES`` articles, the
newest -- what one full fetch could return -- so a symbol whose stored window
grows past that does not hand its consumers more than a full fetch would.

Articles older than the store's retention (``max(NEWS_LOOKBACK_DAYS,``
:data:`MIN_RETENTION_DAYS` ``)`` days, and never inside the current request's
window, plus a day) are pruned locally; the store never re-downloads them.
With ``NEWS_LOOKBACK_DAYS=0`` (no fixed window) nothing is pruned.

Honesty (CONSTRAINT #4 / #6)
----------------------------
* A failed fetch with nothing stored -- or a stored window that cannot be read
  -- is *unavailable* (``available=False``, ``reached=None``), never "no news".
* ``reached`` / ``complete_through``: ``[reached, complete_through]`` is
  complete in what this call served. Coverage is never reported for a window
  that was not read.
* Coverage is recorded only where a walk completed (or the capped part above).
* An article whose ``publishedDate`` does not parse is not stored: it cannot be
  placed in a window or proven to be in the past.
* Lookahead: a read never returns an article published after the caller's
  ``now``.
* Nothing here raises to the caller: a DB error degrades to the articles this
  call walked (or an unavailable window), logged.

Concurrency: the news catalyst's ``pre_compute`` and the sentiment ingestion
each fan out over 4 threads. A per-symbol in-process lock serialises the two
consumers on one symbol (the second then finds it recent), and is never held
across another symbol's request. A caller with a deadline waits for the lock
only until its deadline, then gets the stored rows with no coverage claim.
SQLite runs in WAL mode with a busy timeout; every operation opens its own
short-lived connection.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

#: Test/ops override of the store directory. The root ``conftest.py`` points
#: it at a per-test directory (``_isolate_fmp_news_store_in_tests``).
_root_override: Optional[Path] = None

DB_FILENAME = "news.db"

#: SQLite busy timeout for every store connection.
BUSY_TIMEOUT_SECONDS = 5.0

#: Coverage that ended this recently is served without asking FMP. The news
#: catalyst and the sentiment ingestion read the same symbols inside one
#: ``pre_compute`` (seconds to a minute apart), so one fetch serves both. An
#: algorithm constant, not a setting: it only has to be longer than one
#: ``pre_compute`` and much shorter than the daemon's cycle interval.
RECENT_FETCH_SECONDS = 300.0

#: Kept past the retention window when pruning (FMP's ``from`` is date-granular).
PRUNE_MARGIN = timedelta(days=1)

#: Shortest retention, in days, whatever ``NEWS_LOOKBACK_DAYS`` is: the longest
#: fixed window a caller asks for (``engine/agent_sentiment.py`` and
#: ``get_symbol_news_catalyst_details`` read 7 days), so a short
#: ``NEWS_LOOKBACK_DAYS`` never prunes what those callers read.
MIN_RETENTION_DAYS = 7

#: How often a caller waiting on another thread's fetch of the same symbol
#: re-checks its deadline.
_LOCK_POLL_SECONDS = 0.25

#: Coverage ending this far after ``now`` is corrupt (clock skew) and ignored.
_FUTURE_SKEW_SECONDS = 300

#: A symbol whose coverage ended longer ago than this is not batched: the batch
#: walks back to the *oldest* member's coverage, so one laggard would make every
#: member's request page that far. It is left to the per-symbol path. An
#: algorithm constant (6 h: several missed hourly cycles), not a setting.
BATCH_MAX_LAG_SECONDS = 6 * 3600.0

#: FMP's ``/news/stock`` silently answers only for the FIRST 25 symbols of
#: ``symbols=``. Probed live on the real key 2026-12-01 (FMP PR 5 review): with 24
#: or 25 symbols the last-listed symbol's articles come back; with 26 or 50 the
#: symbols past position 25 are dropped with no error and fewer rows. A batch
#: larger than this would advance coverage for members FMP never answered for, so
#: the chunk size is capped here whatever ``FMP_NEWS_BATCH_SYMBOLS`` says.
FMP_NEWS_SYMBOLS_PER_REQUEST_MAX = 25

#: Symbols whose batch walk hit ``FMP_NEWS_MAX_PAGES`` -> the ET date it happened.
#: Such a symbol is left to the per-symbol path for the rest of that ET day: the
#: capped batch stores rows but no coverage, so batching it again every busy cycle
#: would only re-download the same rows (FMP PR 5 review, F3).
_BATCH_CAPPED_DAY: Dict[str, str] = {}


#: Symbols whose batch stream carried a row labelled with a symbol outside the
#: batch (or none) -> the ET date. If FMP labels one member differently every
#: time (BRK.B vs BRK-B, an empty symbol), that batch would fail every cycle, so
#: its members take the per-symbol path for the rest of that ET day (R1).
_BATCH_FOREIGN_DAY: Dict[str, str] = {}


def reset_batch_capped() -> None:
    """Forget which symbols hit the batch page ceiling or were mislabelled
    (tests; manual reset)."""
    _BATCH_CAPPED_DAY.clear()
    _BATCH_FOREIGN_DAY.clear()


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS news_articles (
        symbol            TEXT NOT NULL,
        ident             TEXT NOT NULL,
        url               TEXT,
        published_at_utc  INTEGER NOT NULL,
        title             TEXT NOT NULL,
        site              TEXT,
        fetched_at        INTEGER NOT NULL,
        PRIMARY KEY (symbol, ident)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_news_articles_symbol_published "
    "ON news_articles (symbol, published_at_utc)",
    """
    CREATE TABLE IF NOT EXISTS news_coverage (
        symbol              TEXT PRIMARY KEY,
        covered_from_utc    INTEGER NOT NULL,
        covered_to_utc      INTEGER NOT NULL,
        last_full_walk_utc  INTEGER,
        capped              INTEGER NOT NULL DEFAULT 0,
        updated_at          INTEGER NOT NULL
    )
    """,
)

# Per-symbol locks (a lock registry: holds locks, never data).
_SYMBOL_LOCKS: Dict[str, threading.Lock] = {}
_SYMBOL_LOCKS_GUARD = threading.Lock()


def store_dir() -> Path:
    """``LOCAL_DATA_ROOT/fmp_news`` (or the test override)."""
    if _root_override is not None:
        return Path(_root_override)
    from settings import settings

    return Path(settings.LOCAL_DATA_ROOT) / "fmp_news"


def db_path() -> Path:
    return store_dir() / DB_FILENAME


def _symbol_lock(symbol: str) -> threading.Lock:
    with _SYMBOL_LOCKS_GUARD:
        lock = _SYMBOL_LOCKS.get(symbol)
        if lock is None:
            lock = threading.Lock()
            _SYMBOL_LOCKS[symbol] = lock
        return lock


def full_walk_interval_seconds(symbol: str, base_seconds: float) -> float:
    """``base_seconds`` scaled by a fixed per-symbol factor in [0.5, 1.0].

    ``zlib.crc32`` (not the per-process salted ``hash()``) so a symbol keeps the
    same interval across restarts and a universe filled in one cycle does not
    re-walk in one cycle. Never longer than ``base_seconds``."""
    frac = zlib.crc32(str(symbol).upper().encode("utf-8")) / float(0xFFFFFFFF)
    return float(base_seconds) * (0.5 + 0.5 * frac)


def article_ident(url: Any, title: Any, published_epoch: Optional[int]) -> str:
    """Dedup key of one article: url (else title) plus its publish epoch (the
    identity the news catalyst's old in-memory window cache deduped on)."""
    head = str(url) if url else str(title or "")
    return f"{head}|{'' if published_epoch is None else int(published_epoch)}"


def _page_is_newest_first(stamps: Sequence[int]) -> bool:
    return all(a >= b for a, b in zip(stamps, stamps[1:]))


def _to_dt(epoch: Optional[int]) -> Optional[datetime]:
    if epoch is None:
        return None
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc)


def _et_date(moment: datetime) -> str:
    """US/Eastern calendar date of ``moment`` (FMP's own clock for
    ``publishedDate``, so its ``from``/``to`` dates are read the same way)."""
    from data.fmp_client import NEWS_TZ

    return moment.astimezone(NEWS_TZ).date().isoformat()


@dataclass
class NewsWindow:
    """What :meth:`FMPNewsStore.ensure_fresh` served for one symbol.

    ``articles``: newest first, each ``{"headline", "datetime" (epoch s, UTC),
    "url", "source", "_provider": "fmp"}``, published in ``[window_start, now]``,
    at most ``FMP_NEWS_PAGE_LIMIT x FMP_NEWS_MAX_PAGES`` of them.
    ``available``: False when nothing real could be served -- the store holds no
    coverage for the symbol and this call's fetch did not complete, or the
    stored window could not be read -- "unavailable", not "no news".
    ``reached`` / ``complete_through``: ``[reached, complete_through]`` is
    complete in ``articles`` (both ``None`` when nothing is). ``covered_from``/
    ``covered_to`` are set only when this call leaves current stored coverage.
    """

    symbol: str
    articles: List[Dict[str, Any]] = field(default_factory=list)
    available: bool = False
    reached: Optional[datetime] = None
    complete_through: Optional[datetime] = None
    covered_from: Optional[datetime] = None
    covered_to: Optional[datetime] = None
    capped: bool = False
    mode: str = "none"  # recent | incremental | full_walk | failed | lock_timeout
    complete: bool = False  # this call left current stored coverage of the window
    requests: int = 0


@dataclass
class _Coverage:
    covered_from: int
    covered_to: int
    last_full_walk: Optional[int]
    capped: bool


@dataclass
class _Walk:
    articles: List[Dict[str, Any]] = field(default_factory=list)  # stored-row dicts
    requests: int = 0
    pages_ok: int = 0
    complete: bool = False  # ended on its own (short/empty page or reached coverage)
    capped: bool = False  # paged through FMP_NEWS_MAX_PAGES without ending
    cut: bool = False  # an FMP error, a bad payload or the deadline stopped it
    # Every page newest-first and in order across page boundaries: only then
    # is "[oldest article reached, now] is complete" true of a partial walk.
    ordered: bool = True
    # A batch stream row named a symbol outside the batch (or none): the stream
    # is not what was asked for, so nothing may be claimed from it.
    foreign: bool = False
    foreign_symbol: Optional[str] = None  # the first offending label ("" when blank)

    def oldest(self) -> Optional[int]:
        stamps = [a["published"] for a in self.articles]
        return min(stamps) if stamps else None


@dataclass
class BatchRefresh:
    """What :meth:`FMPNewsStore.refresh_batch` did.

    ``refreshed``: symbols whose coverage advanced to ``now``. ``skipped``:
    ``{reason: count}`` for every other requested symbol (``cold_or_gap``,
    ``full_walk_due``, ``recent``, ``lagging``, ``lock_held``,
    ``incomplete_walk``, ``capped_today``, ``foreign_label``, ``batch_error``,
    ``write_failed``): each is left to
    :meth:`FMPNewsStore.ensure_fresh`, which handles it as it always has."""

    requests: int = 0
    batches: int = 0
    refreshed: List[str] = field(default_factory=list)
    skipped: Dict[str, int] = field(default_factory=dict)

    def skip(self, reason: str, count: int = 1) -> None:
        if count > 0:
            self.skipped[reason] = self.skipped.get(reason, 0) + int(count)


@dataclass
class _Rules:
    """Retention / prune / re-walk rules of one call, shared by the per-symbol
    and the batch path so the two cannot drift."""

    now_ts: int
    ws_ts: int
    retention_start: datetime
    retention_ts: int
    prune_before: Optional[int]
    rewalk: float


def _rules_for(window_start: datetime, now: datetime) -> _Rules:
    from settings import settings

    news_days = int(getattr(settings, "NEWS_LOOKBACK_DAYS", 0) or 0)
    retention_start = window_start
    prune_before: Optional[int] = None
    if news_days > 0:
        # One canonical start for every consumer of NEWS_LOOKBACK_DAYS: the
        # earlier of ``now - days`` (FMPNewsSource's window) and 00:00 US/
        # Eastern of that UTC date (the news catalyst's served window). Both
        # consumers' windows then reach the same stored coverage, so neither
        # re-walks what the other just walked.
        from data.fmp_client import NEWS_TZ

        lb = now - timedelta(days=news_days)
        et_midnight = datetime.combine(
            lb.astimezone(timezone.utc).date(), dt_time(0, 0), tzinfo=NEWS_TZ,
        ).astimezone(timezone.utc)
        retention_start = min(window_start, lb, et_midnight)
        # A fixed retention (the longest consumer window), never inside
        # this request's own window.
        fixed = now - timedelta(days=max(news_days, MIN_RETENTION_DAYS))
        prune_before = int((min(fixed, retention_start) - PRUNE_MARGIN).timestamp())
    try:
        rewalk = float(getattr(settings, "NEWS_HEADLINE_FULL_REFRESH_SECONDS", 0.0))
    except (TypeError, ValueError):
        rewalk = 0.0
    if not (rewalk == rewalk) or rewalk in (float("inf"), float("-inf")):
        rewalk = 0.0
    return _Rules(
        now_ts=int(now.timestamp()),
        ws_ts=int(window_start.timestamp()),
        retention_start=retention_start,
        retention_ts=int(retention_start.timestamp()),
        prune_before=prune_before,
        rewalk=rewalk,
    )


def _coverage_state(
    sym: str, cov: Optional[_Coverage], rules: _Rules,
) -> Tuple[Optional[_Coverage], bool, bool]:
    """``(cov, full_walk_due, usable)``: ``cov`` is None when absent, corrupt or
    from a skewed clock; ``usable`` = coverage reaches retention, is current to
    retention and no safety re-walk is due."""
    now_ts = rules.now_ts
    if cov is not None and not (cov.covered_from <= cov.covered_to <= now_ts + _FUTURE_SKEW_SECONDS):
        cov = None  # corrupt or from a skewed clock: walk again
    full_walk_due = rules.rewalk <= 0.0
    if cov is not None and not full_walk_due:
        last = cov.last_full_walk
        full_walk_due = (
            last is None
            or last > now_ts + _FUTURE_SKEW_SECONDS
            or now_ts - last >= full_walk_interval_seconds(sym, rules.rewalk)
        )
    reaches = cov is not None and (cov.covered_from <= rules.retention_ts or cov.capped)
    usable = cov is not None and reaches and cov.covered_to >= rules.retention_ts and not full_walk_due
    return cov, full_walk_due, bool(usable)


class FMPNewsStore:
    """See the module docstring. Cheap to construct (resolves a path only)."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = Path(path) if path is not None else db_path()

    @property
    def path(self) -> Path:
        return self._path

    # ------------------------------------------------------------------ DB
    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._path), timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
        try:
            conn.execute(f"PRAGMA busy_timeout={int(BUSY_TIMEOUT_SECONDS * 1000)}")
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:  # pragma: no cover - e.g. a read-only FS
                pass
            for ddl in _SCHEMA:
                conn.execute(ddl)
            yield conn
        finally:
            conn.close()

    def _read_coverage(self, conn: sqlite3.Connection, symbol: str) -> Optional[_Coverage]:
        row = conn.execute(
            "SELECT covered_from_utc, covered_to_utc, last_full_walk_utc, capped "
            "FROM news_coverage WHERE symbol = ?",
            (symbol,),
        ).fetchone()
        if row is None:
            return None
        return _Coverage(int(row[0]), int(row[1]), None if row[2] is None else int(row[2]), bool(row[3]))

    def coverage(self, symbol: str) -> Optional[Tuple[datetime, datetime]]:
        """The stored ``(covered_from, covered_to)`` for ``symbol`` (UTC), or None."""
        try:
            with self._connect() as conn:
                cov = self._read_coverage(conn, str(symbol).strip().upper())
        except sqlite3.Error as exc:
            logger.warning("FMPNewsStore.coverage(%s) failed: %s", symbol, exc)
            return None
        if cov is None:
            return None
        return _to_dt(cov.covered_from), _to_dt(cov.covered_to)  # type: ignore[return-value]

    def _known_covered(self, conn: sqlite3.Connection, symbol: str, idents: Sequence[str]) -> bool:
        if not idents:
            return False
        placeholders = ",".join("?" for _ in idents)
        row = conn.execute(
            f"SELECT 1 FROM news_articles WHERE symbol = ? AND ident IN ({placeholders}) LIMIT 1",  # nosec B608
            (symbol, *idents),
        ).fetchone()
        return row is not None

    def _write(
        self,
        symbol: str,
        articles: Sequence[Dict[str, Any]],
        coverage: Optional[_Coverage],
        prune_before: Optional[int],
        now_ts: int,
    ) -> None:
        self._write_many([(symbol, articles, coverage, prune_before)], now_ts)

    def _write_many(
        self,
        items: Sequence[Tuple[str, Sequence[Dict[str, Any]], Optional[_Coverage], Optional[int]]],
        now_ts: int,
    ) -> None:
        """One ``BEGIN IMMEDIATE`` transaction over ``(symbol, articles,
        coverage, prune_before)`` entries: the per-symbol write is the one-entry
        case, the batch refresh writes the whole batch atomically."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for symbol, articles, coverage, prune_before in items:
                    self._write_symbol(conn, symbol, articles, coverage, prune_before, now_ts)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _write_symbol(
        conn: sqlite3.Connection,
        symbol: str,
        articles: Sequence[Dict[str, Any]],
        coverage: Optional[_Coverage],
        prune_before: Optional[int],
        now_ts: int,
    ) -> None:
        if articles:
            conn.executemany(
                "INSERT OR REPLACE INTO news_articles "
                "(symbol, ident, url, published_at_utc, title, site, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (symbol, a["ident"], a["url"], a["published"], a["title"], a["site"], now_ts)
                    for a in articles
                ],
            )
        if coverage is not None:
            conn.execute(
                "INSERT OR REPLACE INTO news_coverage "
                "(symbol, covered_from_utc, covered_to_utc, last_full_walk_utc, capped, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    symbol, int(coverage.covered_from), int(coverage.covered_to),
                    coverage.last_full_walk, int(bool(coverage.capped)), now_ts,
                ),
            )
        if prune_before is not None:
            conn.execute(
                "DELETE FROM news_articles WHERE symbol = ? AND published_at_utc < ?",
                (symbol, int(prune_before)),
            )
            # The store no longer holds anything older, so it no longer
            # claims to cover it either.
            conn.execute(
                "UPDATE news_coverage SET covered_from_utc = ? "
                "WHERE symbol = ? AND covered_from_utc < ?",
                (int(prune_before), symbol, int(prune_before)),
            )

    def _read_rows(self, symbol: str, since: datetime, until: datetime) -> Optional[List[Dict[str, Any]]]:
        """Stored articles published in ``[since, until]``, newest first, or
        ``None`` when the read failed (never ``[]`` for a failure)."""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT title, published_at_utc, url, site FROM news_articles "
                    "WHERE symbol = ? AND published_at_utc >= ? AND published_at_utc <= ? "
                    "ORDER BY published_at_utc DESC, ident ASC",
                    (symbol, int(since.timestamp()), int(until.timestamp())),
                ).fetchall()
        except sqlite3.Error as exc:
            logger.warning("FMPNewsStore: window read for %s failed: %s", symbol, exc)
            return None
        return [_public(title, ts, url, site) for title, ts, url, site in rows]

    def read_window(self, symbol: str, since: datetime, until: datetime) -> List[Dict[str, Any]]:
        """Stored articles for ``symbol`` published in ``[since, until]``,
        newest first (see :class:`NewsWindow` for the dict shape). ``[]`` on a
        read failure (logged); :meth:`ensure_fresh` tells the two apart."""
        rows = self._read_rows(str(symbol).strip().upper(), since, until)
        return rows if rows is not None else []

    # ------------------------------------------------------------- fetching
    @staticmethod
    def _parse_page(batch: Sequence[Any]) -> List[Dict[str, Any]]:
        from data.fmp_client import parse_news_published_date

        out: List[Dict[str, Any]] = []
        for art in batch:
            if not isinstance(art, dict):
                continue
            title = str(art.get("title") or "")
            if not title:
                continue
            as_of = parse_news_published_date(str(art.get("publishedDate", "")))
            if as_of is None:
                continue  # cannot be windowed or shown to be in the past
            published = int(as_of.timestamp())
            url = art.get("url") or None
            out.append({
                "symbol": str(art.get("symbol") or "").strip().upper(),
                "ident": article_ident(url, title, published),
                "url": str(url) if url else None,
                "published": published,
                "title": title,
                "site": str(art.get("site") or art.get("publisher") or "fmp"),
            })
        return out

    @staticmethod
    def _request(symbol: str, from_date: str, to_date: str, page: int, limit: int) -> Any:
        # Module attribute looked up at call time: one shared FMP client,
        # throttle, timeout and byte ledger (data/fmp_client.py), and tests
        # patch ``data.fmp_client.stock_news``.
        from data import fmp_client

        return fmp_client.stock_news(
            symbol, from_date=from_date, to_date=to_date, page=page, limit=limit,
        )

    def _walk(
        self,
        symbol: str,
        *,
        from_date: str,
        to_date: str,
        limit: int,
        max_pages: int,
        deadline_exceeded: Optional[Callable[[], bool]],
        stop_on_covered: Optional[Tuple[sqlite3.Connection, int]] = None,
    ) -> _Walk:
        """Page newest-first from page 0. ``stop_on_covered=(conn, covered_to)``
        also ends the walk at a page holding an article already stored with a
        publish time at or before ``covered_to``, provided every page so far was
        newest-first and in order across page boundaries."""
        from data.fmp_client import FMPUnavailable

        walk = _Walk()
        last_stamp: Optional[int] = None
        for page in range(max(1, int(max_pages))):
            if deadline_exceeded is not None and deadline_exceeded():
                walk.cut = True
                return walk
            walk.requests += 1
            try:
                batch = self._request(symbol, from_date, to_date, page, limit)
            except FMPUnavailable as exc:
                logger.info("FMPNewsStore: stock_news(%s) page %d unavailable: %s", symbol, page, exc)
                walk.cut = True
                return walk
            if not isinstance(batch, list):
                walk.cut = True
                return walk
            walk.pages_ok += 1
            if not batch:
                walk.complete = True
                return walk
            items = self._parse_page(batch)
            walk.articles.extend(items)
            stamps = [a["published"] for a in items]
            if not _page_is_newest_first(stamps) or (
                last_stamp is not None and stamps and stamps[0] > last_stamp
            ):
                walk.ordered = False
            if stamps:
                last_stamp = stamps[-1]
            if stop_on_covered is not None and walk.ordered:
                conn, covered_to = stop_on_covered
                inside = [a["ident"] for a in items if a["published"] <= covered_to]
                if inside and self._known_covered(conn, symbol, inside):
                    walk.complete = True
                    return walk
            if len(batch) < limit:
                walk.complete = True
                return walk
        walk.capped = True
        return walk

    def ensure_fresh(
        self,
        symbol: str,
        window_start: datetime,
        *,
        now: Optional[datetime] = None,
        deadline_exceeded: Optional[Callable[[], bool]] = None,
        require_through: Optional[datetime] = None,
    ) -> NewsWindow:
        """Bring ``symbol``'s stored news up to ``now`` (fetching only what can
        have changed, see the module docstring) and return the stored articles
        published in ``[window_start, now]``. Never raises.

        The caller gates on ``FMP_NEWS_ENABLED`` + ``FMP_API_KEY``.
        ``deadline_exceeded`` is called once before each page request (and, only
        while another thread holds this symbol's lock, while waiting for it).
        ``require_through``: the caller needs ``[reached, require_through]``
        complete, so coverage ending before it is never served as "recent"."""
        sym = str(symbol).strip().upper()
        now = now if now is not None else datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        if window_start.tzinfo is None:
            window_start = window_start.replace(tzinfo=timezone.utc)
        if require_through is not None and require_through.tzinfo is None:
            require_through = require_through.replace(tzinfo=timezone.utc)
        try:
            lock = _symbol_lock(sym)
            if not lock.acquire(blocking=False):
                if deadline_exceeded is None:
                    lock.acquire()
                else:
                    while not lock.acquire(timeout=_LOCK_POLL_SECONDS):
                        if deadline_exceeded():
                            return self._serve_stored(sym, window_start, now, mode="lock_timeout")
            try:
                return self._ensure_fresh_locked(
                    sym, window_start, now, deadline_exceeded, require_through,
                )
            finally:
                lock.release()
        except Exception as exc:  # CONSTRAINT #6
            logger.warning("FMPNewsStore.ensure_fresh(%s) failed: %s", sym, exc)
            return NewsWindow(symbol=sym, mode="failed")

    def _serve_stored(self, sym: str, window_start: datetime, now: datetime, *, mode: str) -> NewsWindow:
        """The stored rows with no fetch and no coverage claim (``reached`` is
        None): the caller ran out of time waiting for another thread's fetch."""
        window = NewsWindow(symbol=sym, mode=mode)
        try:
            with self._connect() as conn:
                cov = self._read_coverage(conn, sym)
        except sqlite3.Error:
            return window
        rows = self._read_rows(sym, window_start, now)
        if rows is None:
            return window
        window.articles = rows[: _serve_cap()]
        window.available = cov is not None
        return window

    def _ensure_fresh_locked(
        self,
        sym: str,
        window_start: datetime,
        now: datetime,
        deadline_exceeded: Optional[Callable[[], bool]],
        require_through: Optional[datetime],
    ) -> NewsWindow:
        from settings import settings

        rules = _rules_for(window_start, now)
        now_ts, ws_ts = rules.now_ts, rules.ws_ts
        retention_start, retention_ts, prune_before = (
            rules.retention_start, rules.retention_ts, rules.prune_before,
        )
        to_date = now.astimezone(timezone.utc).date().isoformat()  # >= the ET date: never narrower
        page_limit = max(1, int(getattr(settings, "FMP_NEWS_PAGE_LIMIT", 100) or 100))
        inc_limit = max(1, int(getattr(settings, "FMP_NEWS_INCREMENTAL_PAGE_LIMIT", 20) or 20))
        max_pages = max(1, int(getattr(settings, "FMP_NEWS_MAX_PAGES", 10) or 10))

        db_ok = True
        cov: Optional[_Coverage] = None
        try:
            with self._connect() as conn:
                cov = self._read_coverage(conn, sym)
        except sqlite3.Error as exc:
            logger.warning("FMPNewsStore: coverage read for %s failed: %s", sym, exc)
            db_ok = False
        cov, _full_walk_due, usable = _coverage_state(sym, cov, rules)
        through_ok = require_through is None or (
            cov is not None and cov.covered_to >= int(require_through.timestamp())
        )

        window = NewsWindow(symbol=sym)
        walk: Optional[_Walk] = None
        new_cov: Optional[_Coverage] = None

        if usable and through_ok and now_ts - cov.covered_to < RECENT_FETCH_SECONDS:  # type: ignore[union-attr]
            window.mode = "recent"
        elif usable and db_ok:
            window.mode = "incremental"
            from_date = _et_date(_to_dt(cov.covered_to) - timedelta(days=1))  # type: ignore[union-attr,operator]
            with self._connect() as conn:
                walk = self._walk(
                    sym, from_date=from_date, to_date=to_date, limit=inc_limit,
                    max_pages=max_pages, deadline_exceeded=deadline_exceeded,
                    stop_on_covered=(conn, cov.covered_to),  # type: ignore[union-attr]
                )
            window.requests += walk.requests
            if walk.complete:
                new_cov = _Coverage(cov.covered_from, now_ts, cov.last_full_walk, cov.capped)  # type: ignore[union-attr]
            elif walk.capped:
                # More new articles than FMP_NEWS_MAX_PAGES small pages hold,
                # without reaching the covered interval: re-walk rather than
                # splice across a possible gap.
                self._store_best_effort(sym, walk.articles, None, None, now_ts)
                window.mode = "full_walk"
                walk = None
        if window.mode not in ("recent", "incremental"):
            window.mode = "full_walk"
            walk = self._walk(
                sym, from_date=_et_date(retention_start), to_date=to_date, limit=page_limit,
                max_pages=max_pages, deadline_exceeded=deadline_exceeded,
            )
            window.requests += walk.requests
            if walk.complete:
                new_cov = _Coverage(retention_ts, now_ts, now_ts, False)
            elif walk.capped and walk.ordered and walk.oldest() is not None:
                oldest = max(int(walk.oldest()), retention_ts)  # type: ignore[arg-type]
                new_cov = _Coverage(min(oldest, now_ts), now_ts, now_ts, True)

        wrote = False
        if walk is not None and db_ok:
            if new_cov is not None and prune_before is not None and new_cov.covered_from < prune_before:
                new_cov.covered_from = prune_before  # nothing older is kept
            wrote = self._store_best_effort(sym, walk.articles, new_cov, prune_before, now_ts)

        # ---- serve: the stored window (plus this call's walk if it could not
        # be written), or the walk alone if the stored window cannot be read.
        stored = self._read_rows(sym, window_start, now) if db_ok else None
        walk_rows: List[Dict[str, Any]] = []
        if walk is not None:
            for a in walk.articles:
                if ws_ts <= a["published"] <= now_ts:
                    walk_rows.append(_public(a["title"], a["published"], a["url"], a["site"]))
        if stored is not None:
            articles = stored if (walk is None or wrote) else _merge(stored, walk_rows)
        else:
            articles = _merge([], walk_rows)

        # ---- what is complete in what is served
        reached: Optional[int] = None
        through: Optional[int] = None
        if window.mode == "recent":
            if stored is not None:
                reached, through = cov.covered_from, cov.covered_to  # type: ignore[union-attr]
        elif walk is not None and new_cov is not None:
            through = now_ts
            if window.mode == "incremental":
                # The newest gap joins the old coverage only if that stored
                # part was read; else just the walk (newest-first) stands.
                if stored is not None:
                    reached = cov.covered_from  # type: ignore[union-attr]
                elif walk.ordered and walk.oldest() is not None:
                    reached = max(int(walk.oldest()), ws_ts)  # type: ignore[arg-type]
            else:
                reached = new_cov.covered_from
        elif walk is not None and walk.pages_ok > 0 and walk.ordered and walk.oldest() is not None:
            # Cut part-way: an in-order newest-first stream is complete from the
            # oldest article it reached up to now (nothing recorded in the store).
            reached, through = max(int(walk.oldest()), ws_ts), now_ts  # type: ignore[arg-type]
        if reached is None:
            through = None

        cap = _serve_cap()
        if len(articles) > cap:
            articles = articles[:cap]
            if reached is not None:
                # Only the newest ``cap`` are served: claim no further back.
                reached = max(reached, int(articles[-1]["datetime"]))
        window.articles = articles
        if reached is not None:
            window.reached = _to_dt(reached)
            window.complete_through = _to_dt(through)

        persisted = new_cov is not None and wrote
        # Coverage is reported only alongside a window that was actually read.
        if stored is not None and (window.mode == "recent" or persisted):
            final = cov if window.mode == "recent" else new_cov
            window.complete = True
            window.covered_from = _to_dt(final.covered_from)  # type: ignore[union-attr]
            window.covered_to = _to_dt(final.covered_to)  # type: ignore[union-attr]
            window.capped = bool(final.capped)  # type: ignore[union-attr]

        # Available: something real was served -- the stored window was read
        # and the store covers the symbol (or this call fetched it), or this
        # call's own walk got through. Otherwise: unavailable, not "no news".
        walk_got_data = walk is not None and (walk.complete or walk.capped or bool(walk.articles))
        if stored is not None:
            window.available = bool(cov is not None or new_cov is not None or walk_got_data)
        else:
            window.available = walk_got_data
        if not window.available:
            window.mode = "failed"
        return window

    # ------------------------------------------------------- batch refresh
    def refresh_batch(
        self,
        symbols: Sequence[str],
        window_start: datetime,
        *,
        now: Optional[datetime] = None,
        deadline_exceeded: Optional[Callable[[], bool]] = None,
    ) -> BatchRefresh:
        """Refresh the *warm* ``symbols`` with one merged ``/news/stock`` stream
        per batch of ``FMP_NEWS_BATCH_SYMBOLS`` (FMP PR 5), and leave every other
        symbol to :meth:`ensure_fresh`, which then behaves exactly as before.
        Never raises. ``FMP_NEWS_BATCH_SYMBOLS <= 1`` makes this a no-op.

        A symbol's coverage advances to ``now`` only when its batch's walk was
        complete and in order (see :meth:`_walk_batch`); an FMP error, a cut by
        ``deadline_exceeded``, an out-of-order stream or ``FMP_NEWS_MAX_PAGES``
        changes no coverage."""
        result = BatchRefresh()
        try:
            now = now if now is not None else datetime.now(timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            if window_start.tzinfo is None:
                window_start = window_start.replace(tzinfo=timezone.utc)
            self._refresh_batch(result, symbols, window_start, now, deadline_exceeded)
        except Exception as exc:  # CONSTRAINT #6
            logger.warning("FMPNewsStore.refresh_batch failed: %s", exc)
        if result.batches or result.skipped:
            logger.info(
                "FMPNewsStore.refresh_batch: %d request(s) in %d batch(es); refreshed %d; skipped %s",
                result.requests, result.batches, len(result.refreshed),
                dict(sorted(result.skipped.items())) or "none",
            )
        return result

    @staticmethod
    def _batch_reason(sym: str, cov: Optional[_Coverage], rules: _Rules) -> Tuple[Optional[str], Optional[_Coverage]]:
        """``(skip_reason, cov)``: reason is None when ``sym`` is eligible for a
        batch (warm: usable, not recent, not lagging)."""
        cov, full_walk_due, usable = _coverage_state(sym, cov, rules)
        if cov is None:
            return "cold_or_gap", None
        if full_walk_due:
            return "full_walk_due", cov
        if not usable:
            return "cold_or_gap", cov
        age = rules.now_ts - cov.covered_to
        if age < RECENT_FETCH_SECONDS:
            return "recent", cov
        if age > BATCH_MAX_LAG_SECONDS:
            return "lagging", cov
        today = _et_date(_to_dt(rules.now_ts))  # type: ignore[arg-type]
        if _BATCH_CAPPED_DAY.get(sym) == today:
            return "capped_today", cov
        if _BATCH_FOREIGN_DAY.get(sym) == today:
            return "foreign_label", cov
        return None, cov

    def _refresh_batch(
        self,
        result: BatchRefresh,
        symbols: Sequence[str],
        window_start: datetime,
        now: datetime,
        deadline_exceeded: Optional[Callable[[], bool]],
    ) -> None:
        from settings import settings

        batch_n = int(getattr(settings, "FMP_NEWS_BATCH_SYMBOLS", 20) or 0)
        if batch_n <= 1:
            return
        # FMP answers only for the first 25 listed symbols: never send more.
        batch_n = min(batch_n, FMP_NEWS_SYMBOLS_PER_REQUEST_MAX)
        syms: List[str] = []
        seen: set = set()
        for raw in symbols:
            sym = str(raw or "").strip().upper()
            if sym and sym not in seen:
                seen.add(sym)
                syms.append(sym)
        if not syms:
            return
        rules = _rules_for(window_start, now)
        try:
            with self._connect() as conn:
                covs = {sym: self._read_coverage(conn, sym) for sym in syms}
        except sqlite3.Error as exc:
            logger.warning("FMPNewsStore.refresh_batch: coverage read failed: %s", exc)
            result.skip("db_error", len(syms))
            return
        eligible: List[Tuple[str, _Coverage]] = []
        for sym in syms:
            reason, cov = self._batch_reason(sym, covs[sym], rules)
            if reason is not None:
                result.skip(reason)
            else:
                eligible.append((sym, cov))  # type: ignore[arg-type]
        # Newest-covered first (symbol as a tiebreak): similar cursors share a
        # batch, so the merged walk does not page back for a stale member.
        eligible.sort(key=lambda sc: (-sc[1].covered_to, sc[0]))
        to_date = now.astimezone(timezone.utc).date().isoformat()  # >= the ET date: never narrower
        limit = max(1, int(getattr(settings, "FMP_NEWS_BATCH_PAGE_LIMIT", 20) or 20))
        max_pages = max(1, int(getattr(settings, "FMP_NEWS_MAX_PAGES", 10) or 10))
        for i in range(0, len(eligible), batch_n):
            chunk = [sym for sym, _cov in eligible[i:i + batch_n]]
            try:
                self._refresh_one_batch(
                    result, chunk, rules, to_date, limit, max_pages, deadline_exceeded,
                )
            except Exception as exc:  # CONSTRAINT #6: one bad batch never aborts the rest
                logger.warning("FMPNewsStore.refresh_batch: batch of %d failed: %s", len(chunk), exc)
                result.skip("batch_error", len(chunk))

    def _refresh_one_batch(
        self,
        result: BatchRefresh,
        chunk: Sequence[str],
        rules: _Rules,
        to_date: str,
        limit: int,
        max_pages: int,
        deadline_exceeded: Optional[Callable[[], bool]],
    ) -> None:
        # A symbol another thread is fetching is dropped, never waited for.
        locked: List[Tuple[str, threading.Lock]] = []
        try:
            for sym in chunk:
                lock = _symbol_lock(sym)
                if lock.acquire(blocking=False):
                    locked.append((sym, lock))
                else:
                    result.skip("lock_held")
            if not locked:
                return
            with self._connect() as conn:
                # Re-read under the locks: another thread may have refreshed a
                # symbol since the eligibility pass.
                members: Dict[str, _Coverage] = {}
                for sym, _lock in locked:
                    reason, cov = self._batch_reason(sym, self._read_coverage(conn, sym), rules)
                    if reason is not None:
                        result.skip(reason)
                    else:
                        members[sym] = cov  # type: ignore[assignment]
                if not members:
                    return
                cursor = min(c.covered_to for c in members.values())
                from_date = _et_date(_to_dt(cursor) - timedelta(days=1))  # type: ignore[operator]
                ordered_members = [sym for sym, _lock in locked if sym in members]
                walk = self._walk_batch(
                    conn, ordered_members, from_date=from_date, to_date=to_date, limit=limit,
                    max_pages=max_pages, deadline_exceeded=deadline_exceeded,
                    cursor=cursor, now_ts=rules.now_ts,
                )
            result.requests += walk.requests
            result.batches += 1
            day = _et_date(_to_dt(rules.now_ts))  # type: ignore[arg-type]
            if walk.capped:
                for sym in ordered_members:
                    _BATCH_CAPPED_DAY[sym] = day
            if walk.foreign:
                for sym in ordered_members:
                    _BATCH_FOREIGN_DAY[sym] = day
                logger.warning(
                    "FMPNewsStore: batch stream (first member %s) carried a row labelled %r, "
                    "not a member: nothing claimed, the batch's %d symbols use the per-symbol "
                    "path for the rest of the ET day",
                    ordered_members[0], walk.foreign_symbol, len(ordered_members),
                )
            by_symbol: Dict[str, List[Dict[str, Any]]] = {sym: [] for sym in ordered_members}
            for a in walk.articles:
                by_symbol[a["symbol"]].append(a)
            if walk.complete and walk.ordered:
                items = [
                    (sym, self._dedupe(by_symbol[sym]),
                     _Coverage(members[sym].covered_from, rules.now_ts,
                               members[sym].last_full_walk, members[sym].capped),
                     rules.prune_before)
                    for sym in ordered_members
                ]
                if self._store_many_best_effort(items, rules.now_ts):
                    result.refreshed.extend(ordered_members)
                else:
                    result.skip("write_failed", len(ordered_members))
            else:
                # Nothing claimed: keep what was downloaded, advance no coverage.
                self._store_many_best_effort(
                    [(sym, self._dedupe(by_symbol[sym]), None, None) for sym in ordered_members],
                    rules.now_ts,
                )
                result.skip("incomplete_walk", len(ordered_members))
        finally:
            for _sym, lock in locked:
                lock.release()

    def _walk_batch(
        self,
        conn: sqlite3.Connection,
        batch: Sequence[str],
        *,
        from_date: str,
        to_date: str,
        limit: int,
        max_pages: int,
        deadline_exceeded: Optional[Callable[[], bool]],
        cursor: int,
        now_ts: int,
    ) -> _Walk:
        """Page the merged newest-first stream of ``batch`` from page 0.

        ``walk.complete`` only when everything newer than ``cursor`` (the oldest
        coverage in the batch) has been walked for every symbol: (a) every page
        so far is newest-first and in order across page boundaries AND a page
        holds an article already stored for its own symbol with a publish time
        at or before ``cursor``, or (b) a page is short or empty (the stream is
        exhausted back to ``from_date``). An FMP error, a bad payload, a
        deadline cut or ``max_pages`` reached is not complete, and neither is a
        stream with a row for a symbol outside the batch (or with none). Rows
        published after ``now`` (+ clock skew) are dropped; every kept row
        carries its upper-cased ``symbol``."""
        from data.fmp_client import FMPUnavailable

        members = set(batch)
        param = ",".join(batch)
        walk = _Walk()
        last_stamp: Optional[int] = None
        for page in range(max(1, int(max_pages))):
            if deadline_exceeded is not None and deadline_exceeded():
                walk.cut = True
                return walk
            walk.requests += 1
            try:
                raw = self._request(param, from_date, to_date, page, limit)
            except FMPUnavailable as exc:
                logger.info("FMPNewsStore: stock_news(batch of %d) page %d unavailable: %s", len(batch), page, exc)
                walk.cut = True
                return walk
            if not isinstance(raw, list):
                walk.cut = True
                return walk
            walk.pages_ok += 1
            if not raw:
                walk.complete = True
                return walk
            items = self._parse_page(raw)
            # The stream's order is a property of every row it sent, kept or not.
            stamps = [a["published"] for a in items]
            if not _page_is_newest_first(stamps) or (
                last_stamp is not None and stamps and stamps[0] > last_stamp
            ):
                walk.ordered = False
            if stamps:
                last_stamp = stamps[-1]
            foreign = [a["symbol"] for a in items if a["symbol"] not in members]
            if foreign:
                # A row for a symbol nobody asked for (or none) means the stream
                # is not the one requested: claim nothing from this walk.
                walk.foreign = True
                walk.foreign_symbol = foreign[0]
                walk.cut = True
                return walk
            kept = [a for a in items if a["published"] <= now_ts + _FUTURE_SKEW_SECONDS]
            walk.articles.extend(kept)
            if walk.ordered:
                inside: Dict[str, List[str]] = {}
                for a in kept:
                    if a["published"] <= cursor:
                        inside.setdefault(a["symbol"], []).append(a["ident"])
                if any(self._known_covered(conn, sym, idents) for sym, idents in inside.items()):
                    walk.complete = True
                    return walk
            if len(raw) < limit:
                walk.complete = True
                return walk
        walk.capped = True
        return walk

    @staticmethod
    def _dedupe(articles: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        # Within the call (a page repeated by FMP) before writing.
        uniq: Dict[str, Dict[str, Any]] = {}
        for a in articles:
            uniq.setdefault(a["ident"], a)
        return list(uniq.values())

    def _store_many_best_effort(
        self,
        items: Sequence[Tuple[str, Sequence[Dict[str, Any]], Optional[_Coverage], Optional[int]]],
        now_ts: int,
    ) -> bool:
        for attempt in range(2):
            try:
                self._write_many(items, now_ts)
                return True
            except sqlite3.OperationalError as exc:
                if attempt == 0 and "locked" in str(exc).lower():
                    time.sleep(0.05)
                    continue
                logger.warning("FMPNewsStore: batch write of %d symbols failed: %s", len(items), exc)
                return False
            except sqlite3.Error as exc:
                logger.warning("FMPNewsStore: batch write of %d symbols failed: %s", len(items), exc)
                return False
        return False  # pragma: no cover

    def _store_best_effort(
        self,
        symbol: str,
        articles: Sequence[Dict[str, Any]],
        coverage: Optional[_Coverage],
        prune_before: Optional[int],
        now_ts: int,
    ) -> bool:
        # Dedupe within the call (a page repeated by FMP) before writing.
        uniq: Dict[str, Dict[str, Any]] = {}
        for a in articles:
            uniq.setdefault(a["ident"], a)
        for attempt in range(2):
            try:
                self._write(symbol, list(uniq.values()), coverage, prune_before, now_ts)
                return True
            except sqlite3.OperationalError as exc:
                if attempt == 0 and "locked" in str(exc).lower():
                    time.sleep(0.05)
                    continue
                logger.warning("FMPNewsStore: write for %s failed: %s", symbol, exc)
                return False
            except sqlite3.Error as exc:
                logger.warning("FMPNewsStore: write for %s failed: %s", symbol, exc)
                return False
        return False  # pragma: no cover


def _serve_cap() -> int:
    """At most what one full fetch can return (``FMP_NEWS_PAGE_LIMIT x
    FMP_NEWS_MAX_PAGES``), so a consumer never gets more than a full fetch
    would have handed it."""
    from settings import settings

    page_limit = max(1, int(getattr(settings, "FMP_NEWS_PAGE_LIMIT", 100) or 100))
    max_pages = max(1, int(getattr(settings, "FMP_NEWS_MAX_PAGES", 10) or 10))
    return page_limit * max_pages


def _merge(stored: List[Dict[str, Any]], extra: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """``stored`` plus ``extra`` articles it lacks (by identity), newest first."""
    seen = {article_ident(a.get("url"), a.get("headline"), a.get("datetime")) for a in stored}
    out = list(stored)
    for a in extra:
        ident = article_ident(a.get("url"), a.get("headline"), a.get("datetime"))
        if ident not in seen:
            seen.add(ident)
            out.append(a)
    out.sort(key=lambda a: (-int(a["datetime"]), article_ident(a.get("url"), a.get("headline"), a.get("datetime"))))
    return out


def _public(title: Any, published: Any, url: Any, site: Any) -> Dict[str, Any]:
    return {
        "headline": str(title),
        "datetime": int(published),
        "url": url,
        "source": site or "fmp",
        "_provider": "fmp",
    }


def get_news_store() -> FMPNewsStore:
    """A store on the current default path (resolved per call, so a test's
    override or a changed ``LOCAL_DATA_ROOT`` is always honoured)."""
    return FMPNewsStore()
