"""
tests/test_score_pending_forecasts.py
=====================================
``scripts/score_pending_forecasts.py`` (2026-11, forecast-ledger honesty):
scores pending ledger rows of EVERY symbol -- including ones that have left
the universe -- from STORED bars, through ``ForecastTracker``'s own scoring
path, dry run by default.

Covers: a departed symbol scored from stored bars; a missing due-date bar
stays pending (never fabricated); the dry run writes nothing; the
synthetic-data gate; sub-$1-origin rows (pending and already scored) marked
unscorable, never deleted and never given a zero error; per-symbol error
isolation; the default stored-bars loader makes no network call; exit codes.

Offline: every ledger is a temp SQLite file; bars come from an injected
loader or a temp ``price_bars`` table.
"""
from __future__ import annotations

import hashlib
import gc
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from forecasting.forecast_tracker import (
    MODEL_ARIMA,
    MODEL_NAIVE,
    UNSCORABLE_ORIGIN_BELOW_MIN,
    ForecastTracker,
)
from scripts import score_pending_forecasts as spf

AS_OF = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
MADE = datetime(2026, 10, 1, 15, 0, tzinfo=timezone.utc)  # h=10 -> due Thu 2026-10-15


def _ledger(tmp_path, name="ledger.db") -> str:
    db = str(tmp_path / name)
    ForecastTracker(db_path=db)
    return db


def _q(db, sql, params=()):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(sql, params).fetchall()


def _bars(points):
    return pd.DataFrame(
        {"Close": [p for _, p in points]}, index=pd.to_datetime([d for d, _ in points])
    )


def _loader(mapping):
    def _load(symbol):
        frame = mapping.get(symbol)
        if isinstance(frame, Exception):
            raise frame
        return frame if frame is not None else pd.DataFrame(columns=["Close"])
    return _load


def _digest(db) -> str:
    return hashlib.sha256(Path(db).read_bytes()).hexdigest()


def _settle(db) -> None:
    """Fold any pending WAL pages into the main file before the "before"
    digest. Otherwise a tracker connection closed later by the garbage
    collector checkpoints them mid-test and changes the file's bytes with no
    logical write (a flake seen under xdist)."""
    gc.collect()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


class TestDepartedSymbolScoring:
    def test_departed_symbol_scored_from_stored_bars_on_write(self, tmp_path):
        db = _ledger(tmp_path)
        ForecastTracker(db_path=db).record_forecasts("GONE", 10, {MODEL_ARIMA: 50.0, MODEL_NAIVE: 48.0}, MADE)
        bars = _bars([("2026-10-01", 48.0), ("2026-10-15", 52.0)])

        dry = spf.run(db, as_of=AS_OF, bars_loader=_loader({"GONE": bars}))
        assert dry["mode"] == "dry_run"
        assert dry["totals"]["would_score"] == 2
        assert dry["by_model"][MODEL_ARIMA]["would_score"] == 1
        assert _q(db, "SELECT COUNT(*) FROM forecast_errors WHERE actual_price IS NOT NULL") == [(0,)]

        done = spf.run(db, write=True, as_of=AS_OF, bars_loader=_loader({"GONE": bars}))
        assert done["totals"]["scored"] == 2
        got = dict(_q(db, "SELECT model_name, actual_price FROM forecast_errors"))
        assert got == {MODEL_ARIMA: 52.0, MODEL_NAIVE: 52.0}
        se = _q(db, "SELECT squared_error FROM forecast_errors WHERE model_name = ?", (MODEL_ARIMA,))
        assert se == [((52.0 - 50.0) ** 2,)]

    def test_missing_due_date_bar_stays_pending(self, tmp_path):
        db = _ledger(tmp_path)
        ForecastTracker(db_path=db).record_forecasts("GONE", 10, {MODEL_ARIMA: 50.0}, MADE)
        # Stored bars end before the due date: the symbol stopped being fetched.
        bars = _bars([("2026-09-30", 47.0), ("2026-10-01", 48.0)])
        rep = spf.run(db, write=True, as_of=AS_OF, bars_loader=_loader({"GONE": bars}))
        assert rep["totals"].get("would_score", 0) == 0
        assert rep["totals"]["waiting_no_bar"] == 1
        assert _q(db, "SELECT actual_price, squared_error FROM forecast_errors") == [(None, None)]

    def test_not_yet_due_rows_are_left_alone(self, tmp_path):
        db = _ledger(tmp_path)
        ForecastTracker(db_path=db).record_forecasts("AAPL", 90, {MODEL_ARIMA: 150.0, MODEL_NAIVE: 150.0}, MADE)
        rep = spf.run(db, write=True, as_of=AS_OF,
                      bars_loader=_loader({"AAPL": _bars([("2026-10-01", 150.0)])}))
        assert rep["totals"]["not_due"] == 2
        assert _q(db, "SELECT actual_price FROM forecast_errors") == [(None,), (None,)]


