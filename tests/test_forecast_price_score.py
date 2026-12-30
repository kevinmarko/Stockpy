"""
tests/test_forecast_price_score.py
==================================
The forecast ledger keeps TWO outcomes per scored row (2026-11-25,
``docs/known_issues/forecast_scoring_dividend_readjustment_2026_11.md``):

* ``actual_price``: the total-return outcome (price plus dividends, measured
  inside one bar series). Point-forecast skill, blend weights and the naive
  gate read it.
* ``actual_price_raw``: the plain share price on the due date (the ``naive``
  row recorded that day, else the stored due-date close). The Monte Carlo
  band forecasts the PRICE (its drift has the dividend yield taken out), so
  its calibration and coverage read this one (``band_actual_sql``).

Covers: the additive migration, ``_raw_due_price``, ``band_actual_sql``,
``plan_actuals`` / ``update_actuals`` writing both outcomes,
``mc_band_calibration`` / ``coverage_report`` reading the price score (with
the fallback for rows scored before the column), ``plan_rescore`` /
``apply_raw_rescore`` filling it on already-scored rows, and
``scripts/rescore_forecast_ledger.py`` reporting and writing it.

Offline: every ledger is a temp SQLite file; bars are passed in.
"""
from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from forecasting.forecast_tracker import (
    MODEL_ARIMA,
    MODEL_MONTE_CARLO,
    MODEL_NAIVE,
    UNSCORABLE_ORIGIN_BELOW_MIN,
    ForecastTracker,
    _raw_due_price,
    band_actual_sql,
)
from scripts import rescore_forecast_ledger as rfl

# 19:30 ET on Thu 2026-10-01 (after the close); h=10 -> due Thu 2026-10-15.
AFTER_CLOSE = datetime(2026, 10, 1, 23, 30, tzinfo=timezone.utc)
# 19:30 ET on the due date, Thu 2026-10-15.
DUE_AFTER_CLOSE = datetime(2026, 10, 15, 23, 30, tzinfo=timezone.utc)
AS_OF = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)

# A 5% dividend went ex AFTER the due date: the vendor rescaled every earlier
# close by 0.95. Raw prices: 10.00 on 10-01, 10.50 on 10-15.
READJUSTED = [("2026-09-30", 9.405), ("2026-10-01", 9.50), ("2026-10-15", 9.975)]

Z90 = 1.6448536269514722


def _bars(points):
    return pd.DataFrame({"Close": [p for _, p in points]},
                        index=pd.to_datetime([d for d, _ in points]))


def _tracker(tmp_path, name="ledger.db"):
    return ForecastTracker(db_path=str(tmp_path / name))


def _rows(db, sql, params=()):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(sql, params).fetchall()


def _record_with_due_day_naive(t, symbol="DIVY"):
    """The forecast pair, plus the naive row the pipeline recorded on the due
    date itself (its price is the live, never-rescaled share price)."""
    t.record_forecasts(symbol, 10, {MODEL_ARIMA: 10.2, MODEL_NAIVE: 10.0}, AFTER_CLOSE)
    t.record_forecasts(symbol, 10, {MODEL_NAIVE: 10.5}, DUE_AFTER_CLOSE)


