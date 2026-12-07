"""``.claude/skills/fmp-usage-measure/scripts/cycle_usage.py``: the round-trip
section reads the ledger's ``elapsed_ms`` (2026-12-07) and never turns an
unmeasured row into 0 ms."""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "fmp-usage-measure" / "scripts" / "cycle_usage.py"


@pytest.fixture(scope="module")
def cu():
    spec = importlib.util.spec_from_file_location("cycle_usage_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ledger(with_column: bool) -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    extra = ", elapsed_ms REAL" if with_column else ""
    con.execute(f"CREATE TABLE requests (ts REAL, path TEXT, bytes INTEGER, symbol TEXT, caller TEXT{extra})")
    return con


def test_percentiles_over_measured_rows_only(cu):
    con = _ledger(True)
    rows = [(10.0 + i, "quote", 400, "A", "c", float(ms)) for i, ms in enumerate(range(100, 1100, 100))]
    rows.append((30.0, "quote", 400, "A", "c", None))          # written before the column: unmeasured
    con.executemany("INSERT INTO requests VALUES (?,?,?,?,?,?)", rows)
    (rows_n, n, p50, p90, mx), = cu._latency(con, 0, 100, ["quote"]).values()
    assert (rows_n, n, mx) == (11, 10, 1000.0)
    assert p50 in (500.0, 600.0) and p90 == 900.0


def test_a_ledger_without_the_column_reads_unmeasured_not_zero(cu):
    con = _ledger(False)
    con.execute("INSERT INTO requests VALUES (1.0, 'quote', 400, 'A', 'c')")
    assert cu._latency(con, 0, 100, ["quote"]) == {"quote": (1, 0, None, None, None)}


def test_an_endpoint_with_only_null_rows_reads_unmeasured(cu):
    con = _ledger(True)
    con.execute("INSERT INTO requests VALUES (1.0, 'profile', 400, 'A', 'c', NULL)")
    assert cu._latency(con, 0, 100, ["profile"])["profile"][1:] == (0, None, None, None)
