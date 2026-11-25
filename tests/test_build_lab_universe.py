"""Tests for scripts/build_lab_universe.py (paper lab phase 0 universe builder)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

from scripts import build_lab_universe as blu

_DDL = """
CREATE TABLE price_bars (
    symbol     TEXT    NOT NULL,
    date       TEXT    NOT NULL,
    open       REAL,
    high       REAL,
    low        REAL,
    close      REAL,
    adj_close  REAL,
    volume     INTEGER,
    source     TEXT    NOT NULL,
    fetched_at TEXT    NOT NULL,
    PRIMARY KEY (symbol, date)
)
"""


def _make_db(path: Path, rows: list[tuple[str, str, float, int]]) -> Path:
    conn = sqlite3.connect(path)
    conn.execute(_DDL)
    conn.executemany(
        "INSERT INTO price_bars (symbol, date, open, high, low, close, adj_close, volume, source, fetched_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'test', '2026-01-01T00:00:00Z')",
        [(s, d, c, c, c, c, c, v) for s, d, c, v in rows],
    )
    conn.commit()
    conn.close()
    return path


def _days(n: int, end: str = "2026-12-31") -> list[str]:
    return [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end=end, periods=n)]


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    days = _days(10)
    rows: list[tuple[str, str, float, int]] = []
    for d in days:
        rows.append(("SPY", d, 600.0, 50_000_000))       # calendar + excluded ETF
        rows.append(("AAA", d, 100.0, 1_000_000))        # $100M a day
        rows.append(("BBB", d, 50.0, 1_000_000))         # $50M a day
        rows.append(("CCC", d, 20.0, 1_000_000))         # $20M a day
        rows.append(("PENNY", d, 2.0, 100_000_000))      # $200M but under $5
    for d in days[:5]:                                   # only half the window
        rows.append(("THIN", d, 100.0, 10_000_000))
    rows.append(("AAA", "2027-01-04", 100.0, 1))         # after as-of: must be ignored
    rows.append(("ZZZ", "2027-01-04", 900.0, 99_000_000))
    return _make_db(tmp_path / "bars.db", rows)


def _rule(size: int = 2) -> blu.UniverseRule:
    return blu.UniverseRule(size=size, window=10, min_coverage=0.9, min_price=5.0)


def test_ranks_by_median_dollar_volume_and_applies_filters(db: Path) -> None:
    with blu.connect_readonly(db) as conn:
        result = blu.build_universe(conn, "2026-12-31", _rule(size=3), exclusions={"SPY"})
    assert result.symbols == ["AAA", "BBB", "CCC"]
    assert result.median_dollar_volume == [100_000_000.0, 50_000_000.0, 20_000_000.0]
    assert result.sessions == 10
    assert result.dropped_excluded == 1   # SPY
    assert result.dropped_coverage == 1   # THIN
    assert result.dropped_price == 1      # PENNY
    assert result.short_by == 0


def test_point_in_time_ignores_bars_after_as_of(db: Path) -> None:
    with blu.connect_readonly(db) as conn:
        result = blu.build_universe(conn, "2026-12-31", _rule(size=10), exclusions={"SPY"})
    assert "ZZZ" not in result.symbols
    assert result.window_end == "2026-12-31"
    assert result.short_by == 10 - len(result.symbols)


def test_size_cap_and_deterministic_tie_break(tmp_path: Path) -> None:
    rows = []
    for d in _days(5):
        rows.append(("SPY", d, 600.0, 1))
        rows.append(("BETA", d, 10.0, 1_000))
        rows.append(("ALFA", d, 10.0, 1_000))
    db = _make_db(tmp_path / "tie.db", rows)
    rule = blu.UniverseRule(size=1, window=5, min_coverage=1.0, min_price=5.0)
    with blu.connect_readonly(db) as conn:
        result = blu.build_universe(conn, "2026-12-31", rule, exclusions={"SPY"})
    assert result.symbols == ["ALFA"]


def test_no_calendar_bars_raises(db: Path) -> None:
    with blu.connect_readonly(db) as conn:
        with pytest.raises(ValueError):
            blu.build_universe(conn, "1999-01-01", _rule())


def test_connection_is_read_only(db: Path) -> None:
    conn = blu.connect_readonly(db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM price_bars")
    finally:
        conn.close()


def test_missing_db_is_an_error_not_a_new_file(tmp_path: Path) -> None:
    missing = tmp_path / "nope.db"
    with pytest.raises(FileNotFoundError):
        blu.connect_readonly(missing)
    assert not missing.exists()


def test_read_exclusions_strips_comments_and_hashes(tmp_path: Path) -> None:
    path = tmp_path / "ex.txt"
    path.write_text("# header\nspy  # the index\n\nQQQ\n", encoding="utf-8")
    symbols, sha = blu.read_exclusions(path)
    assert symbols == {"SPY", "QQQ"}
    assert sha is not None and len(sha) == 64
    assert blu.read_exclusions(tmp_path / "absent.txt") == (set(), None)


def test_default_exclude_file_lists_l4_etfs() -> None:
    symbols, _ = blu.read_exclusions(blu.DEFAULT_EXCLUDE_FILE)
    assert {"SPY", "EFA", "EEM", "IEF", "TLT", "TIP", "GLD", "DBC", "VNQ", "BIL"} <= symbols
    assert {"SDIV", "DIV", "SRET"} <= symbols


def test_main_dry_run_writes_nothing(db: Path, tmp_path: Path, capsys) -> None:
    before = sorted(p.name for p in tmp_path.iterdir())
    code = blu.main([
        "--db", str(db), "--as-of", "2026-12-31", "--size", "3", "--window", "10",
        "--exclude-file", str(tmp_path / "none.txt"),
    ])
    out = capsys.readouterr()
    assert code == 0
    assert "Dry run" in out.err
    assert sorted(p.name for p in tmp_path.iterdir()) == before


def test_main_write_snapshot_and_refuse_overwrite(db: Path, tmp_path: Path) -> None:
    ex = tmp_path / "ex.txt"
    ex.write_text("SPY\n", encoding="utf-8")
    snap = tmp_path / "out" / "lab_universe.json"
    args = [
        "--db", str(db), "--as-of", "2026-12-31", "--size", "5", "--window", "10",
        "--exclude-file", str(ex), "--write", str(snap),
    ]
    assert blu.main(args) == 2  # only 3 names qualify for 5 slots
    payload = json.loads(snap.read_text(encoding="utf-8"))
    assert payload["symbols"] == ["AAA", "BBB", "CCC"]
    assert payload["short_by"] == 2
    assert payload["rule"]["rule_version"] == blu.RULE_VERSION
    assert len(payload["symbols_sha256"]) == 64
    assert payload["excluded_list_sha256"] is not None

    original = snap.read_text(encoding="utf-8")
    assert blu.main(args) == 1          # refuses to replace
    assert snap.read_text(encoding="utf-8") == original
    assert blu.main(args + ["--force"]) == 2


def test_main_rejects_bad_arguments(db: Path) -> None:
    assert blu.main(["--db", str(db), "--min-coverage", "0"]) == 1
    assert blu.main(["--db", str(db), "--size", "0"]) == 1


def test_main_missing_db_returns_error(tmp_path: Path) -> None:
    assert blu.main(["--db", str(tmp_path / "missing.db")]) == 1


def test_select_universe_on_a_frame_matches_the_db_path(db: Path) -> None:
    with blu.connect_readonly(db) as conn:
        from_db = blu.build_universe(conn, "2026-12-31", _rule(size=3), exclusions={"SPY"})
        frame = pd.read_sql("SELECT symbol, date AS day, close, volume FROM price_bars", conn)
    sessions = _days(10)
    from_frame = blu.select_universe(frame, sessions, "2026-12-31", _rule(size=3), exclusions={"SPY"})
    assert from_frame.symbols == from_db.symbols
    assert from_frame.median_dollar_volume == from_db.median_dollar_volume


def test_select_universe_needs_sessions() -> None:
    with pytest.raises(ValueError):
        blu.select_universe(pd.DataFrame(columns=["symbol", "day", "close", "volume"]), [], "2026-12-31")


def test_timestamped_dates_count_on_their_day(tmp_path: Path) -> None:
    rows = []
    for d in _days(3):
        rows.append(("SPY", f"{d} 00:00:00", 600.0, 1))
        rows.append(("AAA", f"{d} 00:00:00", 10.0, 1_000))
    db = _make_db(tmp_path / "ts.db", rows)
    rule = blu.UniverseRule(size=5, window=3, min_coverage=1.0, min_price=5.0)
    with blu.connect_readonly(db) as conn:
        result = blu.build_universe(conn, "2026-12-31", rule, exclusions={"SPY"})
    assert result.window_end == "2026-12-31"
    assert result.symbols == ["AAA"]
