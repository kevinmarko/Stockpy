"""SQLAlchemy-backed durable log of every OrchestratorDaemon run cycle
(``desktop/daemon_runtime.py::RunRecord``).

Why this exists: ``OrchestratorDaemon._run_history`` (see ``daemon_runtime.py``)
is a plain in-memory dict capped at the last ``run_history_size`` (default 10)
runs -- it lives entirely inside the daemon process and is lost on every
restart. The Pipeline Dashboard's run-history table (``webapp/src/screens/
PipelineDashboard.tsx``) surfaced that ring directly via ``GET /status``, so
an operator investigating "what happened overnight" had nothing once the
daemon restarted. This module gives completed runs a second, durable home so
the dashboard can show history that survives a restart -- the in-memory ring
is unchanged and still backs the live "is a run in flight right now" view.

The backend is resolved through ``db_config.py`` (SQLite by default,
Postgres when ``DATABASE_URL`` is set), matching
``transactions_store.py``'s convention exactly (own ``Base``, own table,
``session_scope`` for writes, a ``readonly=True`` database-level engine for
read-only consumers like ``api/control_api.py``).
"""

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import Column, DateTime, Float, String, Text
from sqlalchemy.orm import declarative_base, sessionmaker

from db_config import create_db_engine, resolve_database_url, session_scope

logger = logging.getLogger(__name__)

Base = declarative_base()

#: States a ``pipeline_runs`` row can hold. ``running`` is written when a run
#: is accepted (``OrchestratorDaemon.trigger_run``) and overwritten in place
#: by the final ``succeeded``/``failed`` row. ``interrupted`` is never set by
#: a live run: the next daemon ``start()`` gives it to a ``running`` row its
#: process left behind (killed by a restart before the cycle finished).
RUNNING_STATE = "running"
INTERRUPTED_STATE = "interrupted"
#: ``progress_json`` key a RUNNING row carries: the pid of the daemon process
#: that owns the run (no schema change; ``record_run`` overwrites it with the
#: final progress). Hidden from readers by ``_row_to_dict``.
OWNER_PID_KEY = "_owner_pid"
#: A RUNNING row whose owner pid is alive is left alone (another daemon is
#: still running it) unless it is older than this -- then the pid has almost
#: certainly been reused by an unrelated process (no cycle runs this long).
_LIVE_OWNER_MAX_AGE = timedelta(hours=12)