class TestSchemaAndHelpers:
    def test_migration_adds_the_price_column_to_an_old_ledger(self, tmp_path):
        db = str(tmp_path / "old.db")
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("""CREATE TABLE forecast_errors (
                id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL,
                model_name TEXT NOT NULL, horizon_days INTEGER NOT NULL,
                forecast_ts TEXT NOT NULL, forecast_price REAL NOT NULL,
                actual_price REAL, squared_error REAL, forecast_lower REAL,
                forecast_upper REAL, recorded_at TEXT NOT NULL)""")
            conn.execute("INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, "
                         "forecast_price, actual_price, recorded_at) VALUES "
                         "('AAA', 'arima', 10, '2026-01-02T15:00:00+00:00', 10.0, 11.0, 'x')")
            conn.commit()
        ForecastTracker(db_path=db)
        cols = {r[1] for r in _rows(db, "PRAGMA table_info(forecast_errors)")}
        assert "actual_price_raw" in cols
        assert _rows(db, "SELECT actual_price, actual_price_raw FROM forecast_errors") == [(11.0, None)]

    def test_raw_due_price_prefers_the_due_days_naive_price(self):
        due = pd.Timestamp("2026-10-15")
        assert _raw_due_price(due, {"2026-10-15": 10.5}, 9.975) == 10.5
        assert _raw_due_price(due, {"2026-10-14": 10.4}, 9.975) == 9.975
        assert _raw_due_price(due, {}, None) is None
        assert _raw_due_price(None, {"2026-10-15": 10.5}, 9.975) == 9.975
        assert _raw_due_price(due, {"2026-10-15": -1.0}, 9.975) == 9.975

    @pytest.mark.parametrize("alias", ["", "fe"])
    @pytest.mark.parametrize("raw, total, expected", [
        (100.0, 106.0, 100.0),    # a dividend payer: the plain price
        (None, 106.0, 106.0),     # scored before the price column existed
        (16.53, 165.31, 165.31),  # 10:1 split: the raw price is in new shares
        (82.6, 165.31, 165.31),   # 2:1 split
        (1653.1, 165.31, 165.31),  # 1:10 reverse split
        (80.0, 0.0, 80.0),        # no usable total: nothing to compare with
    ])
    def test_band_actual_sql(self, alias, raw, total, expected):
        expr = band_actual_sql({"actual_price", "actual_price_raw"}, alias=alias)
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("CREATE TABLE f (actual_price REAL, actual_price_raw REAL)")
            conn.execute("INSERT INTO f VALUES (?, ?)", (total, raw))
            assert conn.execute(f"SELECT {expr} FROM f {alias}").fetchone()[0] == expected

    def test_band_actual_sql_without_the_price_column(self):
        assert band_actual_sql({"actual_price"}) == "actual_price"
        assert band_actual_sql(set()) == "actual_price"


class TestScoringWritesBothOutcomes:
    def test_due_day_naive_row_gives_the_raw_price(self, tmp_path):
        t = _tracker(tmp_path)
        _record_with_due_day_naive(t)
        plan = t.plan_actuals("DIVY", 10, AS_OF, bars=_bars(READJUSTED))
        assert sorted(plan["score"].values()) == pytest.approx([10.5, 10.5])   # total return
        assert sorted(plan["raw"].values()) == pytest.approx([10.5, 10.5])     # naive on 10-15
        t.update_actuals("DIVY", 10, None, AS_OF, bars=_bars(READJUSTED))
        (actual, raw), = _rows(t._db_path, "SELECT actual_price, actual_price_raw FROM forecast_errors "
                                           "WHERE model_name = ?", (MODEL_ARIMA,))
        assert actual == pytest.approx(10.5) and raw == pytest.approx(10.5)

    def test_without_a_due_day_naive_row_the_stored_close_is_the_price(self, tmp_path):
        """A departed symbol has no naive row on the due date: the stored
        due-date close is used. Read after a later ex-date it is lower by
        the dividend (9.975 here); the live scorer reads it the next day."""
        t = _tracker(tmp_path)
        t.record_forecasts("GONE", 10, {MODEL_ARIMA: 10.2, MODEL_NAIVE: 10.0}, AFTER_CLOSE)
        t.update_actuals("GONE", 10, None, AS_OF, bars=_bars(READJUSTED))
        got = _rows(t._db_path, "SELECT actual_price, actual_price_raw FROM forecast_errors")
        assert [(round(a, 6), round(r, 6)) for a, r in got] == [(10.5, 9.975), (10.5, 9.975)]

    def test_unscorable_rows_get_both_outcomes_and_no_error(self, tmp_path):
        t = _tracker(tmp_path)
        _record_with_due_day_naive(t)
        with closing(sqlite3.connect(t._db_path)) as conn:
            conn.execute("UPDATE forecast_errors SET unscorable_reason = ? WHERE forecast_ts = ?",
                         (UNSCORABLE_ORIGIN_BELOW_MIN, AFTER_CLOSE.isoformat()))
            conn.commit()
        detail = t.update_actuals_detail("DIVY", 10, None, AS_OF, bars=_bars(READJUSTED))
        assert detail["unscorable_actuals"] == 2
        rows = _rows(t._db_path, "SELECT actual_price_raw, squared_error FROM forecast_errors "
                                 "WHERE forecast_ts = ?", (AFTER_CLOSE.isoformat(),))
        assert [(round(r, 6), sq) for r, sq in rows] == [(10.5, None), (10.5, None)]

    def test_legacy_fallback_price_is_both_outcomes(self, tmp_path, monkeypatch):
        """With due-date lookup off (the operator opt-out) the passed price is
        the outcome; it is stored as both."""
        from settings import settings

        monkeypatch.setattr(settings, "FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED", False, raising=False)
        t = _tracker(tmp_path)
        t.record_forecasts("LEG", 10, {MODEL_ARIMA: 10.2, MODEL_NAIVE: 10.0}, AFTER_CLOSE)
        t.update_actuals("LEG", 10, 10.4, AS_OF)
        assert {(a, r) for a, r in _rows(t._db_path, "SELECT actual_price, actual_price_raw "
                                                     "FROM forecast_errors")} == {(10.4, 10.4)}


