"""Shadow ledger of the pre-registered rule studies (``execution/rule_studies.py``).

Table ``rule_shadow_legs``: one row per (study, arm, symbol, entry). A leg is
virtual: no order, no capital, nothing on the paper account.
``execution/rule_shadow.py`` opens them: for an exit study, one leg per arm
when main_pipeline opens a paper position, anchored on main_pipeline's own
entry price and entry ATR (``source_entry_ts`` = its entry time); for an
entry study, one leg per arm whose entry rules take a BUY candidate, at the
recorded decision price (``source_entry_ts`` = the cycle's decision time),
with a ``weight``. Every leg closes on the cycle's dashboard row (signal
exit, then the arm's ATR stop). ``scripts/rule_study_report.py`` reads it.

* Unique on ``(study_id, arm, symbol, source_entry_ts)``: opening a leg is
  insert-or-ignore, so re-running a cycle never duplicates a leg.
* ``status``: ``open`` | ``closed`` | ``row_lost`` (no dashboard row for
  ``rows_missing_sessions`` consecutive ET sessions; excluded from pairs).
  A closed or lost leg is never re-closed (every transition is guarded by
  ``status = 'open'`` in the UPDATE).
* Timestamps are UTC. They are stored naive (SQLite has no time zone) and
  read back as UTC-aware pandas timestamps.
* Floats are stored only when finite; a missing value is NULL, never 0.0
  (CONSTRAINT #4). ``entry_atr`` NULL means the leg is stop-ineligible.
* ``weight`` (nullable): an entry-study leg's sizing weight (fraction of
  equity, ``execution/entry_rule_arms.py``); exit-study legs leave it NULL.
  It was added after the table first shipped, so write-mode use adds it to an
  existing table with an idempotent ``ALTER TABLE ADD COLUMN``, and reads
  select only the columns the table has (a missing one reads as None).
* Resolved through ``db_config.py``. Read methods degrade to an empty frame
  on a DB error unless ``strict=True`` (CONSTRAINT #6); write methods raise
  so the caller decides (the runner wraps them).

Table ``rule_study_runs``: one row per (study, ET session, cycle) in which an
entry study's entry phase actually evaluated the cycle's candidates (unpaused,
regular hours, persist allowed, no error), ``status`` ``"ok"``. It tells the
report which sessions the study observed, so a session with no arm entry is a
measured zero, not missing data. Unique on ``(study_id, session_date,
cycle_id)``, insert-or-ignore (:meth:`RuleShadowStore.record_study_run`);
read with :meth:`RuleShadowStore.observed_sessions`. Created by the same
idempotent ``create_all`` as the legs table.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set

import pandas as pd
from sqlalchemy import (Column, DateTime, Float, Integer, String, UniqueConstraint, and_, case, func, inspect, or_,
                        text, update)
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import declarative_base, sessionmaker

from db_config import create_db_engine, resolve_database_url, session_scope

logger = logging.getLogger(__name__)

Base = declarative_base()

TABLE_NAME = "rule_shadow_legs"
RUNS_TABLE_NAME = "rule_study_runs"
RUN_STATUS_OK = "ok"
#: Prefix of a run whose cycle state could not be measured (the kill switch
#: state unknown, today's entry count unavailable): the session is NOT
#: observed (``observed_sessions`` counts ``"ok"`` only).
RUN_STATUS_UNMEASURED_PREFIX = "unmeasured:"
_RUN_STATUS_LEN = 64

STATUS_OPEN = "open"
STATUS_CLOSED = "closed"
STATUS_ROW_LOST = "row_lost"
#: The shadow runner's close_reason for an ATR-stop exit
#: (execution.rule_shadow.STOP_ATR_CLOSE_REASON; pinned by a test).
STOP_ATR_CLOSE_REASON = "stop_atr"

#: Consecutive ET sessions without a dashboard row before a leg is row_lost.
ROW_LOST_AFTER_SESSIONS = 3

FRAME_COLUMNS = [
    "id", "study_id", "arm", "symbol", "source_entry_ts", "source_entry_price", "qty",
    "market_cap", "atr_multiple", "entry_atr", "atr_source", "opened_at", "opened_cycle_id",
    "status", "exit_ts", "exit_price", "close_reason", "exit_cycle_id", "gross_ret", "net_ret",
    "holding_days", "last_price", "last_seen_at", "rows_missing_sessions",
    "last_missing_session", "lost_at", "weight",
    "guard_blocked_cycles", "guard_min_price_ratio", "guard_first_blocked_at",
]
#: Nullable columns added after the table first shipped, with their SQL type;
#: migrated on write (``_migrate_added_columns``).
_ADDED_COLUMNS: Dict[str, str] = {
    "weight": "REAL",
    # Backlog F3 / execution sweep P7: cycles in which the ATR stop's bad-price
    # guard (paper_entry_rules.STOP_MIN_PRICE_RATIO) blocked a stop that would
    # otherwise have fired, the lowest price/entry ratio seen while blocked,
    # and when it first happened. The leg stays open (as the live rule holds
    # the position); this is a disclosure the read counts, never an exit.
    "guard_blocked_cycles": "INTEGER",
    "guard_min_price_ratio": "REAL",
    "guard_first_blocked_at": "TIMESTAMP",
}
#: Kept for callers/tests that name the REAL-typed subset.
_ADDED_REAL_COLUMNS = tuple(c for c, t in _ADDED_COLUMNS.items() if t == "REAL")
_TS_COLUMNS = ("source_entry_ts", "opened_at", "exit_ts", "last_seen_at", "lost_at", "guard_first_blocked_at")
#: Unique keys (the tables' UniqueConstraints) used by insert-or-ignore.
_LEG_KEY = ("study_id", "arm", "symbol", "source_entry_ts")
_RUN_KEY = ("study_id", "session_date", "cycle_id")


class RuleShadowLeg(Base):
    __tablename__ = TABLE_NAME
    __table_args__ = (
        UniqueConstraint("study_id", "arm", "symbol", "source_entry_ts", name="uq_rule_shadow_leg"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    study_id = Column(String(64), nullable=False, index=True)
    arm = Column(String(8), nullable=False)
    symbol = Column(String(32), nullable=False, index=True)
    source_entry_ts = Column(DateTime, nullable=False)  # naive UTC: main_pipeline entry_ts
    source_entry_price = Column(Float, nullable=False)  # main_pipeline avg_entry_price (anchor)
    qty = Column(Float, nullable=True)  # main_pipeline qty, for the per-share cost terms
    market_cap = Column(Float, nullable=True)  # row Market Cap at open (cost tier); NULL = unknown
    atr_multiple = Column(Float, nullable=False)
    entry_atr = Column(Float, nullable=True)  # NULL -> stop-ineligible (signal exits only)
    atr_source = Column(String(32), nullable=True)
    opened_at = Column(DateTime, nullable=False)
    opened_cycle_id = Column(String(64), nullable=True)
    status = Column(String(16), nullable=False, default=STATUS_OPEN, index=True)
    exit_ts = Column(DateTime, nullable=True)
    exit_price = Column(Float, nullable=True)
    close_reason = Column(String(32), nullable=True)
    exit_cycle_id = Column(String(64), nullable=True)
    gross_ret = Column(Float, nullable=True)
    net_ret = Column(Float, nullable=True)
    holding_days = Column(Float, nullable=True)
    last_price = Column(Float, nullable=True)
    last_seen_at = Column(DateTime, nullable=True)
    rows_missing_sessions = Column(Integer, nullable=False, default=0)
    last_missing_session = Column(String(10), nullable=True)  # ET date of the last bump
    lost_at = Column(DateTime, nullable=True)
    weight = Column(Float, nullable=True)  # entry-study sizing weight; NULL for exit studies
    guard_blocked_cycles = Column(Integer, nullable=True)  # NULL = the stop guard never blocked
    guard_min_price_ratio = Column(Float, nullable=True)
    guard_first_blocked_at = Column(DateTime, nullable=True)  # naive UTC


class RuleStudyRun(Base):
    """One cycle in which an entry study's entry phase evaluated candidates."""

    __tablename__ = RUNS_TABLE_NAME
    __table_args__ = (
        UniqueConstraint("study_id", "session_date", "cycle_id", name="uq_rule_study_run"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    study_id = Column(String(64), nullable=False, index=True)
    session_date = Column(String(10), nullable=False)  # ET date, YYYY-MM-DD
    cycle_id = Column(String(64), nullable=False)
    ran_at = Column(DateTime, nullable=False)  # naive UTC
    status = Column(String(64), nullable=False)  # "ok" | "unmeasured:<cause>"


def is_duplicate_column_error(exc: BaseException) -> bool:
    """True for SQLite's (and Postgres's) "column already exists" error: a
    concurrent writer added it between our inspect and our ALTER."""
    msg = str(getattr(exc, "orig", None) or exc).lower()
    return "duplicate column" in msg or "already exists" in msg


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def naive_utc(dt: Any) -> Optional[datetime]:
    """A naive-UTC ``datetime`` (naive input is taken as UTC); None if unusable."""
    if dt is None:
        return None
    if isinstance(dt, pd.Timestamp):
        if pd.isna(dt):
            return None
        dt = dt.to_pydatetime()
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(dt, datetime):
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _clip(value: Any, n: int) -> Optional[str]:
    if value is None:
        return None
    return str(value)[:n]


class RuleShadowStore:
    """Store for ``rule_shadow_legs``. ``readonly=True`` never creates or writes."""

    def __init__(self, db_url: Optional[str] = None, readonly: bool = False) -> None:
        db_url = db_url or resolve_database_url()
        self._readonly = readonly
        self._table_ready = False
        if readonly:
            from db_config import create_readonly_db_engine

            self.engine = create_readonly_db_engine(db_url)
        else:
            self.engine = create_db_engine(db_url)
        self.Session = sessionmaker(bind=self.engine)

    # -- internals ------------------------------------------------------------
    def _ensure_table(self) -> None:
        """Lazy ``CREATE TABLE IF NOT EXISTS`` (write mode only)."""
        if self._readonly:
            raise RuntimeError("RuleShadowStore is read-only; cannot write.")
        if not self._table_ready:
            Base.metadata.create_all(self.engine)
            self._migrate_added_columns()
            self._table_ready = True

    def _table_columns(self) -> Optional[set]:
        """Column names of the existing table; None when it does not exist."""
        insp = inspect(self.engine)
        if not insp.has_table(TABLE_NAME):
            return None
        return {c["name"] for c in insp.get_columns(TABLE_NAME)}

    def _migrate_added_columns(self) -> None:
        """Idempotent ``ALTER TABLE ADD COLUMN`` for each ``_ADDED_COLUMNS``
        entry an existing table lacks (``create_all`` never adds columns)."""
        have = self._table_columns()
        if have is None:
            return
        missing = [c for c in _ADDED_COLUMNS if c not in have]
        if not missing:
            return
        added = []
        for col in missing:
            try:
                with self.engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {TABLE_NAME} ADD COLUMN {col} {_ADDED_COLUMNS[col]}"))
                added.append(col)
            except OperationalError as exc:
                # Check-then-ALTER race: another process (worktree, daemon)
                # added it after our inspect. Re-inspect; only a column that
                # is now really there is fine.
                if not is_duplicate_column_error(exc) or col not in (self._table_columns() or set()):
                    raise
        if added:
            logger.info("RuleShadowStore: added columns %s to %s.", added, TABLE_NAME)

    def _has_table(self, name: str = TABLE_NAME) -> bool:
        if self._table_ready:
            return True
        return bool(inspect(self.engine).has_table(name))

    # -- writes ---------------------------------------------------------------
    def open_legs(self, legs: Iterable[Mapping[str, Any]], *, opened_at: datetime,
                  opened_cycle_id: Optional[str] = None) -> int:
        """Insert-or-ignore legs keyed by (study_id, arm, symbol, source_entry_ts).

        Each mapping needs ``study_id``, ``arm``, ``symbol``,
        ``source_entry_ts``, ``source_entry_price`` and ``atr_multiple``;
        ``qty``, ``market_cap``, ``entry_atr``, ``atr_source`` and ``weight``
        (stored only when finite and > 0, else NULL) are optional. A leg
        missing a key field or a usable entry price is skipped (never stored
        with a guessed anchor). Returns rows inserted.
        Raises on a DB error.
        """
        self._ensure_table()
        rows = self._leg_values(legs, opened_at=opened_at, opened_cycle_id=opened_cycle_id)
        if not rows:
            return 0
        with self.engine.begin() as conn:
            return self._insert_legs(conn, rows)

    def open_legs_and_record_run(
        self,
        legs: Iterable[Mapping[str, Any]],
        *,
        opened_at: datetime,
        opened_cycle_id: Optional[str],
        study_id: str,
        session_date: str,
        cycle_id: str,
        ran_at: datetime,
        status: str = RUN_STATUS_OK,
    ) -> int:
        """Insert-or-ignore ``legs`` (as :meth:`open_legs`) AND the
        ``rule_study_runs`` marker (as :meth:`record_study_run`) in ONE
        transaction: either both land or neither does, so the ledger never
        has a cycle's legs without its marker. Idempotent (re-running the same
        cycle inserts nothing). ``legs`` may be empty (a marker only). Returns
        legs inserted. Raises on a DB error or an unusable marker key (then
        nothing is written)."""
        self._ensure_table()
        run = self._run_values(study_id, session_date=session_date, cycle_id=cycle_id,
                               ran_at=ran_at, status=status)
        rows = self._leg_values(legs, opened_at=opened_at, opened_cycle_id=opened_cycle_id)
        with self.engine.begin() as conn:
            n = self._insert_legs(conn, rows) if rows else 0
            self._insert_run(conn, run)
        return n

    # -- insert-or-ignore internals ---------------------------------------------
    def _leg_values(self, legs: Iterable[Mapping[str, Any]], *, opened_at: datetime,
                    opened_cycle_id: Optional[str]) -> List[Dict[str, Any]]:
        """Validated, de-duplicated column values of ``legs`` (a leg missing a
        key field or a usable entry price is dropped, never guessed)."""
        opened = naive_utc(opened_at)
        rows: List[Dict[str, Any]] = []
        keys = set()
        for leg in legs:
            study_id = _clip(leg.get("study_id"), 64)
            arm = _clip(leg.get("arm"), 8)
            symbol = (_clip(leg.get("symbol"), 32) or "").strip().upper()
            src_ts = naive_utc(leg.get("source_entry_ts"))
            price = _finite(leg.get("source_entry_price"))
            mult = _finite(leg.get("atr_multiple"))
            if not (study_id and arm and symbol and src_ts is not None):
                continue
            if price is None or price <= 0 or mult is None or mult <= 0:
                continue
            key = (study_id, arm, symbol, src_ts)
            if key in keys:
                continue
            keys.add(key)
            entry_atr = _finite(leg.get("entry_atr"))
            if entry_atr is not None and entry_atr <= 0:
                entry_atr = None
            weight = _finite(leg.get("weight"))
            if weight is not None and weight <= 0:
                weight = None
            rows.append(dict(
                study_id=study_id, arm=arm, symbol=symbol, source_entry_ts=src_ts,
                source_entry_price=price, qty=_finite(leg.get("qty")),
                market_cap=_finite(leg.get("market_cap")), atr_multiple=mult,
                entry_atr=entry_atr,
                atr_source=_clip(leg.get("atr_source"), 32) if entry_atr is not None else "unavailable",
                opened_at=opened, opened_cycle_id=_clip(opened_cycle_id, 64),
                status=STATUS_OPEN, rows_missing_sessions=0, weight=weight,
            ))
        return rows

    @staticmethod
    def _run_values(study_id: Any, *, session_date: Any, cycle_id: Any, ran_at: Any,
                    status: Any) -> Dict[str, Any]:
        sid = _clip(study_id, 64)
        sdate = str(session_date or "")[:10]
        cid = _clip(cycle_id, 64)
        ran = naive_utc(ran_at)
        if not sid or len(sdate) != 10 or not cid or ran is None:
            raise ValueError("a study run needs study_id, an ET session_date, cycle_id and ran_at")
        return dict(study_id=sid, session_date=sdate, cycle_id=cid, ran_at=ran,
                    status=_clip(status or RUN_STATUS_OK, _RUN_STATUS_LEN))

    def _unique_key_enforced(self, table_name: str, columns: Sequence[str]) -> bool:
        """Whether the existing table has a UNIQUE constraint/index on exactly
        ``columns`` (every table ``create_all`` made does; cached)."""
        cache = self.__dict__.setdefault("_unique_cache", {})
        if table_name not in cache:
            want = set(columns)
            insp = inspect(self.engine)
            found = any(set(u.get("column_names") or ()) == want
                        for u in insp.get_unique_constraints(table_name))
            found = found or any(bool(ix.get("unique")) and set(ix.get("column_names") or ()) == want
                                 for ix in insp.get_indexes(table_name))
            cache[table_name] = found
        return cache[table_name]

    def _insert_ignore(self, conn: Any, table: Any, values: Mapping[str, Any],
                       key_cols: Sequence[str]) -> int:
        """Insert one row unless its key already exists; 1 if inserted.

        With the table's unique key in place this is the database's own
        ``INSERT ... ON CONFLICT DO NOTHING`` (SQLite / PostgreSQL), so no
        pre-read is needed and a concurrent writer cannot make it raise.
        Otherwise (a legacy table without the key, or another dialect) it
        looks up that one key in the same transaction first."""
        dialect = conn.dialect.name
        if dialect in ("sqlite", "postgresql") and self._unique_key_enforced(table.name, key_cols):
            if dialect == "sqlite":
                from sqlalchemy.dialects.sqlite import insert as d_insert
            else:
                from sqlalchemy.dialects.postgresql import insert as d_insert
            res = conn.execute(d_insert(table).values(**values).on_conflict_do_nothing())
            return int(res.rowcount or 0)
        where = [table.c[k] == values[k] for k in key_cols]
        if conn.execute(table.select().with_only_columns(table.c.id).where(*where).limit(1)).first():
            return 0
        conn.execute(table.insert().values(**values))
        return 1

    def _insert_legs(self, conn: Any, rows: Sequence[Mapping[str, Any]]) -> int:
        table = RuleShadowLeg.__table__
        return sum(self._insert_ignore(conn, table, r, _LEG_KEY) for r in rows)

    def _insert_run(self, conn: Any, run: Mapping[str, Any]) -> int:
        return self._insert_ignore(conn, RuleStudyRun.__table__, run, _RUN_KEY)

    def close_leg(
        self,
        leg_id: int,
        *,
        exit_ts: datetime,
        exit_price: Optional[float],
        close_reason: str,
        exit_cycle_id: Optional[str],
        gross_ret: Optional[float],
        net_ret: Optional[float],
        holding_days: Optional[float],
    ) -> bool:
        """Close an OPEN leg. Returns False when it was not open (idempotent)."""
        self._ensure_table()
        with session_scope(self.Session) as session:
            res = session.execute(
                update(RuleShadowLeg)
                .where(RuleShadowLeg.id == int(leg_id), RuleShadowLeg.status == STATUS_OPEN)
                .values(
                    status=STATUS_CLOSED,
                    exit_ts=naive_utc(exit_ts),
                    exit_price=_finite(exit_price),
                    close_reason=_clip(close_reason, 32),
                    exit_cycle_id=_clip(exit_cycle_id, 64),
                    gross_ret=_finite(gross_ret),
                    net_ret=_finite(net_ret),
                    holding_days=_finite(holding_days),
                )
            )
            return bool(res.rowcount)

    def mark_seen(self, leg_ids: Iterable[int], *, price: Any, seen_at: datetime) -> int:
        """Record a dashboard sighting: ``last_seen_at``, ``last_price`` (only
        when finite and > 0) and reset the consecutive-missing counter.
        Open legs only. Returns rows updated."""
        ids = [int(i) for i in leg_ids]
        if not ids:
            return 0
        self._ensure_table()
        values: Dict[str, Any] = {
            "last_seen_at": naive_utc(seen_at),
            "rows_missing_sessions": 0,
            "last_missing_session": None,
        }
        px = _finite(price)
        if px is not None and px > 0:
            values["last_price"] = px
        with session_scope(self.Session) as session:
            res = session.execute(
                update(RuleShadowLeg)
                .where(RuleShadowLeg.id.in_(ids), RuleShadowLeg.status == STATUS_OPEN)
                .values(**values)
            )
            return int(res.rowcount or 0)

    def bump_missing(
        self,
        leg_ids: Iterable[int],
        *,
        session_date: str,
        now: datetime,
        lost_after: int = ROW_LOST_AFTER_SESSIONS,
    ) -> Dict[str, int]:
        """Count one missing ET session per open leg (at most once per
        ``session_date``); a leg reaching ``lost_after`` becomes ``row_lost``.
        Returns ``{"bumped": n, "row_lost": m}``."""
        ids = [int(i) for i in leg_ids]
        out = {"bumped": 0, "row_lost": 0}
        if not ids:
            return out
        self._ensure_table()
        sdate = str(session_date)[:10]
        lost_at = naive_utc(now)
        with session_scope(self.Session) as session:
            legs = (
                session.query(RuleShadowLeg)
                .filter(RuleShadowLeg.id.in_(ids), RuleShadowLeg.status == STATUS_OPEN)
                .all()
            )
            for leg in legs:
                if leg.last_missing_session == sdate:
                    continue
                leg.rows_missing_sessions = int(leg.rows_missing_sessions or 0) + 1
                leg.last_missing_session = sdate
                out["bumped"] += 1
                if leg.rows_missing_sessions >= int(lost_after):
                    leg.status = STATUS_ROW_LOST
                    leg.lost_at = lost_at
                    out["row_lost"] += 1
        return out

    def mark_row_lost(self, leg_id: int, *, now: datetime) -> bool:
        """Mark one OPEN leg ``row_lost`` explicitly. False when not open."""
        self._ensure_table()
        with session_scope(self.Session) as session:
            res = session.execute(
                update(RuleShadowLeg)
                .where(RuleShadowLeg.id == int(leg_id), RuleShadowLeg.status == STATUS_OPEN)
                .values(status=STATUS_ROW_LOST, lost_at=naive_utc(now))
            )
            return bool(res.rowcount)

    def mark_guard_blocked(self, leg_id: int, *, price_ratio: Any, at: datetime) -> bool:
        """Record one cycle in which the ATR stop's bad-price guard blocked a
        stop that would otherwise have fired on this OPEN leg: bump
        ``guard_blocked_cycles``, keep the lowest ``guard_min_price_ratio``
        and the first ``guard_first_blocked_at``. The leg's status, exit and
        returns are untouched. False when the leg is not open or the ratio is
        not a finite positive number (never a guessed value)."""
        ratio = _finite(price_ratio)
        if ratio is None or not ratio > 0:
            return False
        self._ensure_table()
        col = RuleShadowLeg
        with session_scope(self.Session) as session:
            res = session.execute(
                update(col)
                .where(col.id == int(leg_id), col.status == STATUS_OPEN)
                .values(
                    guard_blocked_cycles=func.coalesce(col.guard_blocked_cycles, 0) + 1,
                    guard_min_price_ratio=case(
                        (col.guard_min_price_ratio.is_(None), ratio),
                        (col.guard_min_price_ratio > ratio, ratio),
                        else_=col.guard_min_price_ratio,
                    ),
                    guard_first_blocked_at=func.coalesce(col.guard_first_blocked_at, naive_utc(at)),
                )
            )
            return bool(res.rowcount)

    def record_study_run(
        self,
        study_id: str,
        *,
        session_date: str,
        cycle_id: str,
        ran_at: datetime,
        status: str = RUN_STATUS_OK,
    ) -> bool:
        """Insert-or-ignore one ``rule_study_runs`` row keyed by
        ``(study_id, session_date, cycle_id)``. Returns True when inserted,
        False when it was already there. Raises on a DB error or an unusable
        argument (never stores a guessed key)."""
        self._ensure_table()
        run = self._run_values(study_id, session_date=session_date, cycle_id=cycle_id,
                               ran_at=ran_at, status=status)
        try:
            with self.engine.begin() as conn:
                return bool(self._insert_run(conn, run))
        except IntegrityError:
            return False  # a concurrent writer recorded the same cycle (legacy-table path)

    # -- reads ----------------------------------------------------------------
    def observed_sessions(self, study_id: str, *, strict: bool = False,
                          since: Optional[datetime] = None) -> Set[str]:
        """ET session dates (``YYYY-MM-DD``) with at least one ``"ok"``
        ``rule_study_runs`` row for ``study_id``. Empty when the table does
        not exist yet; on a DB error empty too unless ``strict`` (then it
        raises), like :meth:`read_frame`: a caller that must tell "none
        observed" from "unavailable" passes ``strict=True``. ``since`` (an
        instant; naive = UTC): only runs with ``ran_at`` at or after it count
        (a re-based study's cutoff)."""
        try:
            if not self._has_table(RUNS_TABLE_NAME):
                return set()
            session = self.Session()
            try:
                filters = [RuleStudyRun.study_id == str(study_id),
                           RuleStudyRun.status == RUN_STATUS_OK]
                if since is not None:
                    t = naive_utc(since)
                    if t is None:
                        raise ValueError("observed_sessions: unusable since")
                    filters.append(RuleStudyRun.ran_at >= t)
                rows = (
                    session.query(RuleStudyRun.session_date)
                    .filter(*filters)
                    .distinct()
                    .all()
                )
            finally:
                session.close()
        except Exception as exc:  # noqa: BLE001 -- dead-letter read
            if strict:
                raise
            logger.warning("RuleShadowStore observed_sessions read failed: %s", exc)
            return set()
        return {str(r[0]) for r in rows if r[0]}

    def read_frame(
        self,
        study_id: Optional[str] = None,
        status: Optional[str] = None,
        *,
        strict: bool = False,
        since: Optional[datetime] = None,
        study_ids: Optional[Iterable[str]] = None,
    ) -> pd.DataFrame:
        """All legs (optionally one study / one status), ordered by id, with
        UTC-aware timestamp columns. Empty frame when the table does not
        exist yet, or on a DB error unless ``strict``.

        ``study_ids`` (None = every study; an empty iterable = no legs):
        only those studies' legs. ``since`` (an instant; naive = UTC): only
        legs whose ``opened_at`` or ``source_entry_ts`` is at or after it
        (like :meth:`observed_sessions`). Both go into the SQL ``WHERE``."""
        filters = []
        if study_ids is not None:
            ids = sorted({str(x) for x in study_ids})
            if not ids:
                return pd.DataFrame(columns=FRAME_COLUMNS)
            filters.append(RuleShadowLeg.study_id.in_(ids))
        if since is not None:
            t = naive_utc(since)
            if t is None:
                raise ValueError("read_frame: unusable since")
            filters.append(or_(RuleShadowLeg.opened_at >= t, RuleShadowLeg.source_entry_ts >= t))
        if study_id is not None:
            filters.append(RuleShadowLeg.study_id == str(study_id))
        if status is not None:
            filters.append(RuleShadowLeg.status == str(status))
        return self._query_frame(filters, strict=strict)

    def read_ledger_window(
        self,
        study_ids: Iterable[str],
        *,
        entries_since: datetime,
        stop_closes_since: Optional[datetime] = None,
        symbols: Iterable[str] = (),
        strict: bool = True,
    ) -> pd.DataFrame:
        """The part of the ledger one shadow cycle needs, not the whole of it:
        legs of ``study_ids`` that are open, OR whose ``source_entry_ts`` is
        at/after ``entries_since`` (this and the previous ET day: the entry
        arms' session counts and this cycle's own keys), OR that closed on
        ``stop_atr`` at/after ``stop_closes_since`` (the arms' stop re-entry
        cooldown; None = none), OR whose symbol is in ``symbols`` (the held
        positions an exit study keys its legs on). Same frame shape as
        :meth:`read_frame`; ``strict`` (default True) raises on a DB error."""
        ids = [str(s) for s in study_ids]
        if not ids:
            return pd.DataFrame(columns=FRAME_COLUMNS)
        since = naive_utc(entries_since)
        if since is None:
            raise ValueError("read_ledger_window needs entries_since")
        any_of = [RuleShadowLeg.status == STATUS_OPEN, RuleShadowLeg.source_entry_ts >= since]
        stop_since = naive_utc(stop_closes_since)
        if stop_since is not None:
            any_of.append(and_(RuleShadowLeg.close_reason == STOP_ATR_CLOSE_REASON,
                               RuleShadowLeg.exit_ts >= stop_since))
        syms = sorted({str(s).strip().upper() for s in symbols if str(s).strip()})
        if syms:
            any_of.append(RuleShadowLeg.symbol.in_(syms))
        return self._query_frame([RuleShadowLeg.study_id.in_(ids), or_(*any_of)], strict=strict)

    def legs_open_at(self, study_id: str, arm: str, at: datetime, *, strict: bool = True) -> pd.DataFrame:
        """Legs of one study arm that were open at the instant ``at``: opened
        before it, and still open, or closed / marked ``row_lost`` at or after
        it. Only those rows are read (not the study's history). Same frame
        shape as :meth:`read_frame`; ``strict`` (default True) raises on a DB
        error."""
        t = naive_utc(at)
        if t is None:
            raise ValueError("legs_open_at needs a time")
        return self._query_frame([
            RuleShadowLeg.study_id == str(study_id),
            RuleShadowLeg.arm == str(arm),
            RuleShadowLeg.opened_at < t,
            or_(RuleShadowLeg.status == STATUS_OPEN, RuleShadowLeg.exit_ts >= t,
                RuleShadowLeg.lost_at >= t),
        ], strict=strict)

    def _query_frame(self, filters: Sequence[Any], *, strict: bool) -> pd.DataFrame:
        try:
            if not self._has_table():
                return pd.DataFrame(columns=FRAME_COLUMNS)
            # Select only the columns the table has: an older table read
            # through a read-only store (never migrated) lacks the added ones.
            have = None if self._table_ready else self._table_columns()
            cols = [c for c in FRAME_COLUMNS if have is None or c in have]
            session = self.Session()
            try:
                q = session.query(*[getattr(RuleShadowLeg, c) for c in cols])
                for f in filters:
                    q = q.filter(f)
                rows = q.order_by(RuleShadowLeg.id).all()
            finally:
                session.close()
        except Exception as exc:  # noqa: BLE001 -- dead-letter read
            if strict:
                raise
            logger.warning("RuleShadowStore read failed: %s", exc)
            return pd.DataFrame(columns=FRAME_COLUMNS)
        df = pd.DataFrame([tuple(r) for r in rows], columns=cols)
        for c in FRAME_COLUMNS:
            if c not in df.columns:
                df[c] = None
        df = df[FRAME_COLUMNS]
        for c in _TS_COLUMNS:
            df[c] = pd.to_datetime(df[c], utc=True, errors="coerce")
        return df

    def open_legs_frame(self, study_id: Optional[str] = None, *, strict: bool = False) -> pd.DataFrame:
        return self.read_frame(study_id=study_id, status=STATUS_OPEN, strict=strict)

    def open_leg_symbols(
        self,
        limit: Optional[int] = None,
        *,
        study_ids: Optional[Iterable[str]] = None,
    ) -> List[str]:
        """Distinct symbols with an open leg, newest source entry first,
        capped at ``limit`` (None = all; <= 0 = none). ``study_ids`` (None =
        every study) keeps only those studies' legs, so a closed or removed
        study's legs, which ``run_rule_shadow`` no longer evaluates, pin no
        symbol. [] on failure."""
        if limit is not None and int(limit) <= 0:
            return []
        df = self.open_legs_frame()
        if study_ids is not None and not df.empty:
            df = df[df["study_id"].astype(str).isin({str(s) for s in study_ids})]
        out = _newest_first_symbols(df)
        return out if limit is None else out[: int(limit)]

    def open_leg_symbols_by_study(self, study_ids: Iterable[str]) -> Dict[str, List[str]]:
        """``{study_id: distinct symbols with an open leg of that study,
        newest source entry first}`` for the given studies, from ONE read
        (an id with no open leg maps to []). The universe applies
        ``RULE_STUDY_MAX_UNIVERSE_SYMBOLS`` per study on top of this, so one
        study's legs cannot crowd out another's. Every list is empty when the
        read fails (logged by :meth:`read_frame`)."""
        ids = [str(s) for s in study_ids]
        df = self.open_legs_frame()
        out: Dict[str, List[str]] = {sid: [] for sid in ids}
        if df.empty:
            return out
        for sid in ids:
            out[sid] = _newest_first_symbols(df[df["study_id"].astype(str) == sid])
        return out


def _newest_first_symbols(df: pd.DataFrame) -> List[str]:
    """Distinct symbols of ``df``'s legs, newest ``source_entry_ts`` first;
    ties broken by symbol so a cap on the list is deterministic."""
    if df is None or df.empty:
        return []
    latest = df.groupby("symbol")["source_entry_ts"].max()
    order = sorted(latest.items(), key=lambda kv: (-kv[1].value if pd.notna(kv[1]) else 0, kv[0]))
    return [str(sym) for sym, _ in order]