class TestDryRunWritesNothing:
    def test_dry_run_leaves_the_file_byte_identical(self, tmp_path):
        db = _ledger(tmp_path)
        ForecastTracker(db_path=db).record_forecasts("GONE", 10, {MODEL_ARIMA: 0.5, MODEL_NAIVE: 0.4}, MADE)
        ForecastTracker(db_path=db).record_forecasts("OK", 10, {MODEL_ARIMA: 50.0, MODEL_NAIVE: 50.0}, MADE)
        _settle(db)
        before = _digest(db)
        rep = spf.run(db, as_of=AS_OF, bars_loader=_loader({
            "OK": _bars([("2026-10-01", 50.0), ("2026-10-15", 51.0)]),
            "GONE": _bars([("2026-10-01", 0.4), ("2026-10-15", 0.45)]),
        }))
        assert rep["totals"]["would_score"] == 2
        # GONE's rows were marked when recorded (naive $0.40): they would get
        # their realized close, never an error.
        assert rep["totals"]["unscorable_actuals"] == 2
        assert _digest(db) == before


class TestSyntheticGate:
    def test_mock_flat_ten_dollar_bars_are_skipped_even_on_write(self, tmp_path):
        db = _ledger(tmp_path)
        ForecastTracker(db_path=db).record_forecasts("FAKE", 10, {MODEL_ARIMA: 11.0}, MADE)
        mock_bars = _bars([("2026-10-01", 10.0), ("2026-10-15", 10.0), ("2026-10-16", 10.0)])
        rep = spf.run(db, write=True, as_of=AS_OF, bars_loader=_loader({"FAKE": mock_bars}))
        assert rep["skipped_synthetic"] == ["FAKE"]
        assert rep["totals"] == {}
        assert _q(db, "SELECT actual_price FROM forecast_errors") == [(None,)]

    def test_flat_but_real_sub_penny_series_is_not_synthetic(self):
        assert not spf.is_synthetic_bars(_bars([("2026-10-01", 0.0002), ("2026-10-02", 0.0002)]))
        assert spf.is_synthetic_bars(_bars([("2026-10-01", 10.0), ("2026-10-02", 10.0)]))
        assert not spf.is_synthetic_bars(_bars([("2026-10-01", 10.0)]))  # one bar: too short
        assert not spf.is_synthetic_bars(pd.DataFrame(columns=["Close"]))
        assert not spf.is_synthetic_bars(None)


