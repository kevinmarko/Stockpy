"""
tests/test_forecast_skill_honest_n.py
=====================================
Honest-N statistics for ``scripts/forecast_skill_report.py``
(``forecasting/forecast_skill_honest_n.py`` +
``ForecastTracker.completed_rows_frame``): non-overlapping thinning, the
block-by-date view, the always-up / always-down direction baseline, the
error ratio, the gated-blend fallback share and the per-day dedup. All
synthetic ledgers (in-memory frames or a tmp SQLite); offline.
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from forecasting.forecast_skill_honest_n import (
    MIN_DATES,
    MIN_THINNED_PAIRS,
    _t_iid,
    _t_newey_west,
    build_pairs_frame,
    gated_fallback_stats,
    greedy_non_overlapping_days,
    honest_model_stats,
    honest_n_report,
)
from forecasting.forecast_tracker import (
    MODEL_ARIMA,
    MODEL_GATED_BLEND,
    MODEL_NAIVE,
    ForecastTracker,
    count_non_overlapping_outcomes,
)


def _bdays(n: int, start: str = "2026-06-01") -> list:
    return [d.strftime("%Y-%m-%d") for d in pd.bdate_range(start, periods=n)]


def _frame(rows) -> pd.DataFrame:
    """rows: (symbol, model, day, forecast_price, actual_price)."""
    return pd.DataFrame(rows, columns=["symbol", "model_name", "day", "forecast_price", "actual_price"])


def _pair_rows(symbol, day, model_price, actual, naive_price=100.0, model=MODEL_ARIMA):
    return [
        (symbol, model, day, model_price, actual),
        (symbol, MODEL_NAIVE, day, naive_price, actual),
    ]


# ---------------------------------------------------------------------------
# Thinning
# ---------------------------------------------------------------------------

class TestThinning:
    def test_greedy_days_match_the_tracker_count(self):
        days = _bdays(30)
        kept = greedy_non_overlapping_days(days, 10)
        assert [d.strftime("%Y-%m-%d") for d in kept] == [days[0], days[10], days[20]]
        assert len(kept) == count_non_overlapping_outcomes(days, 10)

    def test_overlapping_daily_forecasts_thin_to_one_per_h_days(self):
        rows = []
        for i, day in enumerate(_bdays(30)):
            # model wins on every day
            rows += _pair_rows("AAPL", day, 101.0 + 0.0 * i, 102.0)
        stats = honest_model_stats(build_pairs_frame(_frame(rows)), 10)
        assert stats["n"] == 30
        assert stats["n_dates"] == 30
        assert stats["independent_windows_approx"] == pytest.approx(3.0)
        assert stats["independent_windows_greedy"] == 3
        th = stats["thinned"]
        assert th["n"] == 3 and th["n_dates"] == 3 and th["wins"] == 3
        # 3 < MIN_THINNED_PAIRS: no win share, an honest reason instead
        assert math.isnan(th["win_share"]) and math.isnan(th["sign_test_p"])
        assert str(MIN_THINNED_PAIRS) in th["reason"]

    def test_thinning_is_per_symbol(self):
        rows = []
        for sym in [f"S{i:02d}" for i in range(12)]:
            for day in _bdays(15):
                rows += _pair_rows(sym, day, 101.0, 102.0)
        th = honest_model_stats(build_pairs_frame(_frame(rows)), 10)["thinned"]
        assert th["n"] == 24            # 12 symbols x (day 0, day 10)
        assert th["n_dates"] == 2
        assert th["win_share"] == pytest.approx(1.0)
        assert th["sign_test_p"] < 0.001  # 24 wins of 24 -- still correlated by date (see by_date)


# ---------------------------------------------------------------------------
# Block-by-date
# ---------------------------------------------------------------------------

class TestByDate:
    def _correlated_ledger(self):
        """20 symbols on 15 consecutive dates; on 9 dates the model beats
        naive on EVERY symbol, on 6 it loses on every symbol."""
        rows = []
        for j, day in enumerate(_bdays(15)):
            model_price = 101.0 if j < 9 else 90.0   # actual 102, naive 100
            for sym in [f"S{i:02d}" for i in range(20)]:
                rows += _pair_rows(sym, day, model_price, 102.0)
        return build_pairs_frame(_frame(rows))

    def test_correlated_by_date_errors_give_few_independent_windows(self):
        stats = honest_model_stats(self._correlated_ledger(), 10)
        assert stats["n"] == 300
        assert stats["n_dates"] == 15
        assert stats["independent_windows_approx"] == pytest.approx(1.5)
        assert stats["independent_windows_greedy"] == 2
        bd = stats["by_date"]
        assert bd["n_dates"] == 15
        assert (bd["model_better_dates"], bd["model_worse_dates"]) == (9, 6)
        # 9 of 15 dates is nowhere near significant ...
        assert bd["sign_test_p"] > 0.5
        # ... while the per-pair count (180 of 300) would look decisive.
        from forecasting.forecast_tracker import _binomial_two_sided_p
        assert _binomial_two_sided_p(180, 300) < 0.001
        # Non-overlapping dates: only 2, below the minimum -> NaN + reason
        bn = stats["by_date_non_overlapping"]
        assert bn["n_dates"] == 2
        assert math.isnan(bn["sign_test_p"]) and str(MIN_DATES) in bn["reason"]

    def test_too_few_dates_is_nan_with_reason(self):
        rows = []
        for day in _bdays(MIN_DATES - 1):
            rows += _pair_rows("AAPL", day, 101.0, 102.0)
        bd = honest_model_stats(build_pairs_frame(_frame(rows)), 1)["by_date"]
        assert math.isnan(bd["t_stat"]) and math.isnan(bd["sign_test_p"])
        assert math.isnan(bd["t_stat_newey_west"])
        assert bd["reason"]

    def test_newey_west_shrinks_t_on_autocorrelated_series(self):
        # smooth, persistent series with a positive mean
        x = [0.5 + math.sin(i / 4.0) for i in range(60)]
        t_iid = _t_iid(x)
        t_nw = _t_newey_west(x, 9)
        assert t_iid > 0 and t_nw > 0
        assert t_nw < t_iid

    def test_degenerate_series_is_nan(self):
        assert math.isnan(_t_iid([0.1] * 20))
        assert math.isnan(_t_newey_west([0.1] * 20, 3))


# ---------------------------------------------------------------------------
# Direction baseline
# ---------------------------------------------------------------------------

class TestDirectionBaseline:
    def test_always_down_beats_50_when_65pct_of_windows_are_down(self):
        rows = []
        for j, day in enumerate(_bdays(20)):
            actual = 95.0 if j < 13 else 105.0       # 13 of 20 down = 65%
            rows += _pair_rows("AAPL", day, 103.0, actual)  # model always predicts up
        d = honest_model_stats(build_pairs_frame(_frame(rows)), 1)["direction"]
        assert d["n"] == 20
        assert d["realized_up_fraction"] == pytest.approx(0.35)
        assert d["hit_rate"] == pytest.approx(0.35)
        assert d["always_down_hit_rate"] == pytest.approx(0.65)
        assert d["always_up_hit_rate"] == pytest.approx(0.35)
        assert d["always_down_hit_rate"] > 0.5
        assert d["edge_vs_best_constant"] == pytest.approx(-0.30)

    def test_edge_is_nan_below_min_dates(self):
        rows = []
        for day in _bdays(3):
            rows += _pair_rows("AAPL", day, 103.0, 95.0)
        d = honest_model_stats(build_pairs_frame(_frame(rows)), 1)["direction"]
        assert d["hit_rate"] == 0.0
        assert math.isnan(d["edge_vs_best_constant"]) and d["reason"]

    def test_flat_model_forecasts_excluded_from_the_direction_pairs(self):
        rows = _pair_rows("AAPL", "2026-06-01", 100.0, 105.0)  # model == naive: no direction call
        d = honest_model_stats(build_pairs_frame(_frame(rows)), 1)["direction"]
        assert d["n"] == 0 and d["realized_n"] == 1
        assert math.isnan(d["hit_rate"]) and d["reason"]


# ---------------------------------------------------------------------------
# Error ratio and gated-blend fallback
# ---------------------------------------------------------------------------

class TestErrorRatioAndFallback:
    def test_error_ratio(self):
        rows = []
        for day in _bdays(5):
            # naive error ln(102/100); model error ln(102/101)
            rows += _pair_rows("AAPL", day, 101.0, 102.0)
        s = honest_model_stats(build_pairs_frame(_frame(rows)), 1)
        assert s["error_ratio"] == pytest.approx(math.log(102 / 101) / math.log(102 / 100))
        assert s["error_ratio"] < 1

    def test_error_ratio_nan_when_naive_is_perfect(self):
        rows = _pair_rows("AAPL", "2026-06-01", 101.0, 100.0)
        s = honest_model_stats(build_pairs_frame(_frame(rows)), 1)
        assert math.isnan(s["error_ratio"]) and s["error_ratio_reason"]

    def test_sub_dollar_pairs_excluded(self):
        rows = _pair_rows("PENY", "2026-06-01", 0.6, 0.4, naive_price=0.5)
        assert build_pairs_frame(_frame(rows)).empty

    def test_gated_fallback_share(self):
        rows = []
        for j, day in enumerate(_bdays(4)):
            fell_back = j < 3
            rows.append(("AAPL", MODEL_GATED_BLEND, day, 100.0 if fell_back else 101.5, 102.0, 1 if fell_back else 0))
            rows.append(("AAPL", MODEL_NAIVE, day, 100.0, 102.0, None))
        df = pd.DataFrame(rows, columns=["symbol", "model_name", "day", "forecast_price",
                                         "actual_price", "gate_fallback"])
        g = gated_fallback_stats(df)
        assert g["n"] == 4 and g["flag_n"] == 4
        assert g["fallback_flag_share"] == pytest.approx(0.75)
        assert g["equal_to_naive_share"] == pytest.approx(0.75)

    def test_no_gated_rows_is_nan_with_reason(self):
        g = gated_fallback_stats(_frame(_pair_rows("AAPL", "2026-06-01", 101.0, 102.0)))
        assert g["n"] == 0 and math.isnan(g["fallback_flag_share"]) and g["reason"]

    def test_report_on_empty_frame(self):
        r = honest_n_report(None, 10)
        assert r["own"] == {} and r["matched"] == {} and r["reason"]


# ---------------------------------------------------------------------------
# End to end through the tracker and the script (dedup, read-only, JSON)
# ---------------------------------------------------------------------------

def _insert(db, symbol, model, h, ts, price, actual, day=None):
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, forecast_price, "
            "actual_price, squared_error, recorded_at, forecast_day) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (symbol, model, h, ts, price, actual, (actual - price) ** 2, ts, day),
        )


class TestEndToEnd:
    def test_duplicates_collapse_and_report_is_strict_json(self, tmp_path, capsys):
        from scripts import forecast_skill_report as fsr

        db = str(tmp_path / "fe.db")
        ForecastTracker(db_path=db)
        base = datetime.now(timezone.utc).replace(hour=15, minute=0, second=0, microsecond=0) - timedelta(days=30)
        # 15 legacy (NULL day) hourly duplicates of one ET day per model
        for k in range(15):
            ts = (base + timedelta(minutes=10 * k)).isoformat()
            _insert(db, "AAPL", MODEL_ARIMA, 10, ts, 101.0 + k * 0.01, 102.0)
            _insert(db, "AAPL", MODEL_NAIVE, 10, ts, 100.0, 102.0)

        report = fsr.build_report([10], window_days=365, db_path=db)
        h10 = report["horizons"][0]
        assert h10["dedup"] == {"rows_read": 30, "rows_after_collapse": 2}
        own = h10["honest"]["own"][MODEL_ARIMA]
        assert own["n"] == 1 and own["n_dates"] == 1
        # last row of the day wins (the same dedup as skill_vs_naive)
        assert own["median_abs_log_error"] == pytest.approx(abs(math.log(101.14 / 102.0)))
        assert h10["models"][MODEL_ARIMA]["n"] == 1

        assert fsr.main(["--db", db, "--horizon", "10", "--window-days", "365", "--json"]) == 0
        out = capsys.readouterr().out

        def _reject(c):
            raise ValueError(f"non-strict JSON constant {c}")

        parsed = json.loads(out, parse_constant=_reject)
        assert parsed["horizons"][0]["honest"]["matched"][MODEL_ARIMA]["thinned"]["win_share"] is None

        assert fsr.main(["--db", db, "--horizon", "10", "--window-days", "365", "--non-overlapping"]) == 0
        text = capsys.readouterr().out
        assert "HONEST N" in text and "always up" in text and "NON-OVERLAPPING" in text
        assert "28 duplicate" in text  # 30 rows read, 2 kept (arima + naive)

    def test_report_never_writes_the_ledger(self, tmp_path):
        from scripts import forecast_skill_report as fsr

        db = str(tmp_path / "ro.db")
        ForecastTracker(db_path=db)
        ts = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
        _insert(db, "AAPL", MODEL_ARIMA, 10, ts, 101.0, 102.0)
        _insert(db, "AAPL", MODEL_NAIVE, 10, ts, 100.0, 102.0)
        with sqlite3.connect(db) as conn:
            before = conn.execute("SELECT * FROM forecast_errors ORDER BY id").fetchall()
        fsr.build_report([10, 30], window_days=365, db_path=db)
        with sqlite3.connect(db) as conn:
            after = conn.execute("SELECT * FROM forecast_errors ORDER BY id").fetchall()
        assert before == after

    def test_no_honest_flag_drops_the_block(self, tmp_path):
        from scripts import forecast_skill_report as fsr

        db = str(tmp_path / "n.db")
        ForecastTracker(db_path=db)
        report = fsr.build_report([10], window_days=365, db_path=db, honest=False)
        assert "honest" not in report["horizons"][0]

    def test_empty_ledger_degrades(self, tmp_path):
        from scripts import forecast_skill_report as fsr

        db = str(tmp_path / "e.db")
        ForecastTracker(db_path=db)
        report = fsr.build_report([10], window_days=365, db_path=db)
        honest = report["horizons"][0]["honest"]
        assert honest["own"] == {} and honest["reason"]
        assert "nothing to score" in fsr.render_text(report)
