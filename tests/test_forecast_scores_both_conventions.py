"""
tests/test_forecast_scores_both_conventions.py
==============================================
Operator decision 2026-11-25 on the forecast-convention conflict (#1366 x
#1376): "just show both". Every scored forecast_errors row, for every
forecaster, is scored under BOTH conventions:

* total return -- ``actual_price`` / ``squared_error`` (price plus dividends,
  #1376), unchanged;
* price return -- ``actual_price_raw`` (#1412) / ``squared_error_raw`` (new),
  the plain share price the Monte Carlo band forecasts.

A convention that cannot be computed is NULL -- never filled with the other
one's value (CONSTRAINT #4). Covers the migration + backfill, the scorer, the
unscorable / re-score writers, the convention-aware readers
(``skill_vs_naive``, ``coverage_report``, ``get_error_by_model``) and the
Pilots read helpers / route that put both side by side.

Offline: every ledger is a temp SQLite file; bars are passed in.
"""
from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest import mock

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from forecasting.forecast_tracker import (
    CONVENTION_PRICE_RETURN,
    CONVENTION_TOTAL_RETURN,
    MODEL_ARIMA,
    MODEL_MONTE_CARLO,
    MODEL_NAIVE,
    NO_PRICE_RETURN_COLUMN,
    UNSCORABLE_ORIGIN_BELOW_MIN,
    ForecastTracker,
    convention_actual_sql,
)
from pilots import forecast_skill, forecasts
from settings import settings

# 19:30 ET on Thu 2026-10-01 (after the close); h=10 -> due Thu 2026-10-15.
AFTER_CLOSE = datetime(2026, 10, 1, 23, 30, tzinfo=timezone.utc)
DUE_AFTER_CLOSE = datetime(2026, 10, 15, 23, 30, tzinfo=timezone.utc)
AS_OF = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
# A 5% dividend went ex BETWEEN origin and due date: the vendor rescaled the
# earlier closes by 0.95. Raw prices 10.00 -> 10.00 (the price fell back by
# the dividend), so total return is 10.00 / 0.95 = 10.526 but the price is 10.
READJUSTED = [("2026-09-30", 9.405), ("2026-10-01", 9.50), ("2026-10-15", 10.0)]


def _bars(points):
    return pd.DataFrame({"Close": [p for _, p in points]},
                        index=pd.to_datetime([d for d, _ in points]))


def _rows(db, sql, params=()):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(sql, params).fetchall()


def _cols(db):
    return {r[1] for r in _rows(db, "PRAGMA table_info(forecast_errors)")}


def _scored_pair(tmp_path):
    t = ForecastTracker(db_path=str(tmp_path / "ledger.db"))
    t.record_forecasts("DIVY", 10, {MODEL_ARIMA: 10.2, MODEL_NAIVE: 10.0}, AFTER_CLOSE)
    t.record_forecasts("DIVY", 10, {MODEL_NAIVE: 10.0}, DUE_AFTER_CLOSE)
    return t


# ── storage ──────────────────────────────────────────────────────────────────


