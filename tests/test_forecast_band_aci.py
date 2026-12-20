"""
Adaptive Conformal Inference for the Monte Carlo band (report-only):
``forecasting/forecast_band_aci.py`` and ``scripts/forecast_skill_report.py --aci``.

Pins: no lookahead (perturbing every outcome due on or after day t leaves
alpha and the ACI scale bit-identical up to t), the alpha recursion's floor
and cap, honest ``None`` on too little data, near-nominal coverage on a
calibrated stream, the ``standardized_abs_band_error`` extraction, and the
script path on a temp ledger (read-only).
"""
from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from forecasting.forecast_band_aci import (
    ACI_ALPHA_CAP,
    ACI_ALPHA_FLOOR,
    aci_band_report,
    aci_path,
)
from forecasting.forecast_tracker import (
    MC_BAND_CALIBRATION_MIN_ROWS,
    MODEL_MONTE_CARLO,
    ForecastTracker,
    compute_band_scale,
    standardized_abs_band_error,
)

Z90 = 1.6448536269514722
HALF_WIDTH = 0.08


def _stream(n_days=300, n_sym=3, horizon=5, err_mult=1.0, seed=0, recorded_scale=None,
            start="2025-01-02"):
    """Pooled rows: ``n_sym`` symbols, one forecast per business day, raw band
    ``100 * exp(+-HALF_WIDTH)`` widened by ``recorded_scale`` (as published),
    realized log error ``err_mult`` times what the raw band implies."""
    rng = np.random.default_rng(seed)
    days = pd.bdate_range(start, periods=n_days)
    sigma_h = HALF_WIDTH / Z90
    k = 1.0 if recorded_scale is None else float(recorded_scale)
    rows = []
    for d in days:
        for s in range(n_sym):
            e = rng.normal(0.0, sigma_h * err_mult)
            rows.append({
                "symbol": f"S{s}", "forecast_day": d.strftime("%Y-%m-%d"),
                "actual": 100.0 * math.exp(e),
                "lower": 100.0 * math.exp(-HALF_WIDTH * k),
                "upper": 100.0 * math.exp(HALF_WIDTH * k),
                "band_scale": recorded_scale,
            })
    return pd.DataFrame(rows), horizon


# ---------------------------------------------------------------------------
# helper extraction keeps compute_band_scale bit-identical
# ---------------------------------------------------------------------------
class TestStandardizedError:
    def test_matches_the_inline_formula(self):
        row = (105.0, 92.0, 108.0, 1.5)
        w = (math.log(108.0) - math.log(92.0)) / 2
        c = (math.log(108.0) + math.log(92.0)) / 2
        assert standardized_abs_band_error(row, Z90) == abs(1.5 * Z90 * (math.log(105.0) - c) / w)

    @pytest.mark.parametrize("bad", [(1, 2), (100.0, 110.0, 90.0, None), (100.0, -1.0, 2.0, None),
                                     (float("nan"), 90.0, 110.0, None), (100.0, 90.0, 110.0, 0.0),
                                     (100.0, 100.0, 100.0, None), ("x", 90.0, 110.0, None)])
    def test_unusable_rows_are_none(self, bad):
        assert standardized_abs_band_error(bad, Z90) is None

    def test_compute_band_scale_unchanged(self):
        """Bit-identical to the pre-extraction inline loop (copied verbatim)."""
        import statistics

        def _reference(rows, nominal_coverage=0.90, max_scale=3.0):
            z = statistics.NormalDist().inv_cdf(0.5 + float(nominal_coverage) / 2.0)
            errs = []
            for row in rows or ():
                try:
                    actual, lo, hi, scale = row
                    actual, lo, hi = float(actual), float(lo), float(hi)
                    k_row = 1.0 if scale is None else float(scale)
                except (TypeError, ValueError):
                    continue
                if not all(math.isfinite(v) and v > 0 for v in (actual, lo, hi, k_row)):
                    continue
                if hi <= lo:
                    continue
                w = (math.log(hi) - math.log(lo)) / 2.0
                if w < 1e-12:
                    continue
                c = (math.log(hi) + math.log(lo)) / 2.0
                errs.append(abs(k_row * z * (math.log(actual) - c) / w))
            if not errs:
                return None, 0
            errs.sort()
            pos = (len(errs) - 1) * float(nominal_coverage)
            i = int(math.floor(pos))
            j = min(i + 1, len(errs) - 1)
            q = errs[i] + (errs[j] - errs[i]) * (pos - i)
            return min(float(max_scale), max(1.0, q / z)), len(errs)

        for seed, mult, k in ((11, 1.7, None), (12, 0.5, 1.4), (13, 4.0, 2.0)):
            df, _ = _stream(n_days=200, err_mult=mult, seed=seed, recorded_scale=k)
            rows = list(zip(df["actual"], df["lower"], df["upper"], df["band_scale"]))
            rows += [(1, 2), (100.0, 110.0, 90.0, None), ("x", 1.0, 2.0, None), (100.0, 90.0, 110.0, 0.0)]
            assert compute_band_scale(rows) == _reference(rows)
        assert compute_band_scale([]) == _reference([])


