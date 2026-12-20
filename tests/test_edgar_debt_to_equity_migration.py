"""One-time migration: EDGAR ``fundamentals_history.debt_to_equity`` x100 -> plain ratio.

``data/edgar_fundamentals.py::compute_pit_ratios`` stored ``(debt/equity)*100``
(150.0) while the live writer ``_raw_to_typed_fundamentals`` stores the plain
ratio (1.5). ``HistoricalStore._ensure_tables`` now runs
``_migrate_edgar_debt_to_equity_to_ratio`` once per DB file (marker row in
``data_migrations``), dividing the existing ``source='edgar'`` rows by 100.
"""

import json
import math
import sqlite3
from contextlib import closing

import data.historical_store as _hs
from data.historical_store import HistoricalStore, _EDGAR_DE_RATIO_MIGRATION


def _rows(db):
    with closing(sqlite3.connect(db)) as conn, conn:
        return {
            (sym, as_of, src): (de, raw)
            for sym, as_of, src, de, raw in conn.execute(
                "SELECT symbol, as_of, source, debt_to_equity, raw_json FROM fundamentals_history"
            )
        }


def _marker_count(db):
    with closing(sqlite3.connect(db)) as conn, conn:
        return conn.execute(
            "SELECT COUNT(*) FROM data_migrations WHERE name = ?", (_EDGAR_DE_RATIO_MIGRATION,)
        ).fetchone()[0]


def _legacy_db(tmp_path):
    """A DB as an older build left it: EDGAR rows at x100, no marker."""
    db = str(tmp_path / "legacy.db")
    store = HistoricalStore(db_path=db)
    nan = float("nan")
    # 1500 debt / 1000 equity, written the old way: 150.0.
    store.upsert_fundamentals_pit(
        "AAA", {"debt_to_equity": 150.0, "pe_ratio": 20.0},
        {"debt_to_equity": 150.0, "pe_ratio": 20.0, "current_ratio": 1.5},
        report_date="2025-02-15", source="edgar",
    )
    # Missing debt fact: NULL column and NaN in the JSON blob stay untouched.
    store.upsert_fundamentals_pit(
        "BBB", {"debt_to_equity": nan}, {"debt_to_equity": nan},
        report_date="2025-02-15", source="edgar",
    )
    # A non-EDGAR row already on the plain-ratio scale must not be divided.
    store.upsert_fundamentals_pit(
        "CCC", {"debt_to_equity": 1.5}, {"debt_to_equity": 1.5},
        report_date="2025-02-15", source="yahoo_computed",
    )
    # The fresh DB above already recorded the migration (0 rows); drop the
    # marker so the next construction sees a pre-migration DB.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM data_migrations")
    # The schema step runs once per process per DB file; the next
    # construction stands for the next process start, so forget this one.
    _hs.reset_schema_ensure_cache()
    return db


def test_fresh_db_records_the_marker_once(tmp_path):
    db = str(tmp_path / "fresh.db")
    HistoricalStore(db_path=db)
    HistoricalStore(db_path=db)
    assert _marker_count(db) == 1


def test_legacy_edgar_rows_divided_by_100_and_others_untouched(tmp_path):
    db = _legacy_db(tmp_path)
    assert _rows(db)[("AAA", "2025-02-15", "edgar")][0] == 150.0

    HistoricalStore(db_path=db)

    rows = _rows(db)
    de, raw = rows[("AAA", "2025-02-15", "edgar")]
    assert de == 1.5                                   # 150.0 / 100
    blob = json.loads(raw)
    assert blob["debt_to_equity"] == 1.5
    assert blob["pe_ratio"] == 20.0 and blob["current_ratio"] == 1.5   # other keys untouched

    de_b, raw_b = rows[("BBB", "2025-02-15", "edgar")]
    assert de_b is None
    assert math.isnan(json.loads(raw_b)["debt_to_equity"])

    assert rows[("CCC", "2025-02-15", "yahoo_computed")][0] == 1.5
    assert _marker_count(db) == 1


def test_running_twice_never_divides_twice(tmp_path):
    db = _legacy_db(tmp_path)
    HistoricalStore(db_path=db)
    HistoricalStore(db_path=db)
    store = HistoricalStore(db_path=db)
    # And calling the step directly again on an open connection is a no-op too.
    conn = sqlite3.connect(db)
    try:
        store._migrate_edgar_debt_to_equity_to_ratio(conn)
        store._migrate_edgar_debt_to_equity_to_ratio(conn)
    finally:
        conn.close()
    assert _rows(db)[("AAA", "2025-02-15", "edgar")][0] == 1.5
    assert _marker_count(db) == 1


class _FailingUpdateConn:
    """Delegates to a real sqlite3 connection but fails the bulk UPDATE."""

    def __init__(self, conn):
        self._conn = conn

    def executemany(self, *a, **k):
        raise sqlite3.OperationalError("injected failure")

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_failure_rolls_back_marker_and_rows_then_retries(tmp_path):
    db = _legacy_db(tmp_path)
    store = HistoricalStore.__new__(HistoricalStore)   # migration method only
    raw = sqlite3.connect(db)
    try:
        store._migrate_edgar_debt_to_equity_to_ratio(_FailingUpdateConn(raw))  # never raises
    finally:
        raw.close()
    assert _marker_count(db) == 0
    assert _rows(db)[("AAA", "2025-02-15", "edgar")][0] == 150.0
    # The next startup retries and succeeds.
    _hs.reset_schema_ensure_cache()
    HistoricalStore(db_path=db)
    assert _rows(db)[("AAA", "2025-02-15", "edgar")][0] == 1.5
    assert _marker_count(db) == 1
