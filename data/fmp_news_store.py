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
stored. Then, under a per-symbol lock:

1. **Recent** -- coverage reaches the window and ended less than
   :data:`RECENT_FETCH_SECONDS` ago (the other consumer fetched it this
   cycle): no request at all.
2. **Newest gap** -- coverage reaches the window: one small page
   (``FMP_NEWS_INCREMENTAL_PAGE_LIMIT``, default 20) with ``from`` = the UTC
   date of ``covered_to - 1 day``. Paging stops at the first page that is short,
   or that is newest-first and holds an article already stored *inside* the
   covered interval (everything older is covered). A walk that pages through
   ``FMP_NEWS_MAX_PAGES`` without reaching the covered interval falls through to
   a full walk.
3. **Full walk** -- no coverage, coverage that does not reach the window, or
   the symbol's safety re-walk is due (``NEWS_HEADLINE_FULL_REFRESH_SECONDS``,
   jittered per symbol to 0.5-1.0x, default weekly, to pick up articles FMP
   indexes late or edits): ``FMP_NEWS_PAGE_LIMIT`` pages from the window start
   until a short page. Coverage is recorded only for a walk that completed (a
   short or empty page), or, for a walk that hit ``FMP_NEWS_MAX_PAGES``, for the
   part it did walk (``[oldest article reached, now]``, flagged ``capped``; the
   newest-gap step then keeps that bounded window current instead of re-walking
   it every cycle). A walk cut by an FMP error or the caller's deadline records
   nothing new.

Articles older than the retention window (the larger of the request's window
and ``NEWS_LOOKBACK_DAYS``, plus a day) are pruned locally; the store never
re-downloads them.