# ---------------------------------------------------------------------------
# (a) lookahead perturbation
# ---------------------------------------------------------------------------
class TestNoLookahead:
    @pytest.mark.parametrize("cut_index", [80, 150, 260])
    def test_future_outcomes_do_not_move_alpha_or_scale(self, cut_index):
        df, h = _stream(n_days=300, err_mult=1.4, seed=3)
        base = aci_path(df, h)
        t = pd.Timestamp(sorted(df["forecast_day"].unique())[cut_index])
        due = pd.to_datetime(df["forecast_day"]) + pd.offsets.BDay(h)
        mutated = df.copy()
        rng = np.random.default_rng(99)
        future = due >= t
        assert future.any() and (~future).any()
        mutated.loc[future, "actual"] = mutated.loc[future, "actual"] * np.exp(rng.normal(0, 0.5, future.sum()))
        pert = aci_path(mutated, h)
        upto = base["day"] <= t
        assert upto.sum() == cut_index + 1
        b, p = base[upto].reset_index(drop=True), pert[upto.to_numpy()].reset_index(drop=True)
        assert b["alpha"].to_numpy().tobytes() == p["alpha"].to_numpy().tobytes()
        assert b["scale"].to_numpy().tobytes() == p["scale"].to_numpy().tobytes()
        # and the perturbation does move later days (the test has teeth)
        later = ~upto
        assert not np.array_equal(base.loc[later, "alpha"].to_numpy(), pert.loc[later.to_numpy(), "alpha"].to_numpy())


# ---------------------------------------------------------------------------
# (b) floor / cap
# ---------------------------------------------------------------------------
class TestAlphaBounds:
    def test_constant_misses_drive_alpha_to_the_floor(self):
        # Errors 10x the band: even the capped (3x) ACI band misses nearly every time.
        df, h = _stream(n_days=400, err_mult=10.0, seed=5)
        path = aci_path(df, h, gamma=0.05)
        assert path["alpha"].iloc[-1] == pytest.approx(ACI_ALPHA_FLOOR)
        assert path["alpha"].min() >= ACI_ALPHA_FLOOR

    def test_constant_hits_drive_alpha_to_the_cap(self):
        # Every outcome lands exactly on the band centre: e == 0, never a miss.
        df, h = _stream(n_days=400, err_mult=0.0, seed=6)
        path = aci_path(df, h, gamma=0.05)
        assert path["alpha"].iloc[-1] == pytest.approx(ACI_ALPHA_CAP)
        assert path["alpha"].max() <= ACI_ALPHA_CAP
        assert np.all(np.diff(path["alpha"].to_numpy()) >= 0)

    def test_no_feedback_keeps_alpha(self):
        df, h = _stream(n_days=3, seed=1)
        path = aci_path(df, h)
        assert (path["alpha"] == 0.10).all() and (path["n_feedback"] == 0).all()