def _bdays(n, end="2026-05-01"):
    return [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end=end, periods=n)]


def _insert_mc(db, symbol, days, raw_actuals, tr_actuals, lo, hi):
    with closing(sqlite3.connect(db)) as conn:
        for day, raw, tr in zip(days, raw_actuals, tr_actuals):
            ts = f"{day}T15:00:00+00:00"
            conn.execute(
                """INSERT INTO forecast_errors
                   (symbol, model_name, horizon_days, forecast_ts, forecast_price, actual_price,
                    squared_error, forecast_lower, forecast_upper, recorded_at, forecast_day,
                    actual_price_raw)
                   VALUES (?, ?, 10, ?, 100.0, ?, 0.0, ?, ?, ?, ?, ?)""",
                (symbol, MODEL_MONTE_CARLO, ts, tr, lo, hi, ts, day, raw),
            )
        conn.commit()


class TestBandReadsThePriceScore:
    """A band that is right for the PRICE, with total-return outcomes 6%
    higher (a dividend payer): read on the price score it needs no widening;
    read on total return it would be widened for the dividend alone."""

    HALF = 0.08
    AS_OF_CAL = datetime(2026, 6, 1, 20, 0, tzinfo=timezone.utc)

    def _price_outcomes(self, n, seed):
        rng = np.random.default_rng(seed)
        return [100.0 * math.exp(e) for e in rng.normal(0.0, self.HALF / Z90, n)]

    def test_calibration_uses_the_price_score(self, tmp_path):
        t = _tracker(tmp_path)
        lo, hi = 100.0 * math.exp(-self.HALF), 100.0 * math.exp(self.HALF)
        price = self._price_outcomes(150, seed=11)
        tr = [p * math.exp(0.06) for p in price]
        _insert_mc(t._db_path, "PRICE", _bdays(150), price, tr, lo, hi)
        _insert_mc(t._db_path, "OLDROWS", _bdays(150), [None] * 150, tr, lo, hi)
        k_price = t.mc_band_calibration("PRICE", [10], as_of=self.AS_OF_CAL)["by_horizon"][10]["scale"]
        k_fallback = t.mc_band_calibration("OLDROWS", [10], as_of=self.AS_OF_CAL)["by_horizon"][10]["scale"]
        assert 1.0 <= k_price < 1.2
        # Rows with no price score fall back to actual_price (here total return).
        assert k_fallback > 1.35

    @pytest.mark.parametrize("ratio", [2.0, 10.0, 0.1])
    def test_a_split_does_not_widen_the_band(self, tmp_path, ratio):
        """The last 30 rows were scored after a split: raw prices in new shares,
        forecasts and ``actual_price`` in old ones. Same scale as without it."""
        t = _tracker(tmp_path)
        lo, hi = 100.0 * math.exp(-self.HALF), 100.0 * math.exp(self.HALF)
        price = self._price_outcomes(150, seed=11)
        split = price[:120] + [p / ratio for p in price[120:]]
        _insert_mc(t._db_path, "PLAIN", _bdays(150), price, price, lo, hi)
        _insert_mc(t._db_path, "SPLIT", _bdays(150), split, price, lo, hi)
        scale = {s: t.mc_band_calibration(s, [10], as_of=self.AS_OF_CAL)["by_horizon"][10]["scale"]
                 for s in ("PLAIN", "SPLIT")}
        assert scale["SPLIT"] == pytest.approx(scale["PLAIN"])

    def test_coverage_report_uses_the_price_score(self, tmp_path):
        t = _tracker(tmp_path)
        lo, hi = 95.0, 105.0
        now = datetime.now(timezone.utc)
        days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end=now, periods=10)]
        # Price inside the band every time; total return above it every time.
        _insert_mc(t._db_path, "COV", days, [100.0] * 10, [106.0] * 10, lo, hi)
        with closing(sqlite3.connect(t._db_path)) as conn:
            conn.execute("UPDATE forecast_errors SET forecast_ts = ?", (now.isoformat(),))
            conn.commit()
        rep = t.coverage_report("COV", 10, window_days=60, min_obs=5)
        assert rep["n"] == 10 and rep["empirical_coverage"] == pytest.approx(1.0)

    def test_observability_coverage_uses_the_price_score(self, tmp_path):
        from pilots.observability import _forecast_coverage_stats_by_symbol

        t = _tracker(tmp_path)
        now = datetime.now(timezone.utc)
        days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end=now, periods=12)]
        _insert_mc(t._db_path, "OBS", days, [100.0] * 12, [106.0] * 12, 95.0, 105.0)
        with closing(sqlite3.connect(t._db_path)) as conn:
            conn.execute("UPDATE forecast_errors SET forecast_ts = ?", (now.isoformat(),))
            conn.commit()
        out = _forecast_coverage_stats_by_symbol(t._db_path, ["OBS"], 10, 60, model_name=MODEL_MONTE_CARLO)
        assert out["OBS"]["coverage_pct"] == pytest.approx(100.0)


