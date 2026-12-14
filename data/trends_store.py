from __future__ import annotations

import logging
import uuid
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import Column, Date, DateTime, Float, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import declarative_base, sessionmaker

from db_config import create_db_engine, resolve_database_url, session_scope

logger = logging.getLogger(__name__)

Base = declarative_base()


class RawTrendsDownload(Base):
    __tablename__ = "raw_trends_downloads"
    __table_args__ = (
        UniqueConstraint("query_term", "window_id", "date", name="uq_raw_trends_downloads_term_window_date"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    query_term = Column(String(255), nullable=False, index=True)
    window_id = Column(String(255), nullable=False, index=True)
    date = Column(Date, nullable=False, index=True)
    value = Column(Float, nullable=False)
    downloaded_at = Column(DateTime, nullable=False)


class StitchedGoogleTrends(Base):
    __tablename__ = "stitched_google_trends"

    query_term = Column(String(255), primary_key=True)
    date = Column(Date, primary_key=True)
    value = Column(Float, nullable=False)
    stitched_at = Column(DateTime, nullable=False)


#: ``TrendsDownloadBatch.status`` values. ``complete`` means every planned
#: window came back. ``partial`` means some did (the daemon does not stitch
#: these). ``failed`` means none did.
BATCH_COMPLETE = "complete"
BATCH_PARTIAL = "partial"
BATCH_FAILED = "failed"

#: Batch kinds. A ``full`` batch downloads the whole year as overlapping
#: windows and is stitched from scratch. An ``incremental`` batch downloads
#: only the newest window and splices it onto the stored series
#: (``GoogleTrendsStitcher.splice_newest_window``).
#:
#: The kind is carried by the ``batch_id`` itself: an incremental batch's id
#: starts with ``INCREMENTAL_BATCH_PREFIX`` (``new_batch_id``); every other id,
#: including every row written before incremental refresh existed, is full.
#: A column would need a migration, and the read-only stores (the Search
#: Attention API, the pipeline's ASVI step) cannot run one, so a viewer
#: started before the daemon migrated would fail every batch query.
BATCH_KIND_FULL = "full"
BATCH_KIND_INCREMENTAL = "incremental"
INCREMENTAL_BATCH_PREFIX = "inc-"


def new_batch_id(kind: str = BATCH_KIND_FULL) -> str:
    """A fresh ``batch_id`` that encodes ``kind`` (see ``INCREMENTAL_BATCH_PREFIX``)."""
    token = uuid.uuid4().hex
    return INCREMENTAL_BATCH_PREFIX + token if kind == BATCH_KIND_INCREMENTAL else token


def batch_kind(batch_id: Optional[str]) -> str:
    """The kind a ``batch_id`` encodes: incremental or full."""
    if batch_id and batch_id.startswith(INCREMENTAL_BATCH_PREFIX):
        return BATCH_KIND_INCREMENTAL
    return BATCH_KIND_FULL

#: The text a batch ``reason`` carries when Google's rate limit cut the
#: download short: ``"rate-limit cooldown"`` for a failed batch, and
#: ``"...; rate-limit cooldown opened"`` for a partial one. The daemon writes
#: these strings, and ``last_attempts`` reads them back to tell a term that
#: was merely in line when Google said "slow down" from one Google has no
#: data for.
RATE_LIMIT_REASON = "rate-limit cooldown"


def is_rate_limited_reason(reason: Optional[str]) -> bool:
    """True when a batch ``reason`` says Google's rate limit stopped it."""
    return bool(reason) and RATE_LIMIT_REASON in reason


class TrendsDownloadBatch(Base):
    """One download pass for one query term: the set of overlapping windows
    the daemon fetched together.

    Before this table existed every window got a random ``uuid4`` id and
    nothing linked the windows of one download, so a term's raw rows piled up
    across every refresh (96 windows for AAL in the live DB) with no way to
    tell which six belonged together. Raw rows now carry
    ``window_id = f"{batch_id}/{window_start}/{window_end}"``, so a batch's
    windows are found by id prefix and ``raw_trends_downloads`` needs no new
    column (``create_all`` adds this table; no migration).
    """

    __tablename__ = "trends_download_batches"

    batch_id = Column(String(64), primary_key=True)
    query_term = Column(String(255), nullable=False, index=True)
    started_at = Column(DateTime, nullable=False, index=True)
    finished_at = Column(DateTime, nullable=True)
    windows_expected = Column(Integer, nullable=False)
    windows_fetched = Column(Integer, nullable=False)
    status = Column(String(16), nullable=False)
    reason = Column(Text, nullable=True)


def batch_window_id(batch_id: str, window_start: date, window_end: date) -> str:
    """The deterministic ``raw_trends_downloads.window_id`` of one window in a batch."""
    return f"{batch_id}/{window_start.isoformat()}/{window_end.isoformat()}"


class TrendsStore:
    def __init__(self, db_url: Optional[str] = None, *, readonly: bool = False) -> None:
        db_url = db_url or resolve_database_url()
        self._readonly = readonly
        if readonly:
            from db_config import create_readonly_db_engine
            self.engine = create_readonly_db_engine(db_url)
        else:
            self.engine = create_db_engine(db_url)
            Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def insert_raw_window(self, query_term: str, window_id: str, data: list[dict], downloaded_at: datetime) -> None:
        """Upsert one raw-download window's rows, keyed on
        ``(query_term, window_id, date)`` (see ``RawTrendsDownload``'s
        ``UniqueConstraint``). A re-download of an already-stored window
        (e.g. a daemon cycle re-fetching an overlapping window) updates the
        existing row's value/downloaded_at in place instead of appending a
        duplicate -- mirrors ``save_stitched_series``'s query-then-update-or-
        insert idiom below for consistency within this module.
        """
        if self._readonly:
            raise RuntimeError("TrendsStore is read-only")
        with session_scope(self.Session) as session:
            for item in data:
                existing = session.query(RawTrendsDownload).filter_by(
                    query_term=query_term, window_id=window_id, date=item["date"]
                ).first()
                if existing:
                    existing.value = item["value"]
                    existing.downloaded_at = downloaded_at
                else:
                    session.add(RawTrendsDownload(
                        query_term=query_term,
                        window_id=window_id,
                        date=item["date"],
                        value=item["value"],
                        downloaded_at=downloaded_at
                    ))

    def load_raw_windows(self, query_term: str) -> list[RawTrendsDownload]:
        try:
            session = self.Session()
            try:
                rows = session.query(RawTrendsDownload).filter_by(query_term=query_term).order_by(RawTrendsDownload.date.asc()).all()
                session.expunge_all()
                return rows
            finally:
                session.close()
        except Exception as exc:
            logger.warning("TrendsStore.load_raw_windows: %s", exc)
            return []

    def save_stitched_series(
        self,
        query_term: str,
        series: list[dict],
        stitched_at: datetime,
        *,
        replace: bool = False,
    ) -> None:
        """Persist a stitched series for ``query_term``.

        ``replace=True`` deletes the term's existing rows and inserts the new
        series in one transaction. Use it for a fresh stitch: each stitch has
        its own scale, so upserting only the new stitch's dates would leave
        older dates on an older, incompatible scale (the live DB had 36 such
        orphan days for AAL, a level step in the stored series). A reader
        never sees a half-written series: the delete and inserts commit
        together or not at all.

        ``replace=False`` (the default) keeps the original per-date upsert.
        """
        if self._readonly:
            raise RuntimeError("TrendsStore is read-only")
        if replace and not series:
            # Replacing with nothing would wipe the term's stored series.
            # Refuse rather than leave the dashboard with no data at all.
            logger.warning(
                "TrendsStore.save_stitched_series: refusing replace=True with an "
                "empty series for %s; stored series left unchanged", query_term,
            )
            return
        with session_scope(self.Session) as session:
            if replace:
                session.query(StitchedGoogleTrends).filter_by(query_term=query_term).delete(
                    synchronize_session=False
                )
                session.add_all(
                    StitchedGoogleTrends(
                        query_term=query_term,
                        date=item["date"],
                        value=item["value"],
                        stitched_at=stitched_at,
                    )
                    for item in series
                )
                return
            for item in series:
                existing = session.query(StitchedGoogleTrends).filter_by(query_term=query_term, date=item["date"]).first()
                if existing:
                    existing.value = item["value"]
                    existing.stitched_at = stitched_at
                else:
                    session.add(StitchedGoogleTrends(
                        query_term=query_term,
                        date=item["date"],
                        value=item["value"],
                        stitched_at=stitched_at
                    ))

    def get_stitched_series_strict(self, query_term: str) -> list[dict]:
        """A term's stored stitched series, ordered by date, like
        ``get_stitched_series`` but **raising** on a DB error instead of
        returning ``[]``.

        The daemon's incremental splice reads the stored series with this: a
        swallowed error read as "no stored series" and was recorded as an
        incremental splice failure, which says something about the term's data
        that is not true. ``[]`` here means the term really has no rows.
        """
        session = self.Session()
        try:
            rows = (
                session.query(StitchedGoogleTrends)
                .filter_by(query_term=query_term)
                .order_by(StitchedGoogleTrends.date.asc())
                .all()
            )
            return [{"date": r.date, "value": r.value} for r in rows]
        finally:
            session.close()

    def get_stitched_series(self, query_term: str, as_of: Optional[datetime] = None) -> list[dict]:
        try:
            session = self.Session()
            try:
                query = session.query(StitchedGoogleTrends).filter_by(query_term=query_term)
                if as_of:
                    query = query.filter(StitchedGoogleTrends.stitched_at <= as_of)
                rows = query.order_by(StitchedGoogleTrends.date.asc()).all()
                return [{"date": r.date, "value": r.value} for r in rows]
            finally:
                session.close()
        except Exception as exc:
            logger.warning("TrendsStore.get_stitched_series: %s", exc)
            return []

    # ── Download batches ──────────────────────────────────────────────────

    def record_batch(
        self,
        *,
        batch_id: str,
        query_term: str,
        started_at: datetime,
        finished_at: datetime,
        windows_expected: int,
        windows: list[tuple[str, list[dict]]],
        status: str,
        reason: Optional[str] = None,
        stitched_rows: Optional[list[dict]] = None,
        stitched_at: Optional[datetime] = None,
    ) -> None:
        """Write one download batch, its raw windows and (for a complete batch)
        the term's new stitched series in **one** transaction.

        ``windows`` is ``[(window_id, [{"date", "value"}, ...]), ...]`` with
        ids from ``batch_window_id``. The ids are new for every batch, so rows
        are inserted directly rather than upserted one query per row like
        ``insert_raw_window``.

        ``stitched_rows`` (only with ``status == BATCH_COMPLETE``) replaces the
        term's stored stitched series, exactly like
        ``save_stitched_series(..., replace=True)``, stamped ``stitched_at``
        (default ``finished_at``). Writing the batch and the series together
        means a batch is never marked complete without the series it
        produced: the two used to commit separately, so a failed series save
        left a COMPLETE batch over the old series (and the caller then
        recorded a second, FAILED batch for the same download).

        Raises ``ValueError`` before writing anything when ``stitched_rows``
        is given with a non-complete status, or is empty: replacing a series
        with nothing would wipe it (the same rule as ``save_stitched_series``).
        """
        if self._readonly:
            raise RuntimeError("TrendsStore is read-only")
        if stitched_rows is not None:
            if status != BATCH_COMPLETE:
                raise ValueError(
                    f"stitched rows are only stored with a complete batch, not {status!r}"
                )
            if not stitched_rows:
                raise ValueError(
                    f"refusing to replace {query_term}'s stitched series with an empty one"
                )
        with session_scope(self.Session) as session:
            session.add(TrendsDownloadBatch(
                batch_id=batch_id,
                query_term=query_term,
                started_at=started_at,
                finished_at=finished_at,
                windows_expected=windows_expected,
                windows_fetched=len(windows),
                status=status,
                reason=reason,
            ))
            for window_id, rows in windows:
                session.add_all(
                    RawTrendsDownload(
                        query_term=query_term,
                        window_id=window_id,
                        date=row["date"],
                        value=row["value"],
                        downloaded_at=finished_at,
                    )
                    for row in rows
                )
            if stitched_rows is not None:
                stamp = stitched_at or finished_at
                session.query(StitchedGoogleTrends).filter_by(query_term=query_term).delete(
                    synchronize_session=False
                )
                session.add_all(
                    StitchedGoogleTrends(
                        query_term=query_term,
                        date=item["date"],
                        value=item["value"],
                        stitched_at=stamp,
                    )
                    for item in stitched_rows
                )

    def latest_batch(
        self, query_term: str, *, complete_only: bool = True, kind: Optional[str] = None,
    ) -> Optional[dict]:
        """The most recent batch for a term as a dict, or ``None``.

        ``complete_only`` skips partial and failed batches. ``kind`` limits the
        search to one batch kind (see ``batch_kind``). Never raises: a missing
        table or a DB error reads as ``None``.
        """
        try:
            session = self.Session()
            try:
                query = session.query(TrendsDownloadBatch).filter_by(query_term=query_term)
                if complete_only:
                    query = query.filter(TrendsDownloadBatch.status == BATCH_COMPLETE)
                if kind is not None:
                    query = query.filter(_kind_filter(kind))
                row = query.order_by(TrendsDownloadBatch.started_at.desc()).first()
                return _batch_to_dict(row) if row is not None else None
            finally:
                session.close()
        except Exception as exc:
            logger.warning("TrendsStore.latest_batch: %s", exc)
            return None

    def latest_batches(self) -> dict[str, dict[str, Optional[dict]]]:
        """Per term, its latest batch of any status (``"latest"``) and its
        latest complete batch (``"complete"``), each as a ``_batch_to_dict``
        dict or ``None``. Two queries for every term, so a viewer listing
        hundreds of terms does not pay one query per term. ``{}`` on any error.
        """
        try:
            session = self.Session()
            try:
                out: dict[str, dict[str, Optional[dict]]] = {}
                rows = (
                    session.query(TrendsDownloadBatch)
                    .order_by(TrendsDownloadBatch.started_at.desc())
                    .all()
                )
                # Newest first, so the first row seen per term is its latest
                # and the first complete row seen is its latest complete.
                for row in rows:
                    slot = out.setdefault(row.query_term, {"latest": None, "complete": None})
                    if slot["latest"] is None:
                        slot["latest"] = _batch_to_dict(row)
                    if slot["complete"] is None and row.status == BATCH_COMPLETE:
                        slot["complete"] = _batch_to_dict(row)
                return out
            finally:
                session.close()
        except Exception as exc:
            logger.warning("TrendsStore.latest_batches: %s", exc)
            return {}

    def stitched_summary(self) -> dict[str, dict[str, Any]]:
        """Per term with a stored stitched series: ``days`` (row count),
        ``first_date``, ``last_date`` and ``stitched_at`` (newest row's).
        ``{}`` on any error."""
        try:
            session = self.Session()
            try:
                out: dict[str, dict[str, Any]] = {}
                for term, days, first, last, at in (
                    session.query(
                        StitchedGoogleTrends.query_term,
                        func.count(StitchedGoogleTrends.date),
                        func.min(StitchedGoogleTrends.date),
                        func.max(StitchedGoogleTrends.date),
                        func.max(StitchedGoogleTrends.stitched_at),
                    )
                    .group_by(StitchedGoogleTrends.query_term)
                    .all()
                ):
                    out[term] = {
                        "days": int(days),
                        "first_date": first,
                        "last_date": last,
                        "stitched_at": at,
                    }
                return out
            finally:
                session.close()
        except Exception as exc:
            logger.warning("TrendsStore.stitched_summary: %s", exc)
            return {}

    def get_stitched_rows(self, query_term: str) -> list[dict]:
        """A term's stitched rows with their ``stitched_at`` stamp, ordered by
        date ascending (``get_stitched_series`` drops the stamp). ``[]`` on
        any error."""
        try:
            session = self.Session()
            try:
                rows = (
                    session.query(StitchedGoogleTrends)
                    .filter_by(query_term=query_term)
                    .order_by(StitchedGoogleTrends.date.asc())
                    .all()
                )
                return [
                    {"date": r.date, "value": r.value, "stitched_at": r.stitched_at}
                    for r in rows
                ]
            finally:
                session.close()
        except Exception as exc:
            logger.warning("TrendsStore.get_stitched_rows: %s", exc)
            return []

    def get_stitched_rows_bulk(self, terms: Optional[Any] = None) -> dict[str, list[dict]]:
        """Stitched rows (``date``, ``value``, ``stitched_at``) of many terms in
        one session, each term's list ordered by date ascending. ``terms=None``
        reads every term. The ``IN`` list is chunked under SQLite's variable
        limit. ``{}`` on any error (callers treat a missing term as no data)."""
        try:
            wanted = None if terms is None else sorted({str(t) for t in terms})
            if wanted is not None and not wanted:
                return {}
            out: dict[str, list[dict]] = {}
            session = self.Session()
            try:
                chunks = [None] if wanted is None else [
                    wanted[i:i + 500] for i in range(0, len(wanted), 500)
                ]
                for chunk in chunks:
                    query = session.query(StitchedGoogleTrends)
                    if chunk is not None:
                        query = query.filter(StitchedGoogleTrends.query_term.in_(chunk))
                    for r in query.order_by(
                        StitchedGoogleTrends.query_term.asc(), StitchedGoogleTrends.date.asc()
                    ).all():
                        out.setdefault(r.query_term, []).append(
                            {"date": r.date, "value": r.value, "stitched_at": r.stitched_at}
                        )
            finally:
                session.close()
            return out
        except Exception as exc:
            logger.warning("TrendsStore.get_stitched_rows_bulk: %s", exc)
            return {}

    def load_batch_windows(self, batch_id: str) -> list[RawTrendsDownload]:
        """The raw rows of one batch, ordered by window id then date (so each
        window's rows are contiguous and windows come in chronological
        order, because ids embed ISO dates). ``[]`` on any error."""
        try:
            session = self.Session()
            try:
                rows = (
                    session.query(RawTrendsDownload)
                    .filter(*_batch_window_range(batch_id))
                    .order_by(RawTrendsDownload.window_id.asc(), RawTrendsDownload.date.asc())
                    .all()
                )
                session.expunge_all()
                return rows
            finally:
                session.close()
        except Exception as exc:
            logger.warning("TrendsStore.load_batch_windows: %s", exc)
            return []

    def last_attempts(self) -> dict[str, dict[str, Any]]:
        """Per term, the start time of its latest batch of any status
        (``"attempt"``) and of its latest complete batch (``"complete"``),
        plus ``"rate_limited"``: whether that latest attempt was cut short
        by Google's rate limit (see ``RATE_LIMIT_REASON``), and ``"reason"``:
        that latest attempt's ``reason`` text (``None`` for a term with no
        attempt row), which the daemon reads to retry some failures soon.

        The daemon derives its refresh schedule from this, so the schedule
        survives a restart (the old in-memory throttle refetched everything
        on every daemon start). ``{}`` on any error.
        """
        try:
            session = self.Session()
            try:
                out: dict[str, dict[str, Any]] = {}
                latest = (
                    session.query(
                        TrendsDownloadBatch.query_term.label("term"),
                        func.max(TrendsDownloadBatch.started_at).label("ts"),
                    )
                    .group_by(TrendsDownloadBatch.query_term)
                    .subquery()
                )
                for term, ts, reason in (
                    session.query(
                        TrendsDownloadBatch.query_term,
                        TrendsDownloadBatch.started_at,
                        TrendsDownloadBatch.reason,
                    )
                    .join(
                        latest,
                        (TrendsDownloadBatch.query_term == latest.c.term)
                        & (TrendsDownloadBatch.started_at == latest.c.ts),
                    )
                    .all()
                ):
                    # Two batches with the same start time are not written by
                    # the daemon; if one appears, a rate-limited one wins.
                    prev = out.get(term)
                    limited = is_rate_limited_reason(reason) or bool(prev and prev["rate_limited"])
                    if prev is not None and prev["rate_limited"] and not is_rate_limited_reason(reason):
                        reason = prev["reason"]
                    out[term] = {
                        "attempt": ts, "complete": None, "rate_limited": limited, "reason": reason,
                    }
                for term, ts in (
                    session.query(TrendsDownloadBatch.query_term, func.max(TrendsDownloadBatch.started_at))
                    .filter(TrendsDownloadBatch.status == BATCH_COMPLETE)
                    .group_by(TrendsDownloadBatch.query_term)
                    .all()
                ):
                    out.setdefault(
                        term,
                        {"attempt": ts, "complete": None, "rate_limited": False, "reason": None},
                    )["complete"] = ts
                return out
            finally:
                session.close()
        except Exception as exc:
            logger.warning("TrendsStore.last_attempts: %s", exc)
            return {}

    def count_batches_since(self, since: datetime) -> Optional[int]:
        """How many download batches (any status) started at or after ``since``.

        The daemon's rolling-hour spread cap reads it, so the pacing survives a
        restart. ``None`` on any error (the caller fails closed, never ``0``).
        """
        try:
            session = self.Session()
            try:
                return int(
                    session.query(func.count(TrendsDownloadBatch.batch_id))
                    .filter(TrendsDownloadBatch.started_at >= since)
                    .scalar() or 0
                )
            finally:
                session.close()
        except Exception as exc:
            logger.warning("TrendsStore.count_batches_since: %s", exc)
            return None

    def complete_incremental_batches_since(
        self, query_term: str, since: Optional[datetime],
    ) -> list[dict]:
        """A term's complete incremental batches that started after ``since``
        (all of them when ``since`` is None), newest first, as
        ``_batch_to_dict`` dicts. The Search Attention view uses them to show
        how the stored series moved on from its last full download. ``[]`` on
        any error.
        """
        try:
            session = self.Session()
            try:
                query = (
                    session.query(TrendsDownloadBatch)
                    .filter_by(query_term=query_term)
                    .filter(TrendsDownloadBatch.status == BATCH_COMPLETE)
                    .filter(_kind_filter(BATCH_KIND_INCREMENTAL))
                )
                if since is not None:
                    query = query.filter(TrendsDownloadBatch.started_at > since)
                rows = query.order_by(TrendsDownloadBatch.started_at.desc()).all()
                return [_batch_to_dict(r) for r in rows]
            finally:
                session.close()
        except Exception as exc:
            logger.warning("TrendsStore.complete_incremental_batches_since: %s", exc)
            return []

    def last_full_completes(self) -> dict[str, datetime]:
        """Per term, the start time of its newest complete **full** batch.

        The daemon uses it to decide whether a due term can be refreshed
        incrementally or needs a full download (``GOOGLE_TRENDS_FULL_REFRESH_DAYS``).
        A term with no complete full batch is absent. ``{}`` on any error, so
        the daemon falls back to full downloads.
        """
        try:
            session = self.Session()
            try:
                return {
                    term: ts
                    for term, ts in (
                        session.query(
                            TrendsDownloadBatch.query_term,
                            func.max(TrendsDownloadBatch.started_at),
                        )
                        .filter(TrendsDownloadBatch.status == BATCH_COMPLETE)
                        .filter(_kind_filter(BATCH_KIND_FULL))
                        .group_by(TrendsDownloadBatch.query_term)
                        .all()
                    )
                }
            finally:
                session.close()
        except Exception as exc:
            logger.warning("TrendsStore.last_full_completes: %s", exc)
            return {}

    def list_terms_with_batches(self) -> list[str]:
        """Terms with at least one complete batch, sorted. ``[]`` on any error."""
        try:
            session = self.Session()
            try:
                rows = (
                    session.query(TrendsDownloadBatch.query_term)
                    .filter(TrendsDownloadBatch.status == BATCH_COMPLETE)
                    .distinct()
                    .all()
                )
                return sorted(r[0] for r in rows)
            finally:
                session.close()
        except Exception as exc:
            logger.warning("TrendsStore.list_terms_with_batches: %s", exc)
            return []

    def prune_raw_batches(self, query_term: str, keep: int) -> int:
        """Bound a term's raw data to its newest ``keep`` batches of each kind.

        - Complete batches: the newest ``keep`` **full** and the newest
          ``keep`` **incremental** ones are kept, counted separately, and
          every incremental newer than the newest complete full batch is kept
          regardless (the splice history the viewer needs). Counted
          together, two weeks of daily incremental batches would push out the
          term's only full batch, which is what the Search Attention screen
          draws its windows and seams from.
        - Partial/failed batches: the newest ``keep`` are kept, and once a
          complete batch exists, any older than the oldest kept complete one
          are dropped too. This bounds growth for a term that never completes
          (Google has no data for it), which an earlier version missed.
        - Legacy raw rows written before batches existed (``window_id`` a bare
          ``uuid4`` with no ``/``) are deleted only once at least one complete
          batch exists, so a term is never left with no raw data.

        ``keep < 1`` is treated as 1. Returns the number of raw rows deleted.
        """
        if self._readonly:
            raise RuntimeError("TrendsStore is read-only")
        keep = max(1, int(keep))
        with session_scope(self.Session) as session:
            batches = (
                session.query(TrendsDownloadBatch)
                .filter_by(query_term=query_term)
                .order_by(TrendsDownloadBatch.started_at.desc())
                .all()
            )
            complete = [b for b in batches if b.status == BATCH_COMPLETE]
            full = [b for b in complete if _kind_of(b) == BATCH_KIND_FULL]
            incremental = [b for b in complete if _kind_of(b) == BATCH_KIND_INCREMENTAL]
            other = [b for b in batches if b.status != BATCH_COMPLETE]
            # Every incremental newer than the newest complete full batch is
            # the splice history the viewer's recompute cutoff reads; pruning
            # it would move the cutoff later than the first real splice.
            if full:
                newest_full = full[0].started_at
                protected = [b for b in incremental if b.started_at > newest_full]
                prunable_inc = [b for b in incremental if b.started_at <= newest_full]
            else:
                protected, prunable_inc = [], incremental
            kept_inc = protected + prunable_inc[:keep]
            kept_complete = full[:keep] + kept_inc
            doomed = [b.batch_id for b in full[keep:] + prunable_inc[keep:]]
            cutoff = min(b.started_at for b in kept_complete) if kept_complete else None
            for i, b in enumerate(other):
                if i >= keep or (cutoff is not None and b.started_at < cutoff):
                    doomed.append(b.batch_id)

            deleted = 0
            for batch_id in doomed:
                deleted += (
                    session.query(RawTrendsDownload)
                    .filter(RawTrendsDownload.query_term == query_term)
                    .filter(*_batch_window_range(batch_id))
                    .delete(synchronize_session=False)
                )
            if doomed:
                session.query(TrendsDownloadBatch).filter(
                    TrendsDownloadBatch.batch_id.in_(doomed)
                ).delete(synchronize_session=False)
            if complete:
                deleted += (
                    session.query(RawTrendsDownload)
                    .filter(RawTrendsDownload.query_term == query_term)
                    .filter(~RawTrendsDownload.window_id.like("%/%"))
                    .delete(synchronize_session=False)
                )
            return deleted


def _batch_window_range(batch_id: str) -> tuple:
    """Index-friendly filter for the raw rows of one batch (``window_id`` starts
    with ``"<batch_id>/"``). SQLite's ``LIKE`` is case-insensitive by default and
    so cannot use the BINARY ``window_id`` index; a ``>=``/``<`` range can.
    ``'0'`` is the character right after ``'/'``."""
    return (
        RawTrendsDownload.window_id >= f"{batch_id}/",
        RawTrendsDownload.window_id < f"{batch_id}0",
    )


def _kind_of(row: TrendsDownloadBatch) -> str:
    """A batch row's kind, read from its id (see ``batch_kind``)."""
    return batch_kind(row.batch_id)


def _kind_filter(kind: str):
    """SQL filter for one batch kind (see ``INCREMENTAL_BATCH_PREFIX``)."""
    is_incremental = TrendsDownloadBatch.batch_id.like(f"{INCREMENTAL_BATCH_PREFIX}%")
    return is_incremental if kind == BATCH_KIND_INCREMENTAL else ~is_incremental


def _batch_to_dict(row: TrendsDownloadBatch) -> dict[str, Any]:
    return {
        "batch_id": row.batch_id,
        "query_term": row.query_term,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
        "windows_expected": row.windows_expected,
        "windows_fetched": row.windows_fetched,
        "status": row.status,
        "reason": row.reason,
        "kind": _kind_of(row),
    }