# ---------------------------------------------------------------------------
# (c) honest None
# ---------------------------------------------------------------------------
class TestInsufficientData:
    def test_empty_input(self):
        res = aci_band_report([], 10)
        assert res["coverage_aci"] is None and res["final_alpha"] is None
        assert res["reason"].startswith("insufficient_rows")

    def test_too_few_rows(self):
        df, h = _stream(n_days=5, n_sym=2)
        res = aci_band_report(df, h)
        assert res["n_rows"] == 10 and res["coverage_raw"] is None
        assert "insufficient_rows" in res["reason"]

    def test_enough_rows_but_no_aci_band_yet(self):
        # 45 rows on one day: nothing matured before it, so ACI never had a band.
        df, h = _stream(n_days=1, n_sym=MC_BAND_CALIBRATION_MIN_ROWS + 5)
        res = aci_band_report(df, h)
        assert res["n_rows"] == MC_BAND_CALIBRATION_MIN_ROWS + 5 and res["n"] == 0
        assert res["coverage_aci"] is None and "insufficient_aci_rows" in res["reason"]

    def test_invalid_parameters(self):
        df, h = _stream(n_days=100)
        assert aci_band_report(df, h, alpha=0.0)["reason"] == "invalid_parameters"
        assert aci_band_report(df, h, gamma=-1.0)["reason"] == "invalid_parameters"
        assert aci_path(df, h, alpha=1.5).empty

    def test_malformed_input_does_not_raise(self):
        res = aci_band_report(pd.DataFrame({"x": [1, 2]}), 10)
        assert res["coverage_aci"] is None and res["reason"]


# ---------------------------------------------------------------------------
# (d) calibrated stream
# ---------------------------------------------------------------------------
class TestCoverage:
    def test_well_calibrated_stream_near_nominal(self):
        df, h = _stream(n_days=500, n_sym=4, err_mult=1.0, seed=21)
        res = aci_band_report(df, h)
        assert res["reason"] is None
        assert res["coverage_aci"] == pytest.approx(0.90, abs=0.03)
        assert res["coverage_raw"] == pytest.approx(0.90, abs=0.03)
        assert 0.05 < res["final_alpha"] < 0.15
        assert res["n_eff"] >= 1 and res["n"] <= res["n_rows"]

    def test_undercovering_band_is_repaired_by_aci(self):
        # Errors 1.8x the band (the live h=30 shape): raw covers ~0.53.
        df, h = _stream(n_days=500, n_sym=4, err_mult=1.8, seed=22)
        res = aci_band_report(df, h)
        assert res["coverage_raw"] < 0.65
        assert res["coverage_aci"] == pytest.approx(0.90, abs=0.04)
        assert res["mean_aci_scale"] > 1.5

    def test_published_coverage_uses_recorded_scale(self):
        # Published at 1.8x on errors 1.8x the raw band -> published ~90%, raw ~53%.
        df, h = _stream(n_days=400, n_sym=3, err_mult=1.8, seed=23, recorded_scale=1.8)
        res = aci_band_report(df, h)
        assert res["coverage_published"] == pytest.approx(0.90, abs=0.03)
        assert res["coverage_raw"] < 0.65
        assert res["mean_published_scale"] == pytest.approx(1.8)