class TestSubDollarOrigin:
    def test_pending_and_scored_sub_dollar_rows_marked_never_deleted(self, tmp_path):
        db = _ledger(tmp_path)
        made_iso = MADE.isoformat()
        with closing(sqlite3.connect(db)) as conn, conn:
            # legacy rows (no origin_price, no naive): one pending, one already scored
            conn.execute(
                "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, "
                "forecast_price, recorded_at) VALUES ('OTC', 'arima', 10, ?, 0.05, ?)",
                (made_iso, made_iso),
            )
            conn.execute(
                "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, "
                "forecast_price, actual_price, squared_error, recorded_at) "
                "VALUES ('OTC', 'holt_winters', 30, ?, 0.07, 0.02, 0.0025, ?)",
                (made_iso, made_iso),
            )
        bars = _bars([("2026-09-30", 0.04), ("2026-10-01", 0.05), ("2026-10-15", 0.03)])

        dry = spf.run(db, as_of=AS_OF, bars_loader=_loader({"OTC": bars}))
        assert dry["totals"]["unscorable_pending"] == 1
        assert dry["totals"]["unscorable_scored"] == 1
        assert dry["unscorable_origin_sources"] == {"bar_close": 2}
        assert dry["unscorable_symbols"] == ["OTC"]

        spf.run(db, write=True, as_of=AS_OF, bars_loader=_loader({"OTC": bars}))
        rows = _q(db, "SELECT model_name, forecast_price, actual_price, squared_error, unscorable_reason "
                      "FROM forecast_errors ORDER BY id")
        # The realized close is kept (0.03 on the 10-15 due date), there is
        # never an error, and both prices survive, so it is recomputable.
        assert rows == [
            ("arima", 0.05, 0.03, None, UNSCORABLE_ORIGIN_BELOW_MIN),
            ("holt_winters", 0.07, 0.02, None, UNSCORABLE_ORIGIN_BELOW_MIN),
        ]
        # Idempotent: a second write run finds nothing left to do.
        again = spf.run(db, write=True, as_of=AS_OF, bars_loader=_loader({"OTC": bars}))
        assert again["totals"].get("unscorable_pending", 0) == 0
        assert again["totals"].get("unscorable_scored", 0) == 0


class TestIsolationAndExitCodes:
    def test_one_symbol_failing_never_stops_the_run(self, tmp_path):
        db = _ledger(tmp_path)
        t = ForecastTracker(db_path=db)
        t.record_forecasts("BAD", 10, {MODEL_ARIMA: 50.0}, MADE)
        t.record_forecasts("GOOD", 10, {MODEL_ARIMA: 50.0, MODEL_NAIVE: 50.0}, MADE)
        rep = spf.run(db, write=True, as_of=AS_OF, bars_loader=_loader({
            "BAD": RuntimeError("store exploded"),
            "GOOD": _bars([("2026-10-01", 50.0), ("2026-10-15", 51.0)]),
        }))
        assert "BAD" in rep["errors"]
        assert rep["totals"]["scored"] == 2

    def test_symbol_filter(self, tmp_path):
        db = _ledger(tmp_path)
        t = ForecastTracker(db_path=db)
        t.record_forecasts("A", 10, {MODEL_ARIMA: 50.0}, MADE)
        t.record_forecasts("B", 10, {MODEL_ARIMA: 50.0}, MADE)
        rep = spf.run(db, symbols=["a"], as_of=AS_OF,
                      bars_loader=_loader({"A": _bars([("2026-10-15", 51.0)])}))
        assert rep["symbols_seen"] == 1 and list(rep["by_symbol"]) == ["A"]

    def test_unreadable_ledger_exits_2(self, tmp_path, capsys):
        missing = str(tmp_path / "nope" / "missing.db")
        assert spf.main(["--db", missing]) == 2
        assert "NOT RUN" in capsys.readouterr().out

    def test_main_dry_run_json_exits_0(self, tmp_path, capsys, monkeypatch):
        db = _ledger(tmp_path)
        monkeypatch.setattr(spf, "_default_bars_loader", lambda _db: _loader({}))
        assert spf.main(["--db", db, "--json"]) == 0
        assert '"mode": "dry_run"' in capsys.readouterr().out