Honesty (CONSTRAINT #4 / #6)
----------------------------
* A failed fetch with nothing stored is *unavailable* (``available=False``,
  ``reached=None``), never "no news".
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
across another symbol's request. SQLite runs in WAL mode with a busy timeout;
every operation opens its own short-lived connection.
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

#: Coverage ending this far after ``now`` is corrupt (clock skew) and ignored.
_FUTURE_SKEW_SECONDS = 300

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


@dataclass
class NewsWindow:
    """What :meth:`FMPNewsStore.ensure_fresh` served for one symbol.

    ``articles``: newest first, each ``{"headline", "datetime" (epoch s, UTC),
    "url", "source", "_provider": "fmp"}``, published in ``[window_start, now]``.
    ``available``: False when the store holds no coverage for the symbol and this
    call's fetch did not complete -- "unavailable", not "no news".
    ``reached``: the oldest instant ``c`` such that ``[c, now]`` is complete
    (stored coverage that is current, else the part a newest-first walk reached
    this call), or ``None`` when nothing is.
    """

    symbol: str
    articles: List[Dict[str, Any]] = field(default_factory=list)
    available: bool = False
    reached: Optional[datetime] = None
    covered_from: Optional[datetime] = None
    covered_to: Optional[datetime] = None
    capped: bool = False
    mode: str = "none"  # recent | incremental | full_walk | failed
    complete: bool = False  # this call left current coverage of the window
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
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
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
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def read_window(self, symbol: str, since: datetime, until: datetime) -> List[Dict[str, Any]]:
        """Stored articles for ``symbol`` published in ``[since, until]``,
        newest first (see :class:`NewsWindow` for the dict shape). ``[]`` on a
        read failure (logged)."""
        sym = str(symbol).strip().upper()
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT title, published_at_utc, url, site FROM news_articles "
                    "WHERE symbol = ? AND published_at_utc >= ? AND published_at_utc <= ? "
                    "ORDER BY published_at_utc DESC, ident ASC",
                    (sym, int(since.timestamp()), int(until.timestamp())),
                ).fetchall()
        except sqlite3.Error as exc:
            logger.warning("FMPNewsStore.read_window(%s) failed: %s", sym, exc)
            return []
        return [_public(title, ts, url, site) for title, ts, url, site in rows]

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
        also ends the walk at a newest-first page holding an article already
        stored with a publish time at or before ``covered_to``."""
        from data.fmp_client import FMPUnavailable

        walk = _Walk()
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
            if stop_on_covered is not None:
                conn, covered_to = stop_on_covered
                inside = [a["ident"] for a in items if a["published"] <= covered_to]
                stamps = [a["published"] for a in items]
                if (
                    inside
                    and _page_is_newest_first(stamps)
                    and self._known_covered(conn, symbol, inside)
                ):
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
    ) -> NewsWindow:
        """Bring ``symbol``'s stored news up to ``now`` (fetching only what can
        have changed, see the module docstring) and return the stored articles
        published in ``[window_start, now]``. Never raises.

        The caller gates on ``FMP_NEWS_ENABLED`` + ``FMP_API_KEY``.
        ``deadline_exceeded`` is called once before each page request."""
        sym = str(symbol).strip().upper()
        now = now if now is not None else datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        if window_start.tzinfo is None:
            window_start = window_start.replace(tzinfo=timezone.utc)
        try:
            with _symbol_lock(sym):
                return self._ensure_fresh_locked(sym, window_start, now, deadline_exceeded)
        except Exception as exc:  # CONSTRAINT #6
            logger.warning("FMPNewsStore.ensure_fresh(%s) failed: %s", sym, exc)
            return NewsWindow(symbol=sym, mode="failed")

    def _ensure_fresh_locked(
        self,
        sym: str,
        window_start: datetime,
        now: datetime,
        deadline_exceeded: Optional[Callable[[], bool]],
    ) -> NewsWindow:
        from settings import settings

        now_ts = int(now.timestamp())
        news_days = int(getattr(settings, "NEWS_LOOKBACK_DAYS", 0) or 0)
        retention_start = window_start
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
        retention_ts = int(retention_start.timestamp())
        to_date = now.astimezone(timezone.utc).date().isoformat()
        page_limit = max(1, int(getattr(settings, "FMP_NEWS_PAGE_LIMIT", 100) or 100))
        inc_limit = max(1, int(getattr(settings, "FMP_NEWS_INCREMENTAL_PAGE_LIMIT", 20) or 20))
        max_pages = max(1, int(getattr(settings, "FMP_NEWS_MAX_PAGES", 10) or 10))
        try:
            rewalk = float(getattr(settings, "NEWS_HEADLINE_FULL_REFRESH_SECONDS", 0.0))
        except (TypeError, ValueError):
            rewalk = 0.0
        if not (rewalk == rewalk) or rewalk in (float("inf"), float("-inf")):
            rewalk = 0.0

        db_ok = True
        cov: Optional[_Coverage] = None
        try:
            with self._connect() as conn:
                cov = self._read_coverage(conn, sym)
        except sqlite3.Error as exc:
            logger.warning("FMPNewsStore: coverage read for %s failed: %s", sym, exc)
            db_ok = False
        if cov is not None and not (
            cov.covered_from <= cov.covered_to <= now_ts + _FUTURE_SKEW_SECONDS
        ):
            cov = None  # corrupt or from a skewed clock: walk again

        full_walk_due = rewalk <= 0.0
        if cov is not None and not full_walk_due:
            last = cov.last_full_walk
            full_walk_due = (
                last is None
                or last > now_ts + _FUTURE_SKEW_SECONDS
                or now_ts - last >= full_walk_interval_seconds(sym, rewalk)
            )
        reaches = cov is not None and (cov.covered_from <= retention_ts or cov.capped)
        usable = cov is not None and reaches and cov.covered_to >= retention_ts and not full_walk_due

        window = NewsWindow(symbol=sym)
        walk: Optional[_Walk] = None
        new_cov: Optional[_Coverage] = None

        if usable and now_ts - cov.covered_to < RECENT_FETCH_SECONDS:  # type: ignore[union-attr]
            window.mode = "recent"
        elif usable and db_ok:
            window.mode = "incremental"
            from_date = (_to_dt(cov.covered_to) - timedelta(days=1)).date().isoformat()  # type: ignore[union-attr,operator]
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
            from_date = retention_start.astimezone(timezone.utc).date().isoformat()
            walk = self._walk(
                sym, from_date=from_date, to_date=to_date, limit=page_limit,
                max_pages=max_pages, deadline_exceeded=deadline_exceeded,
            )
            window.requests += walk.requests
            if walk.complete:
                new_cov = _Coverage(retention_ts, now_ts, now_ts, False)
            elif walk.capped:
                stamps = [a["published"] for a in walk.articles]
                if stamps:
                    oldest = max(min(stamps), retention_ts)
                    new_cov = _Coverage(min(oldest, now_ts), now_ts, now_ts, True)

        if walk is not None and db_ok:
            prune_before = int((retention_start - PRUNE_MARGIN).timestamp())
            if new_cov is not None and new_cov.covered_from < prune_before:
                new_cov.covered_from = prune_before  # nothing older is kept
            if not self._store_best_effort(sym, walk.articles, new_cov, prune_before, now_ts):
                db_ok = False
                new_cov = None  # not recorded: claim nothing beyond this walk
        final_cov = new_cov if new_cov is not None else cov

        # ---- serve ---------------------------------------------------------
        if db_ok:
            articles = self.read_window(sym, window_start, now)
        else:
            articles = []
        if not db_ok and walk is not None:
            # The store is unusable: serve this call's own (real) walk.
            lo, hi = int(window_start.timestamp()), now_ts
            seen = set()
            rows = []
            for a in sorted(walk.articles, key=lambda r: (-r["published"], r["ident"])):
                if lo <= a["published"] <= hi and a["ident"] not in seen:
                    seen.add(a["ident"])
                    rows.append(_public(a["title"], a["published"], a["url"], a["site"]))
            articles = rows
        window.articles = articles

        current = final_cov is not None and (
            window.mode == "recent" or new_cov is not None
        )
        if current:
            window.complete = True
            window.covered_from = _to_dt(final_cov.covered_from)  # type: ignore[union-attr]
            window.covered_to = _to_dt(final_cov.covered_to)  # type: ignore[union-attr]
            window.capped = bool(final_cov.capped)  # type: ignore[union-attr]
            window.reached = window.covered_from
        elif walk is not None and walk.complete and window.mode == "full_walk":
            # A complete walk the store could not record still covered it.
            window.reached = retention_start
        elif walk is not None and walk.pages_ok > 0:
            # Cut part-way: a newest-first stream is complete from the oldest
            # article it reached up to now (nothing is recorded in the store).
            stamps = [a["published"] for a in walk.articles]
            window.reached = _to_dt(max(min(stamps), int(window_start.timestamp()))) if stamps else None
        # Available: the store has coverage for the symbol (current or not) or
        # this call fetched something real. Otherwise: unavailable, not "no news".
        window.available = bool(
            final_cov is not None
            or (walk is not None and (walk.complete or walk.capped or walk.articles))
        )
        if not window.available:
            window.mode = "failed" if walk is not None else window.mode
        return window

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
