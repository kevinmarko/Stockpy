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

Table ``rule_shadow_deferrals`` (deferral studies, S4; study automation D2,
``.claude/study_automation_d2_s4_implementation_plan.md`` section 2.2): one
row per extended-session main_pipeline entry, keyed like the arm A leg it
belongs to, unique on ``(study_id, symbol, source_entry_ts)``. It holds arm B's
deferral: ``pending`` until the first usable regular-session cycle resolves
it, then ``opened`` (B's leg is in ``rule_shadow_legs`` with the same
``source_entry_ts`` and ``opened_at`` = B's open), ``deferred_cancelled`` or
``a_exited_first`` (B's return is 0 and the pair is kept), or ``a_lost`` /
``b_unpriced`` / ``b_missed_session`` / ``b_multiple_unavailable`` (the pair is
dropped and counted). A
separate table because a pending or cancelled B has no entry price, and a leg's
``source_entry_price`` is NOT NULL (CONSTRAINT #4: never a placeholder).
Every resolution is guarded by ``status = 'pending'`` (idempotent).

Table ``rule_shadow_sizing`` (sizing studies, S6; study automation D2,
``.claude/study_automation_d2_s6_implementation_plan.md`` section 2.2): one
row per main_pipeline entry the study paired, unique on ``(study_id, symbol,
source_entry_ts)``, written in the SAME transaction as the entry's arm A and
arm B legs (:meth:`RuleShadowStore.open_legs_and_sizing`). It holds each arm's
weight: ``w_a`` (the matched ``entry_decisions`` taken row's
``effective_weight``, with its ``kelly_target``, ``sizing_source`` and
``regime_multiplier``) and ``w_b`` (the probe as live applies it; 0 with
``w_b_reason`` when the probe would have been withheld), plus the probe
setting, the probe-floor flag, the position's entry-snapshot weight (a
cross-check only), the live ATR multiple at open and the sizing path. A side
table because a leg's ``weight`` is NULL for a value <= 0, and a legitimate
``w_b = 0`` must be stored. Write-once: nothing ever updates it.

Exit-rules legs (S5; study automation D2,
``.claude/study_automation_d2_s5_implementation_plan.md`` sections 2.4 and
2.6) carry their per-leg exit state in six nullable ``rule_shadow_legs``
columns that every other study leaves NULL (no new table: the state belongs
to one leg): the high-water mark ``high_water_price`` / ``high_water_at``
(set to the entry price at open, raised only, by :meth:`RuleShadowStore.mark_seen`'s
``high_water_ids``, in the same transaction as the sighting), the count of
prices the bad-price guard kept from raising it (``high_water_guard_skips``),
arm C's time-stop due date (``time_stop_due_date``, an ET date; NULL = the
calendar was unknown, recomputed while NULL by :meth:`RuleShadowStore.set_time_stop_due`)
and the cycles a due time stop waited for a usable, guard-passing price
(``time_stop_wait_cycles``), and the session of the close (``exit_session``).
The two per-cycle counters are keyed to the cycle: a bump applies only to a
leg whose ``last_seen_at`` is before the cycle instant, and moves it there, so
re-running a cycle changes nothing.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set

import pandas as pd
from sqlalchemy import (Boolean, Column, DateTime, Float, Index, Integer, String, UniqueConstraint, and_, case, func,
                        inspect, or_, text, update)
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

DEFERRALS_TABLE_NAME = "rule_shadow_deferrals"
DEFERRAL_PENDING = "pending"
DEFERRAL_OPENED = "opened"
#: B's re-check at the open said not BUY / STRONG BUY (or an exit row): B = 0, kept.
DEFERRAL_CANCELLED = "deferred_cancelled"
#: A closed in a cycle before the one B would open in: B = 0, kept.
DEFERRAL_A_EXITED_FIRST = "a_exited_first"
#: A's leg became row_lost (or is missing) before B opened: dropped, counted.
DEFERRAL_A_LOST = "a_lost"
#: The target session passed with eligible cycles but no usable row price: dropped.
DEFERRAL_B_UNPRICED = "b_unpriced"
#: The target session passed with no eligible cycle at all: dropped, counted.
DEFERRAL_B_MISSED_SESSION = "b_missed_session"
#: The target session passed with eligible, priced BUY cycles in which the
#: live ATR multiple was unreadable (B never opens at a guessed multiple):
#: dropped, counted (batch review 11: was mislabelled ``b_missed_session``).
DEFERRAL_B_MULTIPLE_UNAVAILABLE = "b_multiple_unavailable"
DEFERRAL_STATUSES = frozenset({
    DEFERRAL_PENDING, DEFERRAL_OPENED, DEFERRAL_CANCELLED, DEFERRAL_A_EXITED_FIRST,
    DEFERRAL_A_LOST, DEFERRAL_B_UNPRICED, DEFERRAL_B_MISSED_SESSION, DEFERRAL_B_MULTIPLE_UNAVAILABLE,
})
DEFERRAL_COLUMNS = [
    "id", "study_id", "symbol", "source_entry_ts", "decision_session", "decided_at",
    "decision_cycle_id", "decision_price", "ext_spread_bps", "target_session_date", "status",
    "b_unpriced_cycles", "resolved_at", "resolved_cycle_id", "b_action_signal", "b_pre_macro_signal",
    "b_price", "b_cycle_started_at", "created_at", "b_multiple_unavailable_cycles",
]
_DEFERRAL_TS_COLUMNS = ("source_entry_ts", "decided_at", "resolved_at", "b_cycle_started_at", "created_at")
_DEFERRAL_KEY = ("study_id", "symbol", "source_entry_ts")

SIZING_TABLE_NAME = "rule_shadow_sizing"
SIZING_COLUMNS = [
    "id", "study_id", "symbol", "source_entry_ts", "decision_id", "decision_cycle_id", "decided_at",
    "session", "kelly_target", "sizing_source", "regime_multiplier", "w_a", "probe_setting", "w_b",
    "w_b_reason", "floor_on", "snapshot_weight", "atr_multiple_at_open", "sizing_path", "created_at",
]
_SIZING_TS_COLUMNS = ("source_entry_ts", "decided_at", "created_at")
_SIZING_KEY = ("study_id", "symbol", "source_entry_ts")
#: The live sizing sources an S6 arm A weight may carry (main_orchestrator's
#: ``sizing_source``): a positive Kelly Target, the cold-start probe, the floor.
SIZING_SOURCES = frozenset({"kelly", "probe", "probe_floor"})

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
    "high_water_price", "high_water_at", "high_water_guard_skips", "time_stop_due_date",
    "time_stop_wait_cycles", "exit_session",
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
    # Rule study S5 (D2 S5 PR 1): exit-rules legs' state (module docstring);
    # NULL on every other study's legs.
    "high_water_price": "REAL",
    "high_water_at": "TIMESTAMP",
    "high_water_guard_skips": "INTEGER",
    "time_stop_due_date": "VARCHAR(10)",
    "time_stop_wait_cycles": "INTEGER",
    "exit_session": "VARCHAR(8)",
}
#: Nullable deferral-table columns added after it first shipped (same
#: migration; reads select only the columns an older table has).
_ADDED_DEFERRAL_COLUMNS: Dict[str, str] = {
    # Eligible target-session cycles in which B was priced and still BUY but
    # the live ATR multiple was unreadable (batch review 11).
    "b_multiple_unavailable_cycles": "INTEGER",
}
#: Kept for callers/tests that name the REAL-typed subset.
_ADDED_REAL_COLUMNS = tuple(c for c, t in _ADDED_COLUMNS.items() if t == "REAL")
_TS_COLUMNS = ("source_entry_ts", "opened_at", "exit_ts", "last_seen_at", "lost_at", "guard_first_blocked_at",
               "high_water_at")