class TestDefaultStoredBarsLoader:
    def test_reads_price_bars_without_any_provider(self, tmp_path, monkeypatch):
        """The default loader is HistoricalStore.read_stored_bars: the stored
        rows only -- resolving or calling a market-data provider fails the test."""
        from data import historical_store as hs

        db = _ledger(tmp_path)
        hs.HistoricalStore(db_path=db).engine.dispose()  # creates price_bars
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.executemany(
                """INSERT INTO price_bars (symbol, date, open, high, low, close, adj_close,
                       volume, source, fetched_at)
                   VALUES ('GONE', ?, ?, ?, ?, ?, NULL, 1000, 'test', '2026-10-20T00:00:00+00:00')""",
                [(d, c, c, c, c) for d, c in (("2026-09-30", 47.5), ("2026-10-01", 48.0),
                                              ("2026-10-15", 52.0))],
            )
        ForecastTracker(db_path=db).record_forecasts("GONE", 10, {MODEL_ARIMA: 50.0}, MADE)

        def _no_provider(*_a, **_k):
            raise AssertionError("no provider may be resolved for stored-bar scoring")

        monkeypatch.setattr(hs.HistoricalStore, "_resolve_provider", staticmethod(_no_provider))
        monkeypatch.setattr(hs.HistoricalStore, "_live_fetch", _no_provider)
        rep = spf.run(db, write=True, as_of=AS_OF)
        assert rep["errors"] == {}
        assert rep["totals"]["scored"] == 1
        assert _q(db, "SELECT actual_price FROM forecast_errors") == [(52.0,)]

    def test_read_stored_bars_empty_frame_for_unknown_symbol(self, tmp_path):
        from data.historical_store import HistoricalStore

        db = str(tmp_path / "bars.db")
        HistoricalStore(db_path=db).engine.dispose()
        frame = HistoricalStore(db_path=db, readonly=True).read_stored_bars("NOPE")
        assert frame.empty and list(frame.columns) == ["Open", "High", "Low", "Close", "Volume"]


def test_render_text_mentions_dry_run_and_counts(tmp_path):
    db = _ledger(tmp_path)
    ForecastTracker(db_path=db).record_forecasts("GONE", 10, {MODEL_ARIMA: 50.0}, MADE)
    rep = spf.run(db, as_of=AS_OF, bars_loader=_loader({
        "GONE": _bars([("2026-09-30", 50.0), ("2026-10-15", 51.0)])}))
    text = spf.render_text(rep)
    assert "DRY RUN" in text and "would be scored: 1" in text and "scale mismatch" in text


@pytest.mark.parametrize("frame", [None, pd.DataFrame(columns=["Close"])])
def test_symbol_with_no_stored_bars_stays_pending(tmp_path, frame):
    db = _ledger(tmp_path)
    ForecastTracker(db_path=db).record_forecasts("NOBARS", 10, {MODEL_ARIMA: 50.0}, MADE)
    rep = spf.run(db, write=True, as_of=AS_OF, bars_loader=lambda _s: frame)
    assert rep["errors"] == {}
    assert _q(db, "SELECT actual_price FROM forecast_errors") == [(None,)]