class TestStorage:
    def test_migration_adds_column_and_backfills_only_from_stored_price(self, tmp_path):
        db = str(tmp_path / "old.db")
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("""CREATE TABLE forecast_errors (
                id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL,
                model_name TEXT NOT NULL, horizon_days INTEGER NOT NULL,
                forecast_ts TEXT NOT NULL, forecast_price REAL NOT NULL,
                actual_price REAL, squared_error REAL, recorded_at TEXT NOT NULL,
                actual_price_raw REAL)""")
            conn.executemany(
                "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, "
                "forecast_price, actual_price, squared_error, recorded_at, actual_price_raw) "
                "VALUES (?, 'arima', 10, '2026-01-02T15:00:00+00:00', 10.0, ?, ?, 'x', ?)",
                [("HAS", 11.0, 1.0, 10.5),     # price recorded -> error derived
                 ("OLD", 11.0, 1.0, None),     # no price -> stays NULL
                 ("PEND", None, None, None)],  # pending -> stays NULL
            )
            conn.commit()
        ForecastTracker(db_path=db)
        assert "squared_error_raw" in _cols(db)
        got = dict(_rows(db, "SELECT symbol, squared_error_raw FROM forecast_errors"))
        assert got["HAS"] == pytest.approx(0.25)
        assert got["OLD"] is None          # never the total-return error (1.0)
        assert got["PEND"] is None

    def test_reopen_fills_a_price_score_an_older_process_left_out(self, tmp_path):
        """A row scored by a process still on the old code (price written, no
        price error) is completed on the next writable open; unscorable rows
        and rows with no price are left NULL."""
        t = ForecastTracker(db_path=str(tmp_path / "l.db"))
        with closing(sqlite3.connect(t._db_path)) as conn, conn:
            conn.executemany(
                "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, forecast_price, "
                "actual_price, squared_error, actual_price_raw, unscorable_reason, recorded_at) "
                "VALUES (?, 'arima', 10, '2026-01-02T15:00:00+00:00', 10.0, 11.0, 1.0, ?, ?, 'x')",
                [("LATE", 10.5, None), ("NOPRICE", None, None), ("UNSC", 10.5, UNSCORABLE_ORIGIN_BELOW_MIN)],
            )
        ForecastTracker(db_path=t._db_path)
        got = dict(_rows(t._db_path, "SELECT symbol, squared_error_raw FROM forecast_errors"))
        assert got == {"LATE": pytest.approx(0.25), "NOPRICE": None, "UNSC": None}

    def test_scorer_writes_both_scores_for_every_model(self, tmp_path):
        t = _scored_pair(tmp_path)
        t.update_actuals("DIVY", 10, None, AS_OF, bars=_bars(READJUSTED))
        rows = _rows(t._db_path, "SELECT model_name, forecast_price, actual_price, squared_error, "
                                 "actual_price_raw, squared_error_raw FROM forecast_errors "
                                 "WHERE forecast_ts = ?", (AFTER_CLOSE.isoformat(),))
        assert {r[0] for r in rows} == {MODEL_ARIMA, MODEL_NAIVE}
        for _model, f, actual, sq, raw, sq_raw in rows:
            assert actual == pytest.approx(10.0 / 0.95)           # total return
            assert raw == pytest.approx(10.0)                     # price
            assert sq == pytest.approx((actual - f) ** 2)
            assert sq_raw == pytest.approx((raw - f) ** 2)
            assert sq_raw != pytest.approx(sq)                    # really two conventions

    def test_missing_price_outcome_leaves_price_score_null(self, tmp_path):
        """When no plain price can be resolved for a row, its price-return
        score is NULL while the total-return score is still written."""
        t = _scored_pair(tmp_path)
        real = t.plan_actuals

        def no_raw(*a, **k):
            plan = real(*a, **k)
            plan["raw"] = {}
            return plan

        with mock.patch.object(t, "plan_actuals", side_effect=no_raw):
            t.update_actuals("DIVY", 10, None, AS_OF, bars=_bars(READJUSTED))
        rows = _rows(t._db_path, "SELECT squared_error, actual_price_raw, squared_error_raw "
                                 "FROM forecast_errors WHERE forecast_ts = ?", (AFTER_CLOSE.isoformat(),))
        assert rows and all(sq is not None for sq, _, _ in rows)
        assert all(raw is None and sq_raw is None for _, raw, sq_raw in rows)

    def test_unscorable_rows_carry_no_price_score(self, tmp_path):
        t = _scored_pair(tmp_path)
        with closing(sqlite3.connect(t._db_path)) as conn:
            conn.execute("UPDATE forecast_errors SET unscorable_reason = ? WHERE forecast_ts = ?",
                         (UNSCORABLE_ORIGIN_BELOW_MIN, AFTER_CLOSE.isoformat()))
            conn.commit()
        t.update_actuals("DIVY", 10, None, AS_OF, bars=_bars(READJUSTED))
        rows = _rows(t._db_path, "SELECT actual_price_raw, squared_error, squared_error_raw "
                                 "FROM forecast_errors WHERE forecast_ts = ?", (AFTER_CLOSE.isoformat(),))
        assert [(round(r, 6), sq, sqr) for r, sq, sqr in rows] == [(10.0, None, None)] * 2

    def test_mark_unscorable_nulls_both_errors(self, tmp_path):
        t = _scored_pair(tmp_path)
        t.update_actuals("DIVY", 10, None, AS_OF, bars=_bars(READJUSTED))
        ids = [r[0] for r in _rows(t._db_path, "SELECT id FROM forecast_errors WHERE forecast_ts = ?",
                                   (AFTER_CLOSE.isoformat(),))]
        assert t.mark_unscorable(ids) == 2
        assert {r for r in _rows(t._db_path, "SELECT squared_error, squared_error_raw FROM forecast_errors "
                                             "WHERE forecast_ts = ?", (AFTER_CLOSE.isoformat(),))} == {(None, None)}

    def test_apply_raw_rescore_writes_the_price_score_with_the_price(self, tmp_path):
        t = _scored_pair(tmp_path)
        t.update_actuals("DIVY", 10, None, AS_OF, bars=_bars(READJUSTED))
        rid, f = _rows(t._db_path, "SELECT id, forecast_price FROM forecast_errors WHERE model_name = ? "
                                   "AND forecast_ts = ?", (MODEL_ARIMA, AFTER_CLOSE.isoformat()))[0]
        (sq_before,), = _rows(t._db_path, "SELECT squared_error FROM forecast_errors WHERE id = ?", (rid,))
        assert t.apply_raw_rescore({rid: 9.8}) == 1
        (raw, sq, sq_raw), = _rows(t._db_path, "SELECT actual_price_raw, squared_error, squared_error_raw "
                                               "FROM forecast_errors WHERE id = ?", (rid,))
        assert raw == pytest.approx(9.8) and sq_raw == pytest.approx((9.8 - f) ** 2)
        assert sq == pytest.approx(sq_before)                      # total return untouched