# ---------------------------------------------------------------------------
# (e) the script on a temp ledger
# ---------------------------------------------------------------------------
def _seed_ledger(db, n_days=120, horizon=10, err_mult=1.6, scale=1.3):
    ForecastTracker(db_path=db)
    rng = np.random.default_rng(7)
    end = datetime.now(timezone.utc) - timedelta(days=30)
    days = pd.bdate_range(end=end.date(), periods=n_days)
    sigma_h = HALF_WIDTH / Z90
    with closing(sqlite3.connect(db)) as conn, conn:
        for d in days:
            for sym in ("AAA", "BBB"):
                ts = f"{d.strftime('%Y-%m-%d')}T15:00:00+00:00"
                lo, hi = 100.0 * math.exp(-HALF_WIDTH * scale), 100.0 * math.exp(HALF_WIDTH * scale)
                a = 100.0 * math.exp(rng.normal(0, sigma_h * err_mult))
                conn.execute(
                    """INSERT INTO forecast_errors
                       (symbol, model_name, horizon_days, forecast_ts, forecast_price,
                        actual_price, squared_error, forecast_lower, forecast_upper,
                        recorded_at, forecast_day, band_scale)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (sym, MODEL_MONTE_CARLO, horizon, ts, 100.0, a, (a - 100.0) ** 2, lo, hi, ts,
                     d.strftime("%Y-%m-%d"), scale),
                )
    return days


class TestScript:
    def test_aci_report_runs_and_is_read_only(self, tmp_path, capsys):
        from scripts import forecast_skill_report as fsr

        db = str(tmp_path / "aci.db")
        _seed_ledger(db)
        with closing(sqlite3.connect(db)) as conn:
            before = conn.execute("SELECT * FROM forecast_errors ORDER BY id").fetchall()

        report = fsr.build_aci_report([10, 30], window_days=365, db_path=db)
        h10, h30 = report["horizons"]
        assert h10["rows_read"] == 240 and h10["reason"] is None
        assert h10["n"] > 0 and 0.0 <= h10["coverage_aci"] <= 1.0
        assert h10["mean_published_scale"] == pytest.approx(1.3)
        assert h30["rows_read"] == 0 and h30["coverage_aci"] is None and h30["reason"]

        assert fsr.main(["--db", db, "--aci", "--horizon", "10", "--horizon", "30",
                         "--window-days", "365", "--json"]) == 0

        def _reject(c):
            raise ValueError(f"non-strict JSON constant {c}")

        parsed = json.loads(capsys.readouterr().out, parse_constant=_reject)
        assert parsed["horizons"][0]["horizon_days"] == 10 and parsed["gamma"] == 0.005

        assert fsr.main(["--db", db, "--aci", "--horizon", "10", "--horizon", "30",
                         "--window-days", "365"]) == 0
        text = capsys.readouterr().out
        assert "ACI" in text and "report-only" in text and "n/a" in text

        with closing(sqlite3.connect(db)) as conn:
            after = conn.execute("SELECT * FROM forecast_errors ORDER BY id").fetchall()
        assert before == after

    def test_duplicate_days_collapse_to_last_row(self, tmp_path):
        db = str(tmp_path / "dup.db")
        ForecastTracker(db_path=db)
        ts = (datetime.now(timezone.utc) - timedelta(days=40)).replace(microsecond=0)
        day = ts.strftime("%Y-%m-%d")
        with closing(sqlite3.connect(db)) as conn, conn:
            for a in (101.0, 99.0):
                conn.execute(
                    """INSERT INTO forecast_errors
                       (symbol, model_name, horizon_days, forecast_ts, forecast_price, actual_price,
                        squared_error, forecast_lower, forecast_upper, recorded_at, forecast_day)
                       VALUES ('AAA', ?, 10, ?, 100.0, ?, 1.0, 90.0, 110.0, ?, ?)""",
                    (MODEL_MONTE_CARLO, ts.isoformat(), a, ts.isoformat(), day),
                )
        read = ForecastTracker(db_path=db, readonly=True).mc_band_rows_frame(10, 365)
        assert read["raw_rows"] == 2
        frame = read["frame"]
        assert len(frame) == 1 and frame["actual"].iloc[0] == 99.0
        assert frame["band_scale"].isna().all()
