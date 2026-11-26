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

import numpy as np

from forecasting.forecast_skill_honest_n import (
    HAC_MIN_DATES_PER_H,
    MIN_DATES,
    MIN_THINNED_PAIRS,
    _t_iid,
    _t_newey_west,
    build_pairs_frame,
    gated_fallback_stats,
    greedy_non_overlapping_days,
    har_t_test,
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


    def test_win_share_excludes_ties_and_reports_them(self):
        rows = []
        days = _bdays(1)
        syms = [f"S{i:02d}" for i in range(16)]
        for i, sym in enumerate(syms):
            # 4 wins, 4 losses, 8 ties (model == naive, like gated_blend fallback)
            price = 101.0 if i < 4 else (98.0 if i < 8 else 100.0)
            rows += _pair_rows(sym, days[0], price, 102.0)
        th = honest_model_stats(build_pairs_frame(_frame(rows)), 10)["thinned"]
        assert (th["wins"], th["losses"], th["ties"]) == (4, 4, 8)
        assert th["win_share"] == pytest.approx(0.5)  # not 4/16 = 25%
        assert th["sign_test_p"] == pytest.approx(1.0)

    def test_all_ties_is_nan_with_reason(self):
        rows = []
        for i in range(MIN_THINNED_PAIRS + 2):
            rows += _pair_rows(f"S{i:02d}", "2026-06-01", 100.0, 102.0)
        th = honest_model_stats(build_pairs_frame(_frame(rows)), 10)["thinned"]
        assert th["ties"] == MIN_THINNED_PAIRS + 2
        assert math.isnan(th["win_share"]) and "ties" in th["reason"]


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
        # 9 of 15 dates is nowhere near significant even before the overlap
        # correction (and the all-dates sign test is only exposed under an
        # explicit "overlapping" name: consecutive dates share h-1 days) ...
        assert "sign_test_p" not in bd
        assert bd["sign_test_p_overlapping"] > 0.5
        # 15 dates < 4h = 40: no overlap-robust test, an honest reason instead
        assert math.isnan(bd["hac_t"]) and math.isnan(bd["hac_p"]) and "40" in bd["hac_reason"]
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
        assert math.isnan(bd["t_stat_iid_overlapping"]) and math.isnan(bd["sign_test_p_overlapping"])
        assert math.isnan(bd["hac_t"]) and math.isnan(bd["hac_p"])
        assert bd["reason"] and bd["hac_reason"]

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
        r = har_t_test([0.1] * 40, 5)
        assert math.isnan(r["t"]) and math.isnan(r["p"]) and r["reason"]


class TestHarTest:
    def test_needs_4h_dates(self):
        h = 5
        x = list(np.random.default_rng(0).standard_normal(HAC_MIN_DATES_PER_H * h - 1))
        r = har_t_test(x, h)
        assert math.isnan(r["t"]) and math.isnan(r["p"]) and str(HAC_MIN_DATES_PER_H * h) in r["reason"]
        r = har_t_test(x + [0.3], h)
        assert r["reason"] is None and r["dof"] == 2
        assert math.isfinite(r["t"]) and 0.0 <= r["p"] <= 1.0

    def test_min_dates_floor_applies_for_short_horizons(self):
        r = har_t_test([0.1, -0.2, 0.3, 0.05, -0.1], 1)  # 5 < MIN_DATES even though >= 4h
        assert math.isnan(r["p"]) and str(MIN_DATES) in r["reason"]

    def test_detects_a_large_mean(self):
        rng = np.random.default_rng(3)
        h, n = 5, 60
        e = rng.standard_normal(n + h - 1)
        x = np.convolve(e, np.ones(h), "valid")[:n] / h + 2.0
        r = har_t_test(list(x), h)
        assert r["t"] > 0 and r["p"] < 0.01

    def test_null_size_near_nominal_on_overlapping_outcomes(self):
        # Overlapping h-sums of iid noise (MA(h-1)), the structure daily
        # origins of an h-day forecast have under "no skill". Seeded.
        rng = np.random.default_rng(20261125)
        reps = 600
        for h, n in ((5, 20), (10, 40)):
            har_rej = nw_rej = 0
            for _ in range(reps):
                e = rng.standard_normal(n + h - 1)
                x = list(np.convolve(e, np.ones(h), "valid")[:n])
                har_rej += har_t_test(x, h)["p"] < 0.05
                nw_rej += abs(_t_newey_west(x, h - 1)) > 1.96
            har_rate, nw_rate = har_rej / reps, nw_rej / reps
            # 600 draws: binomial sd at 5% is ~0.9pp; band allows small-sample slack
            assert 0.02 <= har_rate <= 0.09, (h, n, har_rate)
            # the estimator it replaced over-rejects several-fold
            assert nw_rate > 0.15, (h, n, nw_rate)

    def test_by_date_block_reports_har_when_enough_dates(self):
        rows = []
        rng = np.random.default_rng(7)
        for day in _bdays(45):
            rows += _pair_rows("AAPL", day, float(100.0 + rng.normal(0, 2)), 102.0)
        bd = honest_model_stats(build_pairs_frame(_frame(rows)), 10)["by_date"]
        assert bd["hac_reason"] is None and bd["hac_dof"] == 2
        assert math.isfinite(bd["hac_t"]) and 0.0 <= bd["hac_p"] <= 1.0
        assert bd["hac_method"].startswith("EWC")


class TestReportTableOrder:
    def test_tiny_n_rows_do_not_top_the_sort(self):
        from scripts import forecast_skill_report as fsr

        rows = []
        for day in _bdays(MIN_DATES + 2):
            rows += _pair_rows("AAPL", day, 101.0, 102.0, model="big")
        for day in _bdays(2):
            rows += _pair_rows("AAPL", day, 101.99, 102.0, model="tiny")
        rep = honest_n_report(_frame(rows), 1)
        assert math.isnan(rep["own"]["tiny"]["error_ratio"])
        text = "\n".join(fsr._honest_lines({"horizon_days": 1, "honest": rep}))
        table = [ln.split()[0] for ln in text.splitlines() if ln.strip().startswith(("big", "tiny"))]
        assert table[0] == "big" and table[1] == "tiny"
        assert "HAR p" in text and "ties" in text and "date p" not in text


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

    def test_edge_gated_on_non_overlapping_dates_not_raw_dates(self):
        # 15 consecutive daily origins of a 10-day forecast: 15 distinct dates
        # (>= MIN_DATES) but only 2 independent windows -> no edge.
        rows = []
        for day in _bdays(15):
            rows += _pair_rows("AAPL", day, 103.0, 95.0)
        d = honest_model_stats(build_pairs_frame(_frame(rows)), 10)["direction"]
        assert d["n_dates"] == 15 >= MIN_DATES
        assert d["n_dates_non_overlapping"] == 2
        assert math.isnan(d["edge_vs_best_constant"]) and "non-overlapping" in d["reason"]
        # Same pairs at h=1: 15 independent windows -> edge reported.
        d1 = honest_model_stats(build_pairs_frame(_frame(rows)), 1)["direction"]
        assert d1["n_dates_non_overlapping"] == 15
        assert d1["edge_vs_best_constant"] == pytest.approx(-1.0)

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
        for day in _bdays(MIN_DATES + 2):
            # naive error ln(102/100); model error ln(102/101)
            rows += _pair_rows("AAPL", day, 101.0, 102.0)
        s = honest_model_stats(build_pairs_frame(_frame(rows)), 1)
        assert s["error_ratio"] == pytest.approx(math.log(102 / 101) / math.log(102 / 100))
        assert s["error_ratio"] < 1

    def test_error_ratio_nan_when_naive_is_perfect(self):
        rows = []
        for day in _bdays(MIN_DATES + 2):
            rows += _pair_rows("AAPL", day, 101.0, 100.0)
        s = honest_model_stats(build_pairs_frame(_frame(rows)), 1)
        assert math.isnan(s["error_ratio"]) and "naive" in s["error_ratio_reason"]

    def test_error_ratio_nan_below_min_dates(self):
        # A great-looking ratio on a handful of dates is not reported
        # (it would otherwise top the table, which sorts on it).
        rows = []
        for sym in ("AAA", "BBB", "CCC"):
            for day in _bdays(3):
                rows += _pair_rows(sym, day, 101.9, 102.0)
        s = honest_model_stats(build_pairs_frame(_frame(rows)), 1)
        assert s["median_abs_log_error"] < s["naive_median_abs_log_error"]
        assert math.isnan(s["error_ratio"]) and str(MIN_DATES) in s["error_ratio_reason"]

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

    def test_library_builder_takes_an_injected_tracker(self, tmp_path):
        """Moved 2026-11-26: forecasting.forecast_skill_report.build_report is the
        builder (the Diagnostics bench injects a tracker); the script delegates."""
        from forecasting import forecast_skill_report as lib
        from scripts import forecast_skill_report as fsr

        db = str(tmp_path / "lib.db")
        ForecastTracker(db_path=db)
        base = datetime.now(timezone.utc) - timedelta(days=60)
        for k in range(12):
            ts = (base + timedelta(days=k)).isoformat()
            _insert(db, "AAPL", MODEL_ARIMA, 10, ts, 101.0, 102.0)
            _insert(db, "AAPL", MODEL_NAIVE, 10, ts, 100.0, 102.0)
        tracker = ForecastTracker(db_path=db, readonly=True)
        injected = lib.build_report([10], window_days=365, tracker=tracker)
        via_script = fsr.build_report([10], window_days=365, db_path=db)
        assert json.dumps(lib.json_safe(injected), sort_keys=True, default=str) == \
            json.dumps(lib.json_safe(via_script), sort_keys=True, default=str)
        assert injected["horizons"][0]["honest"]["matched"][MODEL_ARIMA]["n_dates"] == 12
        assert lib.json_safe({"x": (float("nan"), 2.0)}) == {"x": [None, 2.0]}
        assert fsr._json_safe([float("inf")]) == [None]


class TestHonestForHorizonPatchTarget:
    """``build_report`` lives in ``forecasting.forecast_skill_report`` and calls that
    module's own ``honest_for_horizon``: patching the script's ``_honest_for_horizon``
    wrapper is silently bypassed. A test must patch the library function."""

    def _db(self, tmp_path):
        db = str(tmp_path / "patch.db")
        ForecastTracker(db_path=db)
        return db

    def test_patching_the_library_function_is_exercised(self, tmp_path, monkeypatch):
        from forecasting import forecast_skill_report as lib
        from scripts import forecast_skill_report as fsr

        seen = []

        def fake(tracker, h, window, matched, min_price):
            seen.append(h)
            return {"dedup": {"rows_read": 7, "rows_after_collapse": 3}, "honest": {"reason": "patched"}}

        monkeypatch.setattr(lib, "honest_for_horizon", fake)
        report = fsr.build_report([10, 30], window_days=365, db_path=self._db(tmp_path))
        assert seen == [10, 30]
        assert all(h["honest"] == {"reason": "patched"} and h["dedup"]["rows_read"] == 7
                   for h in report["horizons"])

    def test_patching_the_script_copy_is_bypassed(self, tmp_path, monkeypatch):
        from scripts import forecast_skill_report as fsr

        monkeypatch.setattr(fsr, "_honest_for_horizon",
                            lambda *a, **k: pytest.fail("the script wrapper is not on the build_report path"))
        report = fsr.build_report([10], window_days=365, db_path=self._db(tmp_path))
        assert report["horizons"][0]["honest"]["reason"] != "patched"