def _scored_without_raw(tmp_path):
    """The forecast pair (plus the due day's naive row), scored by the old
    rule: actual_price set, actual_price_raw NULL."""
    t = _tracker(tmp_path)
    _record_with_due_day_naive(t)
    with closing(sqlite3.connect(t._db_path)) as conn:
        conn.execute("UPDATE forecast_errors SET actual_price = 10.5, "
                     "squared_error = (10.5 - forecast_price) * (10.5 - forecast_price) "
                     "WHERE forecast_ts = ?", (AFTER_CLOSE.isoformat(),))
        conn.commit()
    return t


class TestRescoreFillsThePriceScore:
    def test_plan_and_apply(self, tmp_path):
        t = _scored_without_raw(tmp_path)
        plan = t.plan_rescore("DIVY", bars=_bars(READJUSTED))
        assert plan["rescore"] == {}                                   # actuals already right
        assert sorted(plan["rescore_raw"].values()) == pytest.approx([10.5, 10.5])
        assert t.apply_raw_rescore(plan["rescore_raw"]) == 2
        rows = _rows(t._db_path, "SELECT actual_price, actual_price_raw, squared_error, forecast_price "
                                 "FROM forecast_errors WHERE forecast_ts = ?", (AFTER_CLOSE.isoformat(),))
        for actual, raw, sq, fp in rows:
            assert actual == pytest.approx(10.5) and raw == pytest.approx(10.5)
            assert sq == pytest.approx((10.5 - fp) ** 2)               # untouched
        assert t.plan_rescore("DIVY", bars=_bars(READJUSTED))["rescore_raw"] == {}   # idempotent

    def test_pending_rows_are_never_touched(self, tmp_path):
        t = _tracker(tmp_path)
        _record_with_due_day_naive(t)
        assert t.apply_raw_rescore({1: 10.5, 2: 10.5}) == 0
        assert {r[0] for r in _rows(t._db_path, "SELECT actual_price_raw FROM forecast_errors")} == {None}

    def test_apply_raw_rescore_ignores_bad_prices(self, tmp_path):
        t = _scored_without_raw(tmp_path)
        assert t.apply_raw_rescore({1: float("nan"), 2: 0.0}) == 0
        assert t.apply_raw_rescore({}) == 0

    def test_script_reports_then_writes(self, tmp_path):
        t = _scored_without_raw(tmp_path)

        def loader(symbol):
            return _bars(READJUSTED)

        dry = rfl.run(t._db_path, bars_loader=loader)
        assert dry["totals"]["raw_would_fill"] == 2 and dry["totals"]["would_change"] == 0
        assert "price score to fill: 2" in rfl.render_text(dry)
        assert {r[0] for r in _rows(t._db_path, "SELECT actual_price_raw FROM forecast_errors")} == {None}
        wet = rfl.run(t._db_path, write=True, bars_loader=loader)
        assert wet["totals"]["raw_filled"] == 2 and wet["errors"] == {}
        assert {round(r[0], 6) for r in _rows(
            t._db_path, "SELECT actual_price_raw FROM forecast_errors WHERE forecast_ts = ?",
            (AFTER_CLOSE.isoformat(),))} == {10.5}
