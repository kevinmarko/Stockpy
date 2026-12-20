"""Daily records of the paper-lab sleeves, in the lab ledger's own database.

Phase 2 of the paper lab (plan ``.claude/lab_sleeves_c1_implementation_plan.md``
section 4.2). Two append-only tables, one row per (sleeve, session), written
once by the nightly builder (``scripts/lab_sleeve_build.py``), plus the two
tables the safety stops (``execution/lab_safety_stops.py``, C1 PR 2) keep here
(``lab_sleeve_pauses``, ``lab_stop_evaluations``; see that module):

* ``lab_sleeve_marks``: each trading sleeve's live NAV at the session's
  official (as-traded) close, from its lab-ledger positions. The safety stops
  (PR 2) and C2's reads read it.
* ``lab_replay_days``: the replay twin's net daily return: the backtest's own
  ``simulate_book`` run over the sleeve's frozen target books, at closes, net
  of ``TieredCostModel`` costs ("what the backtest would have held and
  earned", ``docs/experiments/lab_README.md`` evidence source (d)).

Storage: the paper-lab database only (``paper_lab_ledger.open_lab_store()``,
resolved through ``db_config.resolve_paper_lab_database_url``), on this
module's OWN SQLAlchemy ``MetaData`` like ``paper_lab_cash_changes``, so
``create_all`` on the main paper Base never creates these tables in the main
database. A row is never updated or deleted: a session already recorded is
skipped (insert-if-absent), and a missing session stays missing (never
back-filled with a guess, CONSTRAINT #4). The one exception is a pause row's
``unpaused_*`` fields, filled once by the operator's un-pause.

Every function returns an honest count or ``None`` (logged) instead of raising
(CONSTRAINT #6). Paper only: no order, no real money.
"""
from __future__ import annotations

import logging
import math
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

logger = logging.getLogger("lab_sleeve_store")

MARKS_TABLE = "lab_sleeve_marks"
REPLAY_TABLE = "lab_replay_days"
PAUSES_TABLE = "lab_sleeve_pauses"
EVALUATIONS_TABLE = "lab_stop_evaluations"

_TABLES: Dict[str, Any] = {}
_TABLES_LOCK = threading.Lock()


def _tables():
    """The marks and replay tables (see :func:`table` for every table)."""
    return table("marks"), table("replay")


def table(key: str) -> Any:
    """One of ``marks``, ``replay``, ``pauses``, ``evaluations``, all on this
    module's own metadata (built once, under a lock; the Table objects are
    immutable schema descriptions, so sharing them across threads is safe)."""
    with _TABLES_LOCK:
        if not _TABLES:
            _TABLES.update(_build_tables())
        return _TABLES[key]