class TestReviewFixes:
    """2026-11 review of PR #1232."""

    def test_split_readjusted_bars_counted_as_scale_mismatch_and_left_pending(self, tmp_path):
        """Forecast $80; a 10:1 split later re-adjusted the stored bars (~$8):
        never scored, never marked, counted per model as scale_mismatch."""
        db = _ledger(tmp_path)
        ForecastTracker(db_path=db).record_forecasts("SPLT", 10, {MODEL_ARIMA: 82.0, MODEL_NAIVE: 80.0}, MADE)
        rescaled = _bars([("2026-09-30", 7.9), ("2026-10-01", 8.0), ("2026-10-15", 8.4)])
        _settle(db)
        before = _digest(db)
        dry = spf.run(db, as_of=AS_OF, bars_loader=_loader({"SPLT": rescaled}))
        assert dry["totals"]["scale_mismatch"] == 2
        assert dry["by_model"][MODEL_ARIMA]["scale_mismatch"] == 1
        assert dry["totals"].get("would_score", 0) == 0
        assert _digest(db) == before
        spf.run(db, write=True, as_of=AS_OF, bars_loader=_loader({"SPLT": rescaled}))
        assert _q(db, "SELECT actual_price, squared_error, unscorable_reason FROM forecast_errors") == [
            (None, None, None), (None, None, None)]

    def test_unknown_origin_is_counted_and_left_pending(self, tmp_path):
        db = _ledger(tmp_path)
        ForecastTracker(db_path=db).record_forecasts("NOORG", 10, {MODEL_ARIMA: 50.0}, MADE)
        rep = spf.run(db, write=True, as_of=AS_OF,
                      bars_loader=_loader({"NOORG": _bars([("2026-10-15", 51.0)])}))
        assert rep["totals"]["origin_unknown"] == 1
        assert _q(db, "SELECT actual_price FROM forecast_errors") == [(None,)]

    def test_write_shortfall_is_an_error_with_rerun_hint_and_exit_1(self, tmp_path, monkeypatch, capsys):
        db = _ledger(tmp_path)
        ForecastTracker(db_path=db).record_forecasts("OK", 10, {MODEL_ARIMA: 50.0, MODEL_NAIVE: 50.0}, MADE)
        bars = _bars([("2026-10-01", 50.0), ("2026-10-15", 51.0)])
        real = ForecastTracker.update_actuals_detail

        def _short(self, *a, **k):
            d = real(self, *a, **k)
            d["scored"] = int(d["scored"]) - 1  # as if a row was not written
            return d

        monkeypatch.setattr(ForecastTracker, "update_actuals_detail", _short)
        rep = spf.run(db, write=True, as_of=AS_OF, bars_loader=_loader({"OK": bars}))
        assert rep["write_shortfalls"] == 1
        assert "wrote 1 of 2 planned" in rep["errors"]["OK"]
        assert "rerunning is safe" in rep["errors"]["OK"]

        monkeypatch.setattr(spf, "_default_bars_loader", lambda _db: _loader({"OK": bars}))
        assert spf.main(["--db", db, "--write"]) == 1

    def test_lock_failure_is_reported_not_hidden(self, tmp_path, monkeypatch):
        db = _ledger(tmp_path)
        ForecastTracker(db_path=db).record_forecasts("OK", 10, {MODEL_ARIMA: 50.0, MODEL_NAIVE: 50.0}, MADE)
        bars = _bars([("2026-10-01", 50.0), ("2026-10-15", 51.0)])

        def _locked(self, *a, **k):
            return {"scored": 0, "marked": 0, "unscorable_actuals": 0, "planned_scored": 2,
                    "planned_marked": 0, "planned_unscorable_actuals": 0,
                    "error": "database is locked"}

        monkeypatch.setattr(ForecastTracker, "update_actuals_detail", _locked)
        rep = spf.run(db, write=True, as_of=AS_OF, bars_loader=_loader({"OK": bars}))
        assert "database is locked" in rep["errors"]["OK"]
        assert rep["write_shortfalls"] == 1

    def test_synthetic_check_failure_skips_the_symbol(self, tmp_path, monkeypatch):
        db = _ledger(tmp_path)
        ForecastTracker(db_path=db).record_forecasts("OK", 10, {MODEL_ARIMA: 50.0, MODEL_NAIVE: 50.0}, MADE)

        def _boom(_bars):
            raise ValueError("cannot check")

        monkeypatch.setattr(spf, "is_synthetic_bars", _boom)
        rep = spf.run(db, write=True, as_of=AS_OF,
                      bars_loader=_loader({"OK": _bars([("2026-10-01", 50.0), ("2026-10-15", 51.0)])}))
        assert rep["skipped_synthetic"] == ["OK"]
        assert _q(db, "SELECT COUNT(*) FROM forecast_errors WHERE actual_price IS NOT NULL") == [(0,)]

    def test_mock_close_is_imported_at_module_level(self):
        from scripts.audit_synthetic_data_leftovers import MOCK_CLOSE

        assert spf.MOCK_CLOSE == MOCK_CLOSE == 10.0