def _pid_alive(pid: Any) -> bool:
    """True if ``pid`` names a live process (``os.kill(pid, 0)``). Never raises."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by another user
    except OSError:
        return False
    return True


INTERRUPTED_ERROR = (
    "interrupted: no final outcome was recorded for this run -- the daemon "
    "stopped (restart/kill) before it finished, or its final history write failed."
)


class PipelineRun(Base):
    __tablename__ = "pipeline_runs"

    run_id = Column(String(64), primary_key=True)
    state = Column(String(20), nullable=False)
    mode = Column(String(20), nullable=False, default="full")
    reason = Column(String(20), nullable=False)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    duration_seconds = Column(Float, nullable=True)
    error = Column(Text, nullable=True)
    # JSON-serialized reporting/progress.py snapshot (see RunRecord.progress's
    # own docstring) -- TEXT, not a JSON column type, so this works identically
    # on SQLite and Postgres without a dialect-specific column type.
    progress_json = Column(Text, nullable=True)


class RunHistoryStore:
    """Durable CRUD-lite wrapper around the ``pipeline_runs`` table.

    ``readonly=True`` builds a DATABASE-LEVEL read-only engine (see
    ``db_config.create_readonly_db_engine``) and skips
    ``Base.metadata.create_all`` -- a readonly instance assumes the table
    already exists (true once any write-mode store -- the daemon -- has run).
    """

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

    def record_run(self, record: Any) -> None:
        """Upsert a ``desktop.daemon_runtime.RunRecord`` into durable storage.

        Write methods intentionally still raise (mirrors
        ``TransactionsStore`` -- CONSTRAINT #4, never silently no-op a
        write). The caller (``OrchestratorDaemon._run_one_cycle``) wraps this
        in a best-effort try/except so a DB hiccup can never crash the
        daemon or lose the run's already-decided SUCCEEDED/FAILED state --
        only the durable history table lags, matching the progress-snapshot
        precedent in that same method.
        """
        if self._readonly:
            raise RuntimeError("RunHistoryStore is read-only; cannot record a run.")

        state = record.state
        state_value = state.value if hasattr(state, "value") else str(state)
        started_at = record.started_at.replace(tzinfo=None) if record.started_at else None
        finished_at = record.finished_at.replace(tzinfo=None) if record.finished_at else None

        with session_scope(self.Session) as session:
            row = session.get(PipelineRun, record.run_id)
            if row is None:
                row = PipelineRun(run_id=record.run_id)
                session.add(row)
            row.state = state_value
            row.mode = getattr(record, "mode", "full") or "full"
            row.reason = record.reason
            row.started_at = started_at
            row.finished_at = finished_at
            row.duration_seconds = record.duration_seconds
            row.error = record.error
            row.progress_json = (
                json.dumps(record.progress) if record.progress is not None else None
            )

    def record_started(self, record: Any) -> bool:
        """Insert a RUNNING row for a just-accepted run, never overwriting an
        existing row (so a placeholder can never clobber the final
        ``record_run`` upsert). Returns True if a row was inserted. Raises on
        a readonly store or a DB failure (CONSTRAINT #4); the caller treats
        it as best-effort."""
        if self._readonly:
            raise RuntimeError("RunHistoryStore is read-only; cannot record a run.")
        started_at = record.started_at.replace(tzinfo=None) if record.started_at else None
        with session_scope(self.Session) as session:
            if session.get(PipelineRun, record.run_id) is not None:
                return False
            session.add(PipelineRun(
                run_id=record.run_id,
                state=RUNNING_STATE,
                mode=getattr(record, "mode", "full") or "full",
                reason=record.reason,
                started_at=started_at,
                finished_at=None,
                duration_seconds=None,
                error=None,
                progress_json=json.dumps({OWNER_PID_KEY: os.getpid()}),
            ))
        return True

    def mark_interrupted(
        self, exclude_run_ids: Iterable[str] = (), *, started_before: Optional[Any] = None
    ) -> int:
        """Turn every ``running`` row not in ``exclude_run_ids`` into
        ``interrupted`` (``finished_at``/``duration_seconds`` stay NULL: the
        real end time is unknown, never guessed -- CONSTRAINT #4). Called by
        a starting daemon, which excludes the runs it already owns and (via
        ``started_before``, an aware or naive-UTC datetime) any row started
        at/after its own start. Returns
        the number of rows changed. Raises on a readonly store or DB failure;
        the caller treats it as best-effort."""
        if self._readonly:
            raise RuntimeError("RunHistoryStore is read-only; cannot mark runs.")
        excluded = {str(r) for r in exclude_run_ids}
        cutoff = started_before
        if cutoff is not None and cutoff.tzinfo is not None:
            # Rows store naive UTC (record_run/record_started strip tzinfo).
            cutoff = cutoff.astimezone(timezone.utc).replace(tzinfo=None)
        changed = 0
        with session_scope(self.Session) as session:
            query = session.query(PipelineRun).filter(PipelineRun.state == RUNNING_STATE)
            if cutoff is not None:
                query = query.filter(PipelineRun.started_at < cutoff)
            rows = query.all()
            now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
            for row in rows:
                if row.run_id in excluded:
                    continue
                owner = _owner_pid(row.progress_json)
                if (
                    owner is not None
                    and owner != os.getpid()
                    and _pid_alive(owner)
                    and (row.started_at is None or now_naive - row.started_at < _LIVE_OWNER_MAX_AGE)
                ):
                    # Another live daemon process (a duplicate-daemon
                    # incident) still owns this run: not interrupted.
                    continue
                row.state = INTERRUPTED_STATE
                row.error = INTERRUPTED_ERROR
                changed += 1
        return changed

    def get_recent(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Most-recent-first list of JSON-safe run dicts (same shape as
        ``api/control_api.py::_serialize_run``'s output), read straight from
        durable storage.

        Degrades to ``[]`` -- never a raised exception -- on any read
        failure (dead-letter resilient, CONSTRAINT #6), matching
        ``TransactionsStore``'s read-degrade contract.
        """
        try:
            session = self.Session()
            try:
                rows = (
                    session.query(PipelineRun)
                    .order_by(PipelineRun.started_at.desc())
                    .limit(limit)
                    .all()
                )
                return [_row_to_dict(r) for r in rows]
            finally:
                session.close()
        except Exception as exc:  # noqa: BLE001 - dead-letter: DB errors degrade to []
            logger.warning("RunHistoryStore.get_recent: %s", exc)
            return []


def _owner_pid(progress_json: Optional[str]) -> Optional[int]:
    try:
        payload = json.loads(progress_json) if progress_json else None
        if isinstance(payload, dict) and payload.get(OWNER_PID_KEY) is not None:
            return int(payload[OWNER_PID_KEY])
    except (TypeError, ValueError):
        pass
    return None


def _public_progress(progress_json: Optional[str]) -> Optional[Dict[str, Any]]:
    """The row's progress for readers, without the internal owner-pid key
    (a RUNNING row's progress is then None, never a fake progress shape)."""
    if not progress_json:
        return None
    try:
        payload = json.loads(progress_json)
    except (TypeError, ValueError):
        return None
    if isinstance(payload, dict):
        payload = {k: v for k, v in payload.items() if k != OWNER_PID_KEY}
        return payload or None
    return payload


def _utc_iso(value: Optional[datetime]) -> Optional[str]:
    """ISO text with the UTC offset. Rows store naive UTC; sent without an
    offset, the browser reads the time as local (hours off outside UTC)."""
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def _row_to_dict(row: PipelineRun) -> Dict[str, Any]:
    return {
        "run_id": row.run_id,
        "state": row.state,
        "mode": row.mode,
        "started_at": _utc_iso(row.started_at),
        "finished_at": _utc_iso(row.finished_at),
        "duration_seconds": row.duration_seconds,
        "error": row.error,
        "reason": row.reason,
        "progress": _public_progress(row.progress_json),
    }