def _build_tables() -> Dict[str, Any]:
    from sqlalchemy import (Boolean, Column, DateTime, Float, Integer, MetaData, String, Table, Text,
                            UniqueConstraint)

    md = MetaData()
    marks = Table(
        MARKS_TABLE, md,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("sleeve_id", String(50), nullable=False),
        Column("session_date", String(10), nullable=False),
        Column("nav", Float, nullable=False),
        Column("market_value", Float, nullable=False),
        Column("cash", Float, nullable=False),
        Column("realized_pnl", Float, nullable=False),
        Column("income_pnl", Float, nullable=False),
        Column("n_positions", Integer, nullable=False),
        Column("source", String(60), nullable=False),
        Column("recorded_at", DateTime, nullable=False),
        UniqueConstraint("sleeve_id", "session_date", name="uq_lab_sleeve_marks_day"),
    )
    replay = Table(
        REPLAY_TABLE, md,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("sleeve_id", String(50), nullable=False),
        Column("session_date", String(10), nullable=False),
        Column("net_return", Float, nullable=False),
        Column("gross_return", Float, nullable=True),
        Column("cost", Float, nullable=True),
        Column("exposure", Float, nullable=True),
        Column("n_names", Integer, nullable=True),
        Column("recorded_at", DateTime, nullable=False),
        UniqueConstraint("sleeve_id", "session_date", name="uq_lab_replay_days_day"),
    )
    # One row per pause event; a row is never deleted. Only the unpaused_* fields
    # are ever filled in afterwards, by the operator's un-pause.
    pauses = Table(
        PAUSES_TABLE, md,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("sleeve_id", String(50), nullable=False),
        Column("stop", String(40), nullable=False),
        Column("session_date", String(10), nullable=False),
        Column("value", Float, nullable=True),
        Column("threshold", Float, nullable=False),
        Column("window_start", String(10), nullable=True),
        Column("window_end", String(10), nullable=True),
        Column("evidence", Text, nullable=False),
        Column("paused_at", DateTime, nullable=False),
        Column("unpaused_at", DateTime, nullable=True),
        Column("unpaused_by", String(100), nullable=True),
        Column("unpause_reason", Text, nullable=True),
    )
    # Append-only log of the nightly stop evaluations (what PR 3's step reads
    # to know the stops were checked for the last finished session).
    evaluations = Table(
        EVALUATIONS_TABLE, md,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("sleeve_id", String(50), nullable=False),
        Column("session_date", String(10), nullable=False),
        Column("current", Boolean, nullable=False),
        Column("paused", Boolean, nullable=False),
        Column("results", Text, nullable=False),
        Column("evaluated_at", DateTime, nullable=False),
    )
    return {"marks": marks, "replay": replay, "pauses": pauses, "evaluations": evaluations}


def ensure_tables(engine: Any) -> None:
    marks, _replay = _tables()
    marks.metadata.create_all(engine)


def _finite(x: Any) -> bool:
    try:
        return math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


def _insert_absent(table_key: str, rows: Sequence[Mapping[str, Any]], required: Iterable[str],
                   store: Any = None) -> Optional[int]:
    """Insert the rows whose (sleeve_id, session_date) is not recorded yet.
    Returns the number inserted, or None when the lab ledger is unavailable or
    the write failed (logged)."""
    from execution import lab_sleeve_ids
    from execution import paper_lab_ledger

    rows = list(rows)
    if not rows:
        return 0
    for r in rows:
        if not lab_sleeve_ids.is_lab_strategy(r.get("sleeve_id")):
            raise ValueError(f"not a lab sleeve id: {r.get('sleeve_id')!r}")
        for k in required:
            if not _finite(r.get(k)):
                raise ValueError(f"{table_key} row for {r.get('sleeve_id')} {r.get('session_date')}: "
                                 f"{k} is not a finite number ({r.get(k)!r})")
    own = store is None
    store = store or paper_lab_ledger.open_lab_store()
    if store is None:
        return None
    try:
        from sqlalchemy import select

        marks, replay = _tables()
        table = marks if table_key == "marks" else replay
        ensure_tables(store.engine)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with store.engine.begin() as conn:
            ids = sorted({str(r["sleeve_id"]) for r in rows})
            have = {(str(a), str(b)) for a, b in conn.execute(
                select(table.c.sleeve_id, table.c.session_date).where(table.c.sleeve_id.in_(ids)))}
            new = []
            for r in rows:
                key = (str(r["sleeve_id"]), str(r["session_date"]))
                if key in have:
                    continue
                have.add(key)
                new.append({**{c: r.get(c) for c in table.c.keys() if c not in ("id", "recorded_at")},
                            "recorded_at": now})
            if new:
                conn.execute(table.insert(), new)
        return len(new)
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("lab sleeve store: %s write failed: %s: %s", table_key, type(exc).__name__, exc)
        return None
    finally:
        if own:
            try:
                store.release()
            except Exception as exc:  # noqa: BLE001
                logger.debug("lab sleeve store: release failed: %s", exc)


def insert_marks(rows: Sequence[Mapping[str, Any]], *, store: Any = None) -> Optional[int]:
    """Rows: sleeve_id, session_date (ISO), nav, market_value, cash,
    realized_pnl, income_pnl, n_positions, source."""
    return _insert_absent("marks", rows, ("nav", "market_value", "cash", "realized_pnl", "income_pnl"),
                          store)


