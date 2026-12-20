"""
tests/test_reset_price_bars_scale_check_after_fmp_outage.py -- the PR 1b
one-shot repair (plan revision 3a, B1;
docs/known_issues/price_bars_unmarked_fallback_frames_2026_12.md).

The script deletes ``price_bars_scale_check`` rows (never ``price_bars`` rows)
for symbols with a bar fetched at/after the outage start, dry run by default,
printing the symbol count and the cost estimate first. Temp SQLite DB per test;
the store's clock seam is pinned; fully offline.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pandas as pd
import pytest

import data.historical_store as hs
from data.historical_store import HistoricalStore
from scripts import reset_price_bars_scale_check_after_fmp_outage as script


def _pin(monkeypatch, iso_utc: str) -> None:
    moment = datetime.fromisoformat(iso_utc).astimezone(hs._SENTIMENT_ET)
    monkeypatch.setattr(hs, "_now_et", lambda: moment)


def _bars(end: str, n: int = 5) -> pd.DataFrame:
    idx = pd.bdate_range(end=end, periods=n)
    close = [10.0 + i for i in range(n)]
    return pd.DataFrame(
        {"Open": close, "High": close, "Low": close, "Close": close, "Volume": [100] * n},
        index=idx,
    )


def _write(store, monkeypatch, symbol: str, source: str, fetched_utc: str, *, checked: bool = True) -> None:
    """Store *symbol*'s bars as if fetched at *fetched_utc* (and record the
    scale check then, as the store does after a whole-span write)."""
    _pin(monkeypatch, fetched_utc)
    store._upsert_bars(symbol, _bars("2026-11-27"), source=source)
    if checked:
        store._record_scale_check(symbol)


def _dump(db: str, table: str) -> list:
    with closing(sqlite3.connect(db)) as conn, conn:
        return conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()  # nosec B608 - fixed table names


def _checked(db: str) -> set:
    with closing(sqlite3.connect(db)) as conn, conn:
        return {r[0] for r in conn.execute("SELECT symbol FROM price_bars_scale_check")}


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    db = str(tmp_path / "bars.db")
    store = HistoricalStore(db_path=db)
    _write(store, monkeypatch, "OLD", "fmp", "2026-11-28T21:00:00+00:00")       # before the outage
    _write(store, monkeypatch, "VABK", "yfinance", "2026-11-30T20:15:00+00:00")  # outage fallback write
    _write(store, monkeypatch, "GWW", "fmp", "2026-12-01T21:30:00+00:00")       # after, FMP back
    _write(store, monkeypatch, "NEW", "yfinance", "2026-11-30T19:30:00+00:00", checked=False)
    _pin(monkeypatch, "2026-12-01T22:00:00+00:00")
    return db, store


def _run(store, **kw):
    lines: list = []
    kw.setdefault("since", script.parse_since(script.DEFAULT_OUTAGE_START_UTC))
    kw.setdefault("apply", False)
    code = script.run(store, out=lines.append, **kw)
    return code, "\n".join(lines)


def test_default_outage_start_is_the_plans():
    assert script.parse_since(script.DEFAULT_OUTAGE_START_UTC) == datetime(2026, 11, 30, 12, 45, tzinfo=timezone.utc)


def test_dry_run_is_the_default_and_deletes_nothing(seeded):
    db, store = seeded
    bars_before, checks_before = _dump(db, "price_bars"), _dump(db, "price_bars_scale_check")
    code, text = _run(store)
    assert code == 0
    assert "Symbols with price_bars rows fetched at/after it: 3" in text
    assert "with a price_bars_scale_check row to delete: 2" in text
    assert "GWW, VABK" in text and "OLD" not in text
    assert "Estimated one-time deep-check cost" in text and "500 MB/day" in text
    assert "DRY RUN" in text
    assert _dump(db, "price_bars") == bars_before
    assert _dump(db, "price_bars_scale_check") == checks_before


def test_main_without_apply_is_a_dry_run(seeded, capsys):
    db, _ = seeded
    assert script.main(["--db", db]) == 0
    assert "DRY RUN" in capsys.readouterr().out
    assert _checked(db) == {"OLD", "VABK", "GWW"}


def test_apply_deletes_scale_check_rows_only_never_bars(seeded):
    db, store = seeded
    bars_before = _dump(db, "price_bars")
    code, text = _run(store, apply=True)
    assert code == 0
    assert "Deleted 2 price_bars_scale_check row(s); price_bars untouched" in text
    assert _checked(db) == {"OLD"}
    assert _dump(db, "price_bars") == bars_before
    # The store will deep-check them on their next write-mode top-up.
    assert store._scale_checked("VABK") is False
    assert store._scale_checked("GWW") is False
    assert store._scale_checked("OLD") is True


def test_fallback_only_narrows_to_non_fmp_writes(seeded):
    db, store = seeded
    code, text = _run(store, apply=True, fallback_only=True)
    assert code == 0
    assert _checked(db) == {"OLD", "GWW"}
    assert "Deleted 1 price_bars_scale_check row(s)" in text


def test_since_is_compared_as_an_instant_whatever_the_stored_offset(tmp_path, monkeypatch):
    db = str(tmp_path / "bars.db")
    store = HistoricalStore(db_path=db)
    for sym in ("AFTER", "BEFORE", "NAIVE", "JUNK"):
        _write(store, monkeypatch, sym, "yfinance", "2026-11-28T21:00:00+00:00")
    with closing(sqlite3.connect(db)) as conn, conn:
        for sym, fetched in (
            ("AFTER", "2026-11-30T14:30:00-05:00"),   # 19:30Z
            ("BEFORE", "2026-11-30T13:59:00-05:00"),  # 18:59Z
            ("NAIVE", "2026-11-30T19:00:00"),         # read as UTC, at the start
            ("JUNK", "2026-12-01 not a time"),
        ):
            conn.execute("UPDATE price_bars SET fetched_at = ? WHERE symbol = ?", (fetched, sym))
    since = script.parse_since("2026-11-30T19:00:00Z")
    assert script.select_symbols(store, since) == ["AFTER", "NAIVE"]


def test_estimate_uses_the_stores_deep_check_sizing(seeded, monkeypatch):
    _db, store = seeded
    monkeypatch.setattr("settings.settings.BARS_BACKFILL_DAYS", 700)
    bars = script.estimate_bars(store, ["VABK"])
    today = pd.Timestamp(hs._now_et().date())
    assert bars == {"VABK": store._scale_check_bars("VABK", today, 700)} == {"VABK": 700}
    _code, text = _run(store)
    assert f"{2 * 700} bars x 140 B" in text
    assert f"{2 * 700 * 140 / 1e6:.2f} MB" in text


def test_apply_over_the_cap_is_refused_without_the_flag(seeded, monkeypatch):
    db, store = seeded
    monkeypatch.setattr(script, "EOD_RUNAWAY_CAP_MB", 0.001)
    code, text = _run(store, apply=True)
    assert code == 1
    assert "REFUSED" in text and "WARNING" in text
    assert _checked(db) == {"OLD", "VABK", "GWW"}
    code, _ = _run(store, apply=True, allow_over_cap=True)
    assert code == 0
    assert _checked(db) == {"OLD"}


def test_nothing_selected_reports_zero_and_deletes_nothing(seeded):
    db, store = seeded
    code, text = _run(store, since=script.parse_since("2026-12-05T00:00:00Z"), apply=True)
    assert code == 0
    assert "at/after it: 0" in text
    assert "Deleted 0" in text
    assert _checked(db) == {"OLD", "VABK", "GWW"}


def test_bad_since_exits_2(capsys):
    assert script.main(["--since", "yesterday-ish"]) == 2
    assert "unreadable --since" in capsys.readouterr().err


def test_database_error_exits_2_with_one_line(seeded, monkeypatch, capsys):
    db, _ = seeded

    def _locked(*_a, **_kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(script, "select_symbols", _locked)
    assert script.main(["--db", db, "--apply"]) == 2
    err = capsys.readouterr().err
    assert "OperationalError: database is locked" in err
    assert "Traceback" not in err
    assert _checked(db) == {"OLD", "VABK", "GWW"}