#: A close's paper session (``exit_session``; S5 legs only).
EXIT_SESSIONS = frozenset({"regular", "pre", "post"})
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
    # Exit-rules (S5) state; NULL on every other study's legs.
    high_water_price = Column(Float, nullable=True)  # highest guard-passing evaluated price (>= entry)
    high_water_at = Column(DateTime, nullable=True)  # naive UTC: when it was set
    high_water_guard_skips = Column(Integer, nullable=True)  # cycles the guard kept a price from raising it
    time_stop_due_date = Column(String(10), nullable=True)  # ET date; NULL = no time stop or calendar unknown
    time_stop_wait_cycles = Column(Integer, nullable=True)  # due cycles without a usable, guard-passing price
    exit_session = Column(String(8), nullable=True)  # regular | pre | post (the close's session)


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


class RuleShadowDeferral(Base):
    """Arm B's deferral of one extended-session entry (deferral studies, S4)."""

    __tablename__ = DEFERRALS_TABLE_NAME
    __table_args__ = (
        UniqueConstraint("study_id", "symbol", "source_entry_ts", name="uq_rule_shadow_deferral"),
        Index("ix_rule_shadow_deferrals_study_status", "study_id", "status"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    study_id = Column(String(64), nullable=False)
    symbol = Column(String(32), nullable=False)
    source_entry_ts = Column(DateTime, nullable=False)  # naive UTC: A's real entry_ts (the pair key)
    decision_session = Column(String(8), nullable=False)  # "pre" | "post"
    decided_at = Column(DateTime, nullable=False)  # naive UTC: the matched entry_decisions row
    decision_cycle_id = Column(String(64), nullable=True)
    decision_price = Column(Float, nullable=True)  # the extended ask the decision was priced at
    ext_spread_bps = Column(Float, nullable=True)  # that ask's spread; NULL = not recorded
    target_session_date = Column(String(10), nullable=True)  # ET date; NULL = calendar unknown (recomputed)
    status = Column(String(24), nullable=False, default=DEFERRAL_PENDING)
    #: Eligible target-session cycles in which B found no row or no usable price.
    b_unpriced_cycles = Column(Integer, nullable=False, default=0)
    resolved_at = Column(DateTime, nullable=True)
    resolved_cycle_id = Column(String(64), nullable=True)
    b_action_signal = Column(String(32), nullable=True)
    b_pre_macro_signal = Column(String(32), nullable=True)
    b_price = Column(Float, nullable=True)
    b_cycle_started_at = Column(DateTime, nullable=True)  # naive UTC
    created_at = Column(DateTime, nullable=False)
    #: Eligible target-session cycles in which B was priced and still BUY but
    #: the live ATR multiple was unreadable (NULL on rows older than it = 0).
    b_multiple_unavailable_cycles = Column(Integer, nullable=True)


class RuleShadowSizing(Base):
    """Each arm's weight for one paired entry (sizing studies, S6)."""

    __tablename__ = SIZING_TABLE_NAME
    __table_args__ = (
        UniqueConstraint("study_id", "symbol", "source_entry_ts", name="uq_rule_shadow_sizing"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    study_id = Column(String(64), nullable=False, index=True)
    symbol = Column(String(32), nullable=False)
    source_entry_ts = Column(DateTime, nullable=False)  # naive UTC: the real entry_ts (the legs' key)
    decision_id = Column(Integer, nullable=True)  # entry_decisions.id of the matched taken row
    decision_cycle_id = Column(String(64), nullable=True)
    decided_at = Column(DateTime, nullable=False)  # naive UTC
    session = Column(String(16), nullable=False)  # regular | pre | post
    kelly_target = Column(Float, nullable=True)  # the row's raw Kelly Target (log); NULL = unknown
    sizing_source = Column(String(16), nullable=False)  # kelly | probe | probe_floor
    regime_multiplier = Column(Float, nullable=True)
    w_a = Column(Float, nullable=False)  # arm A: the live effective_weight (> 0)
    probe_setting = Column(Float, nullable=False)  # live PAPER_PIPELINE_PROBE_WEIGHT at open (> 0)
    w_b = Column(Float, nullable=False)  # arm B: the probe as live applies it (>= 0)
    w_b_reason = Column(String(48), nullable=True)  # why w_b is not the computed probe; NULL = it is
    floor_on = Column(Boolean, nullable=True)  # PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY at open
    snapshot_weight = Column(Float, nullable=True)  # entry snapshot effective_weight (cross-check only)
    atr_multiple_at_open = Column(Float, nullable=True)
    sizing_path = Column(String(48), nullable=True)  # StrategyEngine sizing path (operator answer 5)
    created_at = Column(DateTime, nullable=False)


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


def _iso_date_or_none(value: Any) -> Optional[str]:
    """``YYYY-MM-DD`` of a date / ISO string, else None (never guessed)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        value = value.date()
    if hasattr(value, "isoformat") and not isinstance(value, str):
        value = value.isoformat()
    text_ = str(value)[:10]
    try:
        datetime.strptime(text_, "%Y-%m-%d")
    except ValueError:
        return None
    return text_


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

    def _columns_of(self, table: str) -> Optional[set]:
        """Column names of the existing ``table``; None when it does not exist."""
        insp = inspect(self.engine)
        if not insp.has_table(table):
            return None
        return {c["name"] for c in insp.get_columns(table)}

    def _table_columns(self) -> Optional[set]:
        """Column names of the existing legs table; None when it does not exist."""
        return self._columns_of(TABLE_NAME)

    def _deferral_table_columns(self) -> Optional[set]:
        """Column names of the existing deferrals table; None when it does not exist."""
        return self._columns_of(DEFERRALS_TABLE_NAME)

    def _migrate_added_columns(self) -> None:
        """Idempotent ``ALTER TABLE ADD COLUMN`` for each ``_ADDED_COLUMNS``
        (legs) / ``_ADDED_DEFERRAL_COLUMNS`` (deferrals) entry an existing
        table lacks (``create_all`` never adds columns)."""
        for table, wanted, columns in ((TABLE_NAME, _ADDED_COLUMNS, self._table_columns),
                                       (DEFERRALS_TABLE_NAME, _ADDED_DEFERRAL_COLUMNS,
                                        self._deferral_table_columns)):
            have = columns()
            if have is None:
                continue
            missing = [c for c in wanted if c not in have]
            if not missing:
                continue
            added = []
            for col in missing:
                try:
                    with self.engine.begin() as conn:
                        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {wanted[col]}"))
                    added.append(col)
                except OperationalError as exc:
                    # Check-then-ALTER race: another process (worktree, daemon)
                    # added it after our inspect. Re-inspect; only a column that
                    # is now really there is fine.
                    if not is_duplicate_column_error(exc) or col not in (columns() or set()):
                        raise
            if added:
                logger.info("RuleShadowStore: added columns %s to %s.", added, table)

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
            row = dict(
                study_id=study_id, arm=arm, symbol=symbol, source_entry_ts=src_ts,
                source_entry_price=price, qty=_finite(leg.get("qty")),
                market_cap=_finite(leg.get("market_cap")), atr_multiple=mult,
                entry_atr=entry_atr,
                atr_source=_clip(leg.get("atr_source"), 32) if entry_atr is not None else "unavailable",
                opened_at=opened, opened_cycle_id=_clip(opened_cycle_id, 64),
                status=STATUS_OPEN, rows_missing_sessions=0, weight=weight,
            )
            row.update(self._exit_rules_state(leg, opened=opened))
            rows.append(row)
        return rows

    @staticmethod
    def _exit_rules_state(leg: Mapping[str, Any], *, opened: Optional[datetime]) -> Dict[str, Any]:
        """The S5 state columns a new leg carries, only those its mapping sets
        (every other study's legs insert exactly the columns they did before).
        A non-finite or <= 0 mark, a malformed due date or a negative counter
        is stored NULL, never guessed; ``high_water_at`` defaults to
        ``opened_at``."""
        out: Dict[str, Any] = {}
        if "high_water_price" in leg:
            hw = _finite(leg.get("high_water_price"))
            out["high_water_price"] = hw if hw is not None and hw > 0 else None
            at = naive_utc(leg.get("high_water_at")) if leg.get("high_water_at") is not None else opened
            out["high_water_at"] = at if out["high_water_price"] is not None else None
        for col in ("high_water_guard_skips", "time_stop_wait_cycles"):
            if col in leg:
                v = leg.get(col)
                ok = v is not None and not isinstance(v, bool) and isinstance(v, int) and v >= 0
                out[col] = int(v) if ok else None
        if "time_stop_due_date" in leg:
            out["time_stop_due_date"] = _iso_date_or_none(leg.get("time_stop_due_date"))
        return out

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
        exit_session: Optional[str] = None,
    ) -> bool:
        """Close an OPEN leg. Returns False when it was not open (idempotent).
        ``exit_session`` (S5 legs: ``regular`` / ``pre`` / ``post``) is stored
        only when given and known; other studies leave it NULL."""
        self._ensure_table()
        values: Dict[str, Any] = dict(
            status=STATUS_CLOSED,
            exit_ts=naive_utc(exit_ts),
            exit_price=_finite(exit_price),
            close_reason=_clip(close_reason, 32),
            exit_cycle_id=_clip(exit_cycle_id, 64),
            gross_ret=_finite(gross_ret),
            net_ret=_finite(net_ret),
            holding_days=_finite(holding_days),
        )
        if exit_session is not None:
            values["exit_session"] = exit_session if exit_session in EXIT_SESSIONS else None
        with session_scope(self.Session) as session:
            res = session.execute(
                update(RuleShadowLeg)
                .where(RuleShadowLeg.id == int(leg_id), RuleShadowLeg.status == STATUS_OPEN)
                .values(**values)
            )
            return bool(res.rowcount)

    def mark_seen(
        self,
        leg_ids: Iterable[int],
        *,
        price: Any,
        seen_at: datetime,
        high_water_ids: Iterable[int] = (),
        high_water_skip_ids: Iterable[int] = (),
        time_stop_wait_ids: Iterable[int] = (),
        stats: Optional[Dict[str, int]] = None,
    ) -> int:
        """Record a dashboard sighting: ``last_seen_at``, ``last_price`` (only
        when finite and > 0) and reset the consecutive-missing counter.
        Open legs only. Returns rows updated.

        Exit-rules legs (S5), in the SAME transaction, before the sighting:
        ``time_stop_wait_ids`` / ``high_water_skip_ids`` each count one cycle
        (keyed to the cycle: only legs whose ``last_seen_at`` is before
        ``seen_at``, so re-running the cycle is a no-op), and
        ``high_water_ids`` raise the high-water mark to ``price`` (rise only:
        ``high_water_price IS NULL OR high_water_price < price``; no raise
        without a finite price > 0). Ids outside ``leg_ids`` are ignored. A
        failed write leaves the sighting, the counters and the mark unchanged.
        ``stats`` (optional) receives ``high_water_raised``,
        ``high_water_guard_skips`` and ``time_stop_waits`` (rows changed)."""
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
        in_ids = set(ids)
        raise_ids = sorted({int(i) for i in high_water_ids} & in_ids)
        skip_ids = sorted({int(i) for i in high_water_skip_ids} & in_ids)
        wait_ids = sorted({int(i) for i in time_stop_wait_ids} & in_ids)
        at = naive_utc(seen_at)
        with session_scope(self.Session) as session:
            counts = {"high_water_raised": 0, "high_water_guard_skips": 0, "time_stop_waits": 0}
            if skip_ids or wait_ids or raise_ids:
                # One eligibility read for both counters (the sighting below
                # moves last_seen_at for every leg afterwards).
                fresh = self._not_seen_since(session, sorted(set(skip_ids) | set(wait_ids)), at)
                counts["time_stop_waits"] = self._bump(
                    session, [i for i in wait_ids if i in fresh], RuleShadowLeg.time_stop_wait_cycles,
                    "time_stop_wait_cycles")
                counts["high_water_guard_skips"] = self._bump(
                    session, [i for i in skip_ids if i in fresh], RuleShadowLeg.high_water_guard_skips,
                    "high_water_guard_skips")
                if raise_ids and px is not None and px > 0:
                    col = RuleShadowLeg
                    res = session.execute(
                        update(col)
                        .where(col.id.in_(raise_ids), col.status == STATUS_OPEN,
                               or_(col.high_water_price.is_(None), col.high_water_price < px))
                        .values(high_water_price=px, high_water_at=at)
                    )
                    counts["high_water_raised"] = int(res.rowcount or 0)
            res = session.execute(
                update(RuleShadowLeg)
                .where(RuleShadowLeg.id.in_(ids), RuleShadowLeg.status == STATUS_OPEN)
                .values(**values)
            )
            n = int(res.rowcount or 0)
        if stats is not None:
            stats.update(counts)
        return n

    @staticmethod
    def _not_seen_since(session: Any, ids: Sequence[int], at: Optional[datetime]) -> Set[int]:
        """The OPEN legs in ``ids`` whose ``last_seen_at`` is NULL or before
        ``at`` (not yet counted in this cycle)."""
        if not ids or at is None:
            return set()
        col = RuleShadowLeg
        rows = session.execute(
            col.__table__.select().with_only_columns(col.__table__.c.id)
            .where(col.__table__.c.id.in_(list(ids)), col.__table__.c.status == STATUS_OPEN,
                   or_(col.__table__.c.last_seen_at.is_(None), col.__table__.c.last_seen_at < at))
        ).all()
        return {int(r[0]) for r in rows}

    @staticmethod
    def _bump(session: Any, ids: Sequence[int], column: Any, name: str) -> int:
        """``column += 1`` on the OPEN legs in ``ids``. Returns rows bumped."""
        if not ids:
            return 0
        col = RuleShadowLeg
        res = session.execute(
            update(col).where(col.id.in_(list(ids)), col.status == STATUS_OPEN)
            .values(**{name: func.coalesce(column, 0) + 1})
        )
        return int(res.rowcount or 0)

    @staticmethod
    def _bump_per_cycle(session: Any, ids: Sequence[int], column: Any, name: str, at: Optional[datetime]) -> int:
        """``column += 1`` on the OPEN legs in ``ids`` whose ``last_seen_at``
        is before ``at`` (NULL counts as before), moving it to ``at``: one
        bump per cycle per leg. Returns rows bumped."""
        if not ids or at is None:
            return 0
        col = RuleShadowLeg
        res = session.execute(
            update(col)
            .where(col.id.in_(list(ids)), col.status == STATUS_OPEN,
                   or_(col.last_seen_at.is_(None), col.last_seen_at < at))
            .values(**{name: func.coalesce(column, 0) + 1, "last_seen_at": at})
        )
        return int(res.rowcount or 0)

    def bump_high_water_guard_skips(self, leg_ids: Iterable[int], *, at: datetime) -> int:
        """Count one cycle in which the bad-price guard kept an evaluated price
        from raising these OPEN S5 legs' high-water mark (keyed to the cycle,
        as :meth:`mark_seen`'s ``high_water_skip_ids``; moves ``last_seen_at``
        to ``at``). Returns rows bumped."""
        ids = sorted({int(i) for i in leg_ids})
        if not ids:
            return 0
        self._ensure_table()
        with session_scope(self.Session) as session:
            return self._bump_per_cycle(session, ids, RuleShadowLeg.high_water_guard_skips,
                                        "high_water_guard_skips", naive_utc(at))

    def bump_time_stop_wait(self, leg_ids: Iterable[int], *, at: datetime) -> int:
        """Count one cycle in which these OPEN S5 legs' due time stop found no
        usable, guard-passing price (an unpriced extended-session leg; a seen
        leg's wait goes through :meth:`mark_seen`'s ``time_stop_wait_ids``).
        Keyed to the cycle: only legs whose ``last_seen_at`` is before ``at``,
        moving it to ``at`` (for an S5 leg ``last_seen_at`` is the last cycle
        that evaluated it on a row; ``last_price`` is untouched). Returns rows
        bumped."""
        ids = sorted({int(i) for i in leg_ids})
        if not ids:
            return 0
        self._ensure_table()
        with session_scope(self.Session) as session:
            return self._bump_per_cycle(session, ids, RuleShadowLeg.time_stop_wait_cycles,
                                        "time_stop_wait_cycles", naive_utc(at))

    def set_time_stop_due(self, leg_id: int, due_date: Any) -> bool:
        """Fill an OPEN leg's NULL ``time_stop_due_date`` (the calendar was
        unknown when it opened). False when not open or already set. Raises
        ``ValueError`` on a malformed date, and on a DB error."""
        due = _iso_date_or_none(due_date)
        if due is None:
            raise ValueError(f"set_time_stop_due: not an ISO date: {due_date!r}")
        self._ensure_table()
        col = RuleShadowLeg
        with session_scope(self.Session) as session:
            res = session.execute(
                update(col)
                .where(col.id == int(leg_id), col.status == STATUS_OPEN, col.time_stop_due_date.is_(None))
                .values(time_stop_due_date=due)
            )
            return bool(res.rowcount)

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

    # -- deferrals (S4) ---------------------------------------------------------
    @staticmethod
    def _deferral_values(deferrals: Iterable[Mapping[str, Any]], *, created_at: Any) -> List[Dict[str, Any]]:
        """Validated column values of new ``pending`` deferral rows. Raises
        ``ValueError`` on an unusable one (never stored with a guessed key)."""
        created = naive_utc(created_at)
        if created is None:
            raise ValueError("a deferral needs created_at")
        rows: List[Dict[str, Any]] = []
        keys = set()
        for d in deferrals:
            sid = _clip(d.get("study_id"), 64)
            sym = (_clip(d.get("symbol"), 32) or "").strip().upper()
            src = naive_utc(d.get("source_entry_ts"))
            decided = naive_utc(d.get("decided_at"))
            sess = str(d.get("decision_session") or "")
            if not (sid and sym and src is not None and decided is not None) or sess not in ("pre", "post"):
                raise ValueError("a deferral needs study_id, symbol, source_entry_ts, decided_at and a "
                                 "pre/post decision_session")
            tgt = d.get("target_session_date")
            if tgt is not None:
                tgt = str(tgt)[:10]
                datetime.strptime(tgt, "%Y-%m-%d")  # raises ValueError when malformed
            key = (sid, sym, src)
            if key in keys:
                continue
            keys.add(key)
            price = _finite(d.get("decision_price"))
            spread = _finite(d.get("ext_spread_bps"))
            rows.append(dict(
                study_id=sid, symbol=sym, source_entry_ts=src, decision_session=sess,
                decided_at=decided, decision_cycle_id=_clip(d.get("decision_cycle_id"), 64),
                decision_price=price if price is not None and price > 0 else None,
                ext_spread_bps=spread if spread is not None and spread >= 0 else None,
                target_session_date=tgt, status=DEFERRAL_PENDING, b_unpriced_cycles=0,
                b_multiple_unavailable_cycles=0, created_at=created,
            ))
        return rows

    def open_legs_and_deferrals(
        self,
        legs: Iterable[Mapping[str, Any]],
        deferrals: Iterable[Mapping[str, Any]],
        *,
        opened_at: datetime,
        opened_cycle_id: Optional[str],
    ) -> Dict[str, int]:
        """Insert-or-ignore arm A ``legs`` (as :meth:`open_legs`) AND their
        ``pending`` deferral rows in ONE transaction, so an A leg never exists
        without its deferral (or the reverse). Every deferral must have a
        usable leg with the same ``(study_id, symbol, source_entry_ts)`` in
        ``legs``, else ``ValueError`` and nothing is written. Idempotent.
        Returns ``{"legs": n, "deferrals": m}`` inserted. Raises on a DB error."""
        self._ensure_table()
        rows = self._leg_values(legs, opened_at=opened_at, opened_cycle_id=opened_cycle_id)
        defs = self._deferral_values(deferrals, created_at=opened_at)
        leg_keys = {(r["study_id"], r["symbol"], r["source_entry_ts"]) for r in rows}
        for d in defs:
            if (d["study_id"], d["symbol"], d["source_entry_ts"]) not in leg_keys:
                raise ValueError(f"deferral {d['study_id']}/{d['symbol']} has no usable arm A leg")
        table = RuleShadowDeferral.__table__
        with self.engine.begin() as conn:
            n_legs = self._insert_legs(conn, rows) if rows else 0
            n_defs = sum(self._insert_ignore(conn, table, d, _DEFERRAL_KEY) for d in defs)
        return {"legs": int(n_legs), "deferrals": int(n_defs)}

    def resolve_deferral(
        self,
        deferral_id: int,
        status: str,
        *,
        resolved_at: datetime,
        resolved_cycle_id: Optional[str] = None,
        b_action_signal: Any = None,
        b_pre_macro_signal: Any = None,
        b_price: Any = None,
        b_cycle_started_at: Any = None,
        b_leg: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        """Resolve one ``pending`` deferral to ``status`` in ONE transaction:
        ``UPDATE ... WHERE status = 'pending'`` and, for ``opened``, the B leg
        insert (``b_leg``, keyed like the deferral: same study, symbol and
        ``source_entry_ts``; ``opened_at`` = ``resolved_at``). Returns False
        when the row was not pending (idempotent: nothing written). Raises
        ``ValueError`` on an unknown status, ``opened`` without a usable B leg
        (or a B leg on any other status), or a B leg keyed on another entry;
        raises on a DB error (then nothing is written)."""
        if status not in DEFERRAL_STATUSES or status == DEFERRAL_PENDING:
            raise ValueError(f"unknown deferral resolution {status!r}")
        if (status == DEFERRAL_OPENED) != (b_leg is not None):
            raise ValueError("a B leg is written exactly when the deferral resolves 'opened'")
        self._ensure_table()
        leg_rows: List[Dict[str, Any]] = []
        if b_leg is not None:
            leg_rows = self._leg_values([b_leg], opened_at=resolved_at, opened_cycle_id=resolved_cycle_id)
            if not leg_rows:
                raise ValueError("the B leg has no usable key, entry price or multiple")
        price = _finite(b_price)
        tbl = RuleShadowDeferral.__table__
        with self.engine.begin() as conn:
            key = conn.execute(
                tbl.select().with_only_columns(tbl.c.study_id, tbl.c.symbol, tbl.c.source_entry_ts)
                .where(tbl.c.id == int(deferral_id))
            ).first()
            if key is None:
                return False
            if leg_rows and (leg_rows[0]["study_id"], leg_rows[0]["symbol"], leg_rows[0]["source_entry_ts"]) \
                    != (key[0], key[1], key[2]):
                raise ValueError("the B leg is keyed on another entry than its deferral")
            res = conn.execute(
                update(tbl)
                .where(tbl.c.id == int(deferral_id), tbl.c.status == DEFERRAL_PENDING)
                .values(
                    status=status, resolved_at=naive_utc(resolved_at),
                    resolved_cycle_id=_clip(resolved_cycle_id, 64),
                    b_action_signal=_clip(b_action_signal, 32),
                    b_pre_macro_signal=_clip(b_pre_macro_signal, 32),
                    b_price=price if price is not None and price > 0 else None,
                    b_cycle_started_at=naive_utc(b_cycle_started_at),
                )
            )
            if not res.rowcount:
                return False
            if leg_rows and self._insert_legs(conn, leg_rows) != 1:
                # The B leg already exists while its deferral was pending:
                # inconsistent; roll the resolution back (raise) and report it.
                raise RuntimeError(f"deferral {deferral_id}: B leg already in the ledger")
        return True

    def set_deferral_target(self, deferral_id: int, target_session_date: str) -> bool:
        """Fill a ``pending`` deferral's NULL ``target_session_date`` (the
        calendar was unknown when it opened). False when not pending or
        already set. Raises on a malformed date or a DB error."""
        tgt = str(target_session_date)[:10]
        datetime.strptime(tgt, "%Y-%m-%d")
        self._ensure_table()
        tbl = RuleShadowDeferral.__table__
        with self.engine.begin() as conn:
            res = conn.execute(
                update(tbl)
                .where(tbl.c.id == int(deferral_id), tbl.c.status == DEFERRAL_PENDING,
                       tbl.c.target_session_date.is_(None))
                .values(target_session_date=tgt)
            )
            return bool(res.rowcount)

    def bump_deferral_unpriced(self, deferral_id: int) -> bool:
        """Count one eligible target-session cycle in which B found no row or
        no usable price (``pending`` rows only). False when not pending."""
        self._ensure_table()
        tbl = RuleShadowDeferral.__table__
        with self.engine.begin() as conn:
            res = conn.execute(
                update(tbl)
                .where(tbl.c.id == int(deferral_id), tbl.c.status == DEFERRAL_PENDING)
                .values(b_unpriced_cycles=func.coalesce(tbl.c.b_unpriced_cycles, 0) + 1)
            )
            return bool(res.rowcount)

    def bump_deferral_multiple_unavailable(self, deferral_id: int) -> bool:
        """Count one eligible target-session cycle in which B was priced and
        still BUY but the live ATR multiple was unreadable (``pending`` rows
        only). False when not pending."""
        self._ensure_table()
        tbl = RuleShadowDeferral.__table__
        with self.engine.begin() as conn:
            res = conn.execute(
                update(tbl)
                .where(tbl.c.id == int(deferral_id), tbl.c.status == DEFERRAL_PENDING)
                .values(b_multiple_unavailable_cycles=func.coalesce(tbl.c.b_multiple_unavailable_cycles, 0) + 1)
            )
            return bool(res.rowcount)

    def read_deferrals(self, study_id: Optional[str] = None, status: Optional[str] = None, *,
                       strict: bool = False) -> pd.DataFrame:
        """Deferral rows (optionally one study / one status), ordered by id,
        timestamps UTC-aware. Empty when the table does not exist yet, or on a
        DB error unless ``strict``. An older table read through a read-only
        store (never migrated) gives a column it lacks as all-None."""
        filters = []
        if study_id is not None:
            filters.append(RuleShadowDeferral.study_id == str(study_id))
        if status is not None:
            filters.append(RuleShadowDeferral.status == str(status))
        try:
            if not self._has_table(DEFERRALS_TABLE_NAME):
                return pd.DataFrame(columns=DEFERRAL_COLUMNS)
            have = None if self._table_ready else self._deferral_table_columns()
            cols = [c for c in DEFERRAL_COLUMNS if have is None or c in have]
            session = self.Session()
            try:
                q = session.query(*[getattr(RuleShadowDeferral, c) for c in cols])
                for f in filters:
                    q = q.filter(f)
                rows = q.order_by(RuleShadowDeferral.id).all()
            finally:
                session.close()
        except Exception as exc:  # noqa: BLE001 -- dead-letter read
            if strict:
                raise
            logger.warning("RuleShadowStore deferrals read failed: %s", exc)
            return pd.DataFrame(columns=DEFERRAL_COLUMNS)
        df = pd.DataFrame([tuple(r) for r in rows], columns=cols)
        for c in DEFERRAL_COLUMNS:
            if c not in df.columns:
                df[c] = None
        df = df[DEFERRAL_COLUMNS]
        for c in _DEFERRAL_TS_COLUMNS:
            df[c] = pd.to_datetime(df[c], utc=True, errors="coerce")
        return df

    def pending_deferrals(self, study_id: str, *, strict: bool = True) -> pd.DataFrame:
        """``pending`` deferrals of one study (indexed on ``(study_id, status)``),
        ordered by id; ``strict`` (default True) raises on a DB error."""
        return self.read_deferrals(study_id, DEFERRAL_PENDING, strict=strict)

    # -- sizing (S6) ------------------------------------------------------------
    @staticmethod
    def _sizing_values(sizing: Iterable[Mapping[str, Any]], *, created_at: Any) -> List[Dict[str, Any]]:
        """Validated column values of new sizing rows. Raises ``ValueError`` on
        an unusable one (never stored with a guessed key or weight)."""
        created = naive_utc(created_at)
        if created is None:
            raise ValueError("a sizing row needs created_at")
        rows: List[Dict[str, Any]] = []
        keys = set()
        for r in sizing:
            sid = _clip(r.get("study_id"), 64)
            sym = (_clip(r.get("symbol"), 32) or "").strip().upper()
            src = naive_utc(r.get("source_entry_ts"))
            decided = naive_utc(r.get("decided_at"))
            sess = str(r.get("session") or "")
            source = str(r.get("sizing_source") or "")
            w_a, w_b, probe = _finite(r.get("w_a")), _finite(r.get("w_b")), _finite(r.get("probe_setting"))
            if not (sid and sym and src is not None and decided is not None) \
                    or sess not in ("regular", "pre", "post") or source not in SIZING_SOURCES:
                raise ValueError("a sizing row needs study_id, symbol, source_entry_ts, decided_at, a "
                                 "regular/pre/post session and a known sizing_source")
            if w_a is None or w_a <= 0 or w_b is None or w_b < 0 or probe is None or probe <= 0:
                raise ValueError(f"sizing row {sid}/{sym}: w_a and probe_setting must be finite > 0, "
                                 f"w_b finite >= 0")
            key = (sid, sym, src)
            if key in keys:
                continue
            keys.add(key)
            floor = r.get("floor_on")
            dec_id = r.get("decision_id")
            try:
                dec_id = int(dec_id) if dec_id is not None and not isinstance(dec_id, bool) else None
            except (TypeError, ValueError):
                dec_id = None
            snap = _finite(r.get("snapshot_weight"))
            mult = _finite(r.get("atr_multiple_at_open"))
            rows.append(dict(
                study_id=sid, symbol=sym, source_entry_ts=src, decision_id=dec_id,
                decision_cycle_id=_clip(r.get("decision_cycle_id"), 64), decided_at=decided, session=sess,
                kelly_target=_finite(r.get("kelly_target")), sizing_source=source,
                regime_multiplier=_finite(r.get("regime_multiplier")), w_a=w_a, probe_setting=probe, w_b=w_b,
                w_b_reason=_clip(r.get("w_b_reason"), 48),
                floor_on=floor if isinstance(floor, bool) else None,
                snapshot_weight=snap, atr_multiple_at_open=mult if mult is not None and mult > 0 else None,
                sizing_path=_clip(r.get("sizing_path"), 48), created_at=created,
            ))
        return rows

    def open_legs_and_sizing(
        self,
        legs: Iterable[Mapping[str, Any]],
        sizing: Iterable[Mapping[str, Any]],
        *,
        opened_at: datetime,
        opened_cycle_id: Optional[str],
        arms: Sequence[str] = ("A", "B"),
    ) -> Dict[str, int]:
        """Insert-or-ignore the entries' ``legs`` (as :meth:`open_legs`) AND
        their sizing rows in ONE transaction, so a pair's legs never exist
        without its weights (or the reverse). Every sizing row must have a
        usable leg for each of ``arms`` with the same ``(study_id, symbol,
        source_entry_ts)`` in ``legs``, else ``ValueError`` and nothing is
        written. Idempotent. Returns ``{"legs": n, "sizing": m}`` inserted.
        Raises on a DB error."""
        self._ensure_table()
        rows = self._leg_values(legs, opened_at=opened_at, opened_cycle_id=opened_cycle_id)
        sz = self._sizing_values(sizing, created_at=opened_at)
        have = {(r["study_id"], r["symbol"], r["source_entry_ts"], r["arm"]) for r in rows}
        for r in sz:
            for arm in arms:
                if (r["study_id"], r["symbol"], r["source_entry_ts"], str(arm)) not in have:
                    raise ValueError(f"sizing row {r['study_id']}/{r['symbol']} has no usable arm {arm} leg")
        table = RuleShadowSizing.__table__
        with self.engine.begin() as conn:
            n_legs = self._insert_legs(conn, rows) if rows else 0
            n_sz = sum(self._insert_ignore(conn, table, r, _SIZING_KEY) for r in sz)
        return {"legs": int(n_legs), "sizing": int(n_sz)}

    def read_sizing(self, study_id: Optional[str] = None, *, strict: bool = True) -> pd.DataFrame:
        """Sizing rows (optionally one study), ordered by id, timestamps
        UTC-aware. Empty when the table does not exist yet. ``strict``
        (default True) raises on a DB error, so a reader can tell
        "unreadable" from "none yet"."""
        try:
            if not self._has_table(SIZING_TABLE_NAME):
                return pd.DataFrame(columns=SIZING_COLUMNS)
            session = self.Session()
            try:
                q = session.query(*[getattr(RuleShadowSizing, c) for c in SIZING_COLUMNS])
                if study_id is not None:
                    q = q.filter(RuleShadowSizing.study_id == str(study_id))
                rows = q.order_by(RuleShadowSizing.id).all()
            finally:
                session.close()
        except Exception as exc:  # noqa: BLE001 -- dead-letter read
            if strict:
                raise
            logger.warning("RuleShadowStore sizing read failed: %s", exc)
            return pd.DataFrame(columns=SIZING_COLUMNS)
        df = pd.DataFrame([tuple(r) for r in rows], columns=SIZING_COLUMNS)
        for c in _SIZING_TS_COLUMNS:
            df[c] = pd.to_datetime(df[c], utc=True, errors="coerce")
        return df

    def legs_for_entries(self, study_id: str, arm: str, entries: Iterable[Any], *,
                         strict: bool = True) -> pd.DataFrame:
        """Legs of one study arm keyed on the given ``(symbol, source_entry_ts)``
        entries, whatever their status (a deferral's arm A leg, which may have
        closed long before). One query on the symbols, then the exact keys.
        Same frame shape as :meth:`read_frame`."""
        want = set()
        for sym, ts in entries:
            t = naive_utc(ts)
            if t is not None and str(sym).strip():
                want.add((str(sym).strip().upper(), t))
        if not want:
            return pd.DataFrame(columns=FRAME_COLUMNS)
        df = self._query_frame([RuleShadowLeg.study_id == str(study_id), RuleShadowLeg.arm == str(arm),
                                RuleShadowLeg.symbol.in_(sorted({s for s, _ in want}))], strict=strict)
        if df.empty:
            return df
        naive = df["source_entry_ts"].dt.tz_localize(None)
        keep = [(str(s).upper(), t.to_pydatetime() if pd.notna(t) else None) in want
                for s, t in zip(df["symbol"], naive)]
        return df[keep]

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