# ── readers ──────────────────────────────────────────────────────────────────


def _seed_pairs(db, symbol, n, price_err, tr_err, with_raw=True, bands=False, recent=True):
    """Completed naive + arima (+ monte_carlo) rows. Total-return outcome is
    5% above the price outcome. arima's |log error| is ``price_err`` on the
    price and ``tr_err`` on total return."""
    now = datetime.now(timezone.utc)
    rows = []
    for i in range(n):
        day = (now - timedelta(days=30 + i)).strftime("%Y-%m-%d")
        ts = f"{day}T15:00:00+00:00" if recent else f"2020-01-0{1 + i % 9}T15:00:00+00:00"
        price = 100.0
        tr = price * 1.05
        raw = price if with_raw else None
        rows.append((symbol, MODEL_NAIVE, 10, ts, 100.0, tr, raw, None, None, ts, day))
        f = price * math.exp(price_err)
        lo, hi = (f * 0.97, f * 1.03) if bands else (None, None)
        rows.append((symbol, MODEL_ARIMA, 10, ts, f, tr, raw, None, None, ts, day))
        if bands:
            rows.append((symbol, MODEL_MONTE_CARLO, 10, ts, price, tr, raw, 97.0, 103.0, ts, day))
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany(
            """INSERT INTO forecast_errors
               (symbol, model_name, horizon_days, forecast_ts, forecast_price, actual_price,
                actual_price_raw, forecast_lower, forecast_upper, recorded_at, forecast_day)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
        conn.execute("UPDATE forecast_errors SET squared_error = (actual_price - forecast_price) "
                     "* (actual_price - forecast_price), squared_error_raw = CASE WHEN actual_price_raw "
                     "IS NULL THEN NULL ELSE (actual_price_raw - forecast_price) * "
                     "(actual_price_raw - forecast_price) END")


class TestReaders:
    def test_convention_actual_sql(self):
        assert convention_actual_sql("total_return", {"actual_price"}) == "actual_price"
        assert convention_actual_sql("price_return", {"actual_price", "actual_price_raw"}, "fe") == \
            "fe.actual_price_raw"
        assert convention_actual_sql("price_return", {"actual_price"}) is None
        with pytest.raises(ValueError):
            convention_actual_sql("bogus", set())

    def test_skill_vs_naive_scores_each_convention(self, tmp_path):
        t = ForecastTracker(db_path=str(tmp_path / "l.db"))
        _seed_pairs(t._db_path, "AAA", 8, price_err=0.0, tr_err=None)
        tr = t.skill_vs_naive(10, 365, symbol="AAA")
        pr = t.skill_vs_naive(10, 365, symbol="AAA", convention=CONVENTION_PRICE_RETURN)
        assert tr["convention"] == CONVENTION_TOTAL_RETURN and pr["convention"] == CONVENTION_PRICE_RETURN
        # arima forecasts exactly the price: perfect on price, off by ln(1.05) on total return.
        assert pr["models"][MODEL_ARIMA]["median_abs_log_error"] == pytest.approx(0.0)
        assert tr["models"][MODEL_ARIMA]["median_abs_log_error"] == pytest.approx(math.log(1.05))

    def test_price_return_skill_never_falls_back_to_total_return(self, tmp_path):
        t = ForecastTracker(db_path=str(tmp_path / "l.db"))
        _seed_pairs(t._db_path, "OLD", 8, price_err=0.0, tr_err=None, with_raw=False)
        pr = t.skill_vs_naive(10, 365, symbol="OLD", convention=CONVENTION_PRICE_RETURN)
        assert pr["models"] == {} and pr["reason"]
        assert t.skill_vs_naive(10, 365, symbol="OLD")["models"]   # total return still scores

    def test_price_return_on_a_ledger_without_the_column(self, tmp_path):
        t = ForecastTracker(db_path=str(tmp_path / "l.db"))
        with mock.patch("forecasting.forecast_tracker.ledger_columns",
                        return_value={"actual_price", "forecast_price"}):
            pr = t.skill_vs_naive(10, 365, convention=CONVENTION_PRICE_RETURN)
            cov = t.coverage_report("AAA", 10, convention=CONVENTION_PRICE_RETURN)
        assert pr["models"] == {} and pr["reason"] == NO_PRICE_RETURN_COLUMN
        assert cov["empirical_coverage"] is None and cov["reason"] == NO_PRICE_RETURN_COLUMN

    def test_coverage_by_convention_is_strict(self, tmp_path):
        t = ForecastTracker(db_path=str(tmp_path / "l.db"))
        _seed_pairs(t._db_path, "COV", 8, 0.0, None, bands=True)
        _seed_pairs(t._db_path, "OLD", 8, 0.0, None, with_raw=False, bands=True)
        assert t.coverage_report("COV", 10, window_days=365, convention="price_return")["empirical_coverage"] == 1.0
        assert t.coverage_report("COV", 10, window_days=365, convention="total_return")["empirical_coverage"] == 0.0
        # Default (unchanged): price with the total-return fallback on old rows.
        assert t.coverage_report("OLD", 10, window_days=365)["empirical_coverage"] == 0.0
        strict = t.coverage_report("OLD", 10, window_days=365, convention="price_return")
        assert strict["n"] == 0 and strict["empirical_coverage"] is None

    def test_error_by_model_reports_both(self, tmp_path):
        t = ForecastTracker(db_path=str(tmp_path / "l.db"))
        _seed_pairs(t._db_path, "AAA", 4, 0.0, None)
        _seed_pairs(t._db_path, "OLD", 4, 0.0, None, with_raw=False)
        arima = next(r for r in t.get_error_by_model("AAA", 10, 365) if r["model_name"] == MODEL_ARIMA)
        assert arima["rmse"] == pytest.approx(5.0) and arima["mae"] == pytest.approx(5.0)
        assert arima["n_price_return"] == 4
        assert arima["rmse_price_return"] == pytest.approx(0.0) and arima["mae_price_return"] == pytest.approx(0.0)
        old = next(r for r in t.get_error_by_model("OLD", 10, 365) if r["model_name"] == MODEL_ARIMA)
        assert old["rmse"] == pytest.approx(5.0)
        assert old["n_price_return"] == 0
        assert old["rmse_price_return"] is None and old["mae_price_return"] is None


# ── Pilots read helpers and route ────────────────────────────────────────────


@pytest.fixture()
def window_365(monkeypatch):
    monkeypatch.setattr(settings, "FORECAST_SKILL_WINDOW_DAYS", 365)
    monkeypatch.setattr(settings, "FORECAST_NAIVE_GATE_ENABLED", False)


class TestPilotsViews:
    def test_summary_shows_both_conventions_side_by_side(self, tmp_path, window_365):
        t = ForecastTracker(db_path=str(tmp_path / "l.db"))
        _seed_pairs(t._db_path, "AAA", 8, 0.0, None, bands=True)
        out = forecasts.forecast_summary("AAA", tracker=t)
        assert out["scoring_conventions"]["skill"] == "total_return"
        assert out["scoring_conventions"]["skill_price_return"] == "price_return"
        cell = out["horizons"]["10"]
        # Existing fields keep their place and meaning.
        assert {"skill", "skill_reason", "mc_coverage", "gate", "published_model"} <= set(cell)
        tr = {r["model"]: r for r in cell["skill"]}
        pr = {r["model"]: r for r in cell["skill_price_return"]}
        assert tr[MODEL_ARIMA]["median_abs_log_error"] == pytest.approx(math.log(1.05))
        assert pr[MODEL_ARIMA]["median_abs_log_error"] == pytest.approx(0.0)
        assert cell["skill_price_return_reason"] is None
        by = cell["mc_coverage_by_convention"]
        assert by["price_return"]["empirical"] == 1.0 and by["price_return"]["n"] == 8
        assert by["total_return"]["empirical"] == 0.0 and by["total_return"]["n"] == 8
        assert cell["mc_coverage"]["empirical"] == 1.0

    def test_summary_degrades_to_null_not_zero_without_price_outcomes(self, tmp_path, window_365):
        t = ForecastTracker(db_path=str(tmp_path / "l.db"))
        _seed_pairs(t._db_path, "OLD", 8, 0.0, None, with_raw=False, bands=True)
        cell = forecasts.forecast_summary("OLD", tracker=t)["horizons"]["10"]
        assert cell["skill"]                                    # total return scores
        assert cell["skill_price_return"] == [] and cell["skill_price_return_reason"]
        pr = cell["mc_coverage_by_convention"]["price_return"]
        assert pr["empirical"] is None and pr["n"] == 0 and pr["reason"]
        assert cell["mc_coverage_by_convention"]["total_return"]["empirical"] == 0.0

    def test_empty_and_failing_tracker_keep_the_shape(self, tmp_path, window_365):
        empty = forecasts.forecast_summary("NONE", tracker=ForecastTracker(db_path=str(tmp_path / "e.db")))
        cell = empty["horizons"]["10"]
        assert cell["skill_price_return"] == []
        assert cell["mc_coverage_by_convention"]["price_return"]["empirical"] is None

        class Boom:
            def __getattr__(self, name):
                def _raise(*a, **k):
                    raise RuntimeError("db gone")
                return _raise

        cell = forecasts.forecast_summary("AAA", tracker=Boom())["horizons"]["30"]
        assert cell["skill_price_return_reason"] == "error"
        assert cell["mc_coverage_by_convention"]["total_return"] == {
            "n": 0, "empirical": None, "nominal": None, "reason": "error"}

    def test_forecast_skill_view_passes_both_errors_through(self, tmp_path):
        t = ForecastTracker(db_path=str(tmp_path / "l.db"))
        _seed_pairs(t._db_path, "AAA", 4, 0.0, None)
        _seed_pairs(t._db_path, "OLD", 4, 0.0, None, with_raw=False)
        with mock.patch("forecasting.forecast_tracker.ForecastTracker", return_value=t):
            view = forecast_skill.forecast_skill_view("AAA", horizon_days=10)
            old = forecast_skill.forecast_skill_view("OLD", horizon_days=10)
        row = next(r for r in view["error_by_model"] if r["model_name"] == MODEL_ARIMA)
        assert row["rmse"] == pytest.approx(5.0) and row["rmse_price_return"] == pytest.approx(0.0)
        row = next(r for r in old["error_by_model"] if r["model_name"] == MODEL_ARIMA)
        assert row["n_price_return"] == 0 and row["rmse_price_return"] is None


def test_summary_route_carries_the_new_fields(tmp_path, monkeypatch, window_365):
    from api import pilots_api

    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    t = ForecastTracker(db_path=str(tmp_path / "l.db"))
    _seed_pairs(t._db_path, "AAA", 8, 0.0, None, bands=True)
    client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))
    with mock.patch("forecasting.forecast_tracker.ForecastTracker", return_value=t):
        body = client.get("/symbols/aaa/forecast-summary").json()
    cell = body["horizons"]["10"]
    assert "skill_price_return" in cell and "mc_coverage_by_convention" in cell
    assert set(cell["mc_coverage_by_convention"]) == {"price_return", "total_return"}
    assert body["scoring_conventions"]["mc_coverage"] == "price_return_with_total_return_fallback"
