"""Tests for scripts/cleanup_pit_fundamentals_noise.py (sw268, 2026-11).

The corrected report-date set is built only over filed dates >= ``--since``,
so a stored EDGAR row older than ``--since`` can never appear in it. Before the
fix the stored-date read had no lower bound, so every such row was flagged as
"stale" and ``--apply`` deleted genuine pre-``since`` history (e.g. after a
backfill run with an earlier ``--since``). These tests pin that a pre-since
row is never flagged or deleted, while real noise inside the window still is.
No network: the SEC calls are monkeypatched.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from scripts import cleanup_pit_fundamentals_noise as cleanup


def _make_db(path: Path, dates: list[str], symbol: str = "JPM") -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE fundamentals_history ("
            "symbol TEXT, source TEXT, report_date TEXT, pe REAL)"
        )
        conn.executemany(
            "INSERT INTO fundamentals_history (symbol, source, report_date, pe) VALUES (?, 'edgar', ?, 1.0)",
            [(symbol, d) for d in dates],
        )
        conn.commit()
    finally:
        conn.close()


def _stored(path: Path) -> list[str]:
    conn = sqlite3.connect(str(path))
    try:
        return [r[0] for r in conn.execute(
            "SELECT report_date FROM fundamentals_history ORDER BY report_date"
        ).fetchall()]
    finally:
        conn.close()


@pytest.fixture()
def fake_sec(monkeypatch):
    # Genuine us-gaap filings at 2012, 2016 and 2020; the 2018 date in the DB
    # below is the ffd-style noise row.
    facts = {
        "facts": {
            "us-gaap": {
                "EPS": {"units": {"USD": [
                    {"filed": "2012-02-15"},
                    {"filed": "2016-02-15"},
                    {"filed": "2020-02-15"},
                ]}},
            },
        },
    }
    monkeypatch.setattr(cleanup.edgar_fundamentals, "get_cik", lambda sym: "0000019617")
    monkeypatch.setattr(cleanup.edgar_fundamentals, "fetch_companyfacts", lambda cik: facts)
    return facts


def test_pre_since_rows_are_never_flagged(tmp_path, fake_sec):
    db = tmp_path / "quant_platform.db"
    _make_db(db, ["2012-02-15", "2016-02-15", "2018-06-01", "2020-02-15"])

    plan = cleanup.build_plan("JPM", db, since="2015-01-01")

    assert "2012-02-15" not in plan.stale_dates
    assert plan.stale_dates == ["2018-06-01"]
    assert plan.action == "dirty"


def test_apply_deletes_only_in_window_noise(tmp_path, fake_sec):
    db = tmp_path / "quant_platform.db"
    _make_db(db, ["2010-05-01", "2012-02-15", "2016-02-15", "2018-06-01", "2020-02-15"])

    plan = cleanup.build_plan("JPM", db, since="2015-01-01")
    cleanup.apply_plan(plan, db)

    # The two pre-since rows (one with no matching in-window fact at all)
    # survive; only the in-window noise row is gone.
    assert _stored(db) == ["2010-05-01", "2012-02-15", "2016-02-15", "2020-02-15"]
    assert plan.deleted == 1


def test_clean_when_only_pre_since_rows_differ(tmp_path, fake_sec):
    db = tmp_path / "quant_platform.db"
    _make_db(db, ["2009-01-01", "2016-02-15", "2020-02-15"])

    plan = cleanup.build_plan("JPM", db, since="2015-01-01")

    assert plan.action == "clean"
    assert plan.stale_dates == []