def insert_replay_days(rows: Sequence[Mapping[str, Any]], *, store: Any = None) -> Optional[int]:
    """Rows: sleeve_id, session_date (ISO), net_return, gross_return, cost,
    exposure, n_names."""
    return _insert_absent("replay", rows, ("net_return",), store)


def _read(table_key: str, sleeve_ids: Iterable[str], store: Any = None) -> List[Dict[str, Any]]:
    from execution import paper_lab_ledger

    own = store is None
    store = store or paper_lab_ledger.open_lab_store(readonly=True)
    if store is None:
        return []
    try:
        from sqlalchemy import inspect, select

        marks, replay = _tables()
        table = marks if table_key == "marks" else replay
        if not inspect(store.engine).has_table(table.name):
            return []
        ids = [str(s) for s in sleeve_ids]
        with store.engine.connect() as conn:
            rows = conn.execute(select(table).where(table.c.sleeve_id.in_(ids))
                                .order_by(table.c.sleeve_id, table.c.session_date)).mappings().all()
        return [{k: v for k, v in dict(r).items() if k != "id"} for r in rows]
    except Exception as exc:  # noqa: BLE001
        logger.warning("lab sleeve store: %s read failed: %s", table_key, exc)
        return []
    finally:
        if own:
            try:
                store.release()
            except Exception as exc:  # noqa: BLE001
                logger.debug("lab sleeve store: release failed: %s", exc)


def read_marks(sleeve_ids: Iterable[str], *, store: Any = None) -> List[Dict[str, Any]]:
    return _read("marks", sleeve_ids, store)


def read_replay_days(sleeve_ids: Iterable[str], *, store: Any = None) -> List[Dict[str, Any]]:
    return _read("replay", sleeve_ids, store)


def latest_marks_total(*, store: Any = None) -> Optional[Dict[str, Any]]:
    """The most recent stored session's marks, pooled over every sleeve marked
    that session: ``{"as_of", "n_sleeves", "nav_total", "prev_as_of", "n_sleeves_prev"}``
    (the previous stored session and how many sleeves it marked, or None); None when there is no
    stored mark (no table, no rows, or the ledger is unreadable), never zeros.

    Quote-free (a plain table read) and deliberately pooled: the total mixes
    treatments and controls, and no per-sleeve NAV leaves this function, so it
    cannot be turned into a treatment-versus-control difference (the lab's
    no-peeking rule, ``docs/experiments/lab_README.md``)."""
    from execution import paper_lab_ledger

    own = store is None
    store = store or paper_lab_ledger.open_lab_store(readonly=True)
    if store is None:
        return None
    try:
        from sqlalchemy import func, inspect, select

        marks, _replay = _tables()
        if not inspect(store.engine).has_table(marks.name):
            return None
        with store.engine.connect() as conn:
            as_of = conn.execute(select(func.max(marks.c.session_date))).scalar()
            if as_of is None:
                return None
            navs = [r[0] for r in conn.execute(
                select(marks.c.nav).where(marks.c.session_date == as_of))]
            # The session before, for a count only: a latest session that marked
            # fewer sleeves is a partial total, not a drawdown (batch review 30 br001).
            prev_as_of = conn.execute(select(func.max(marks.c.session_date))
                                      .where(marks.c.session_date < as_of)).scalar()
            n_prev = (None if prev_as_of is None else int(conn.execute(
                select(func.count()).select_from(marks).where(marks.c.session_date == prev_as_of)).scalar()))
        if not navs or not all(_finite(n) for n in navs):
            return None  # an unreadable NAV makes the total unknown, not smaller
        return {"as_of": str(as_of), "n_sleeves": len(navs), "nav_total": float(sum(float(n) for n in navs)),
                "prev_as_of": None if prev_as_of is None else str(prev_as_of), "n_sleeves_prev": n_prev}
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("lab sleeve store: latest marks read failed: %s: %s", type(exc).__name__, exc)
        return None
    finally:
        if own:
            try:
                store.release()
            except Exception as exc:  # noqa: BLE001
                logger.debug("lab sleeve store: release failed: %s", exc)
