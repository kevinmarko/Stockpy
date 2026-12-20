"""
tests/test_forecast_mc_band_calibration.py
==========================================
Monte Carlo 90% band fixes (2026-11-25, see
``docs/known_issues/forecast_mc_band_undercoverage_2026_11.md``).

On the live ledger the band held 79% of 10-day and 68% of 30-day outcomes
(72% / 62% on names yielding 6% or more). Two causes, two fixes:

1. **Dividend drift.** The history is dividend-ADJUSTED (a total-return
   series), but the band's scored outcome is the PRICE (``actual_price_raw``,
   #1412), which drops on every ex-dividend date.
   ``ForecastingEngine.dividend_daily_log_drift`` turns the dashboard's
   ``Div Yield`` into the daily log drift, and ``run_monte_carlo(
   band_log_shift=-d*h)`` moves only the band down by it. The Monte Carlo
   mean and median stay on the total-return drift, because the point forecast
   is scored on total return (``actual_price``, #1376) like every other model.
2. **Band too thin.** ``ForecastTracker.mc_band_calibration`` /
   ``compute_band_scale`` widen each symbol's band by the factor its own past
   (matured, no-lookahead) misses call for; ``run_monte_carlo(band_scale=)``
   applies it around the simulated median.

The simulation tests at the bottom are the coverage evidence: on synthetic
histories the fixed band holds ~90% of outcomes for a dividend payer and a
non-payer alike, and the calibration restores ~90% out of sample where the
raw band held ~70%.
"""

import math
import os
import sqlite3
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

import forecasting_engine
from forecasting.forecast_tracker import (
    MC_BAND_CALIBRATION_MAX_SCALE,
    MODEL_MONTE_CARLO,
    ForecastTracker,
    band_calibration_lookback_days,
    compute_band_scale,
)
from forecasting_engine import ForecastingEngine

Z90 = 1.6448536269514722  # standard-normal quantile for a two-sided 90% band


@pytest.fixture
def engine():
    return ForecastingEngine()


def _make_tracker(tmp_path) -> ForecastTracker:
    return ForecastTracker(db_path=os.path.join(str(tmp_path), "mc_band_calibration.db"))


def _insert_matured_mc_rows(db_path, symbol, horizon, days, actuals, lowers, uppers, scales=None):
    """Write matured monte_carlo rows straight into a TEMP ledger (the tests'
    own tmp_path DB -- never a live one)."""
    scales = scales if scales is not None else [None] * len(days)
    conn = sqlite3.connect(db_path)
    try:
        for day, a, lo, hi, k in zip(days, actuals, lowers, uppers, scales):
            ts = f"{day}T15:00:00+00:00"
            conn.execute(
                """INSERT INTO forecast_errors
                   (symbol, model_name, horizon_days, forecast_ts, forecast_price,
                    actual_price, squared_error, forecast_lower, forecast_upper,
                    recorded_at, forecast_day, band_scale)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (symbol, MODEL_MONTE_CARLO, horizon, ts, math.sqrt(lo * hi), a,
                 (a - math.sqrt(lo * hi)) ** 2, lo, hi, ts, day, k),
            )
        conn.commit()
    finally:
        conn.close()


def _gaussian_rows(n, err_mult, seed, half_width=0.08, scale_recorded=None):
    """Matured rows whose band is ``median*exp(+-half_width)`` and whose
    realized log error is ``err_mult`` times what the band implies."""
    rng = np.random.default_rng(seed)
    sigma_h = half_width / Z90
    med = 100.0
    rows = []
    for e in rng.normal(0.0, sigma_h * err_mult, n):
        rows.append((med * math.exp(e), med * math.exp(-half_width),
                     med * math.exp(half_width), scale_recorded))
    return rows


# ---------------------------------------------------------------------------
# 1. Dividend drift helper
# ---------------------------------------------------------------------------
class TestDividendDailyLogDrift:
    def test_twenty_percent_yield(self):
        assert ForecastingEngine.dividend_daily_log_drift(0.20) == pytest.approx(math.log(1.2) / 252.0)

    def test_measured_non_payer_is_exactly_zero(self):
        assert ForecastingEngine.dividend_daily_log_drift(0.0) == 0.0

    @pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), -0.01, 1.0, 2.5, "x", True])
    def test_unknown_or_implausible_yield_is_none(self, bad):
        # None = "unknown, leave the drift alone" -- never a made-up yield.
        assert ForecastingEngine.dividend_daily_log_drift(bad) is None

    def test_numeric_string_is_accepted(self):
        assert ForecastingEngine.dividend_daily_log_drift("0.05") == pytest.approx(math.log(1.05) / 252.0)


class TestGenerateForecastPriceBandTotalReturnPoint:
    """``generate_forecast`` keeps the Monte Carlo drift (so its mean and
    median) on the shrunk total-return drift, and moves only the band down by
    the dividend over the horizon when the row carries ``Div Yield``."""

    @staticmethod
    def _history(n=25, seed=3):
        rng = np.random.default_rng(seed)
        closes = 50.0 * np.exp(np.cumsum(rng.normal(0.004, 0.01, n)))
        return pd.Series(closes, index=pd.date_range("2025-01-01", periods=n, freq="B"), name="Close")

    def _captured_calls(self, engine, monkeypatch, row):
        seen = []
        real = engine.run_monte_carlo

        def spy(start_price, mu, sigma, *a, **k):
            seen.append((mu, k.get("days_forward", a[0] if a else None), k.get("band_log_shift")))
            return real(start_price, mu, sigma, *a, **k)

        monkeypatch.setattr(engine, "run_monte_carlo", spy)
        hist = self._history()
        engine.generate_forecast(row, float(hist.iloc[-1]), hist, persist=False)
        return seen, hist

    def _expected_mu(self, hist):
        r = np.log(hist / hist.shift(1)).dropna()
        return ForecastingEngine.shrink_drift(float(r.mean()), float(r.std()), len(r))

    def test_dividend_yield_moves_only_the_band(self, engine, monkeypatch):
        seen, hist = self._captured_calls(engine, monkeypatch, {"Symbol": "DIVX", "Div Yield": 0.12})
        assert seen, "run_monte_carlo was never called"
        want_mu = self._expected_mu(hist)
        d = math.log(1.12) / 252.0
        for mu, h, shift in seen:
            assert mu == pytest.approx(want_mu, rel=1e-12, abs=1e-15)  # point stays total return
            assert shift == pytest.approx(-d * h, rel=1e-12)

    def test_missing_yield_keeps_drift_and_band(self, engine, monkeypatch):
        seen, hist = self._captured_calls(engine, monkeypatch, {"Symbol": "NODIV"})
        want = self._expected_mu(hist)
        assert seen and all(m == pytest.approx(want, rel=1e-12, abs=1e-15) and s is None for m, _, s in seen)

    def test_nan_yield_keeps_drift_and_band(self, engine, monkeypatch):
        seen, hist = self._captured_calls(engine, monkeypatch, {"Symbol": "NANY", "Div Yield": float("nan")})
        want = self._expected_mu(hist)
        assert seen and all(m == pytest.approx(want, rel=1e-12, abs=1e-15) and s is None for m, _, s in seen)

    def test_measured_non_payer_gets_no_shift(self, engine, monkeypatch):
        seen, _ = self._captured_calls(engine, monkeypatch, {"Symbol": "ZERO", "Div Yield": 0.0})
        assert seen and all(s is None for _, _, s in seen)

    def test_flag_off_restores_the_total_return_band(self, engine, monkeypatch):
        monkeypatch.setattr(forecasting_engine, "MC_DIVIDEND_DRIFT_ENABLED", False)
        seen, hist = self._captured_calls(engine, monkeypatch, {"Symbol": "DIVX", "Div Yield": 0.12})
        want = self._expected_mu(hist)
        assert seen and all(m == pytest.approx(want, rel=1e-12, abs=1e-15) and s is None for m, _, s in seen)

    def test_published_point_is_total_return_and_band_is_price(self, engine, monkeypatch):
        """End to end on the published keys: with the same seed, a 12%
        yielder's Monte Carlo point equals the non-payer's (both total
        return), while its band sits exp(-d*h) lower."""
        from settings import settings as _settings
        monkeypatch.setattr(_settings, "FORECAST_MC_RANDOM_SEED", 5, raising=False)
        hist = self._history()
        price = float(hist.iloc[-1])
        plain = engine.generate_forecast({"Symbol": "SAME"}, price, hist, persist=False)
        payer = engine.generate_forecast({"Symbol": "SAME", "Div Yield": 0.12}, price, hist, persist=False)
        d = math.log(1.12) / 252.0
        checked = 0
        for h in (10, 30, 60, 90):
            lo_p, hi_p = plain.get(f"Forecast_{h}_Lower"), plain.get(f"Forecast_{h}_Upper")
            lo_d, hi_d = payer.get(f"Forecast_{h}_Lower"), payer.get(f"Forecast_{h}_Upper")
            if None in (lo_p, hi_p, lo_d, hi_d):
                continue
            assert lo_d == pytest.approx(lo_p * math.exp(-d * h), rel=1e-9)
            assert hi_d == pytest.approx(hi_p * math.exp(-d * h), rel=1e-9)
            assert payer[f"Forecast_{h}"] == pytest.approx(plain[f"Forecast_{h}"], rel=1e-9)
            checked += 1
        assert checked, "no horizon published a band"

    def test_point_above_the_price_band_is_published_without_breaking(self, engine, monkeypatch):
        """A low-volatility, high-yield name: over 90 days the dividend taken
        out of the band (ln(1.5) * 90 / 252, about 14.5%) is larger than the
        band's half-width, so the total-return point sits ABOVE the price band.
        Nothing may assume lower <= point <= upper (the published blend never
        promised it either: ARIMA and the others are not inside the Monte Carlo
        band by construction). Every horizon still publishes a valid band."""
        from settings import settings as _settings
        monkeypatch.setattr(_settings, "FORECAST_MC_RANDOM_SEED", 5, raising=False)
        rng = np.random.default_rng(8)
        closes = 40.0 * np.exp(np.cumsum(rng.normal(0.0, 0.002, 25)))
        hist = pd.Series(closes, index=pd.date_range("2025-01-01", periods=25, freq="B"), name="Close")
        out = engine.generate_forecast({"Symbol": "HIYLD", "Div Yield": 0.50}, float(hist.iloc[-1]), hist,
                                       persist=False)
        for h in (10, 30, 60, 90):
            lo, hi, pt = out.get(f"Forecast_{h}_Lower"), out.get(f"Forecast_{h}_Upper"), out.get(f"Forecast_{h}")
            assert lo is not None and hi is not None and pt is not None, (h, out)
            assert 0 < lo < hi and math.isfinite(pt) and pt > 0, (h, lo, hi, pt)
        assert out["Forecast_90"] > out["Forecast_90_Upper"], out  # the case this test is about


# ---------------------------------------------------------------------------
# 2. run_monte_carlo(band_scale=)
# ---------------------------------------------------------------------------
class TestRunMonteCarloBandScale:
    ARGS = (100.0, 0.0003, 0.015, 30)

    def test_default_is_unchanged(self, engine):
        a = engine.run_monte_carlo(*self.ARGS, seed=7, return_median=True)
        b = engine.run_monte_carlo(*self.ARGS, seed=7, return_median=True, band_scale=1.0)
        assert a == b

    def test_scale_widens_band_around_median_only(self, engine):
        mean1, lo1, hi1, med1 = engine.run_monte_carlo(*self.ARGS, seed=7, return_median=True)
        mean2, lo2, hi2, med2 = engine.run_monte_carlo(*self.ARGS, seed=7, return_median=True, band_scale=2.0)
        assert mean2 == mean1 and med2 == med1  # point forecast and median untouched
        assert math.log(hi2 / med2) == pytest.approx(2.0 * math.log(hi1 / med1), rel=1e-12)
        assert math.log(med2 / lo2) == pytest.approx(2.0 * math.log(med1 / lo1), rel=1e-12)
        assert lo2 < lo1 < med1 < hi1 < hi2

    @pytest.mark.parametrize("bad", [float("nan"), 0.0, -1.0, "x", None])
    def test_invalid_scale_is_ignored(self, engine, bad):
        a = engine.run_monte_carlo(*self.ARGS, seed=7)
        b = engine.run_monte_carlo(*self.ARGS, seed=7, band_scale=bad)
        assert a == b


class TestRunMonteCarloBandLogShift:
    ARGS = (100.0, 0.0003, 0.015, 30)

    def test_default_is_unchanged(self, engine):
        a = engine.run_monte_carlo(*self.ARGS, seed=7, return_median=True)
        b = engine.run_monte_carlo(*self.ARGS, seed=7, return_median=True, band_log_shift=0.0)
        assert a == b

    def test_shift_moves_the_band_only(self, engine):
        mean1, lo1, hi1, med1 = engine.run_monte_carlo(*self.ARGS, seed=7, return_median=True)
        mean2, lo2, hi2, med2 = engine.run_monte_carlo(*self.ARGS, seed=7, return_median=True, band_log_shift=-0.02)
        assert mean2 == mean1 and med2 == med1
        assert lo2 == pytest.approx(lo1 * math.exp(-0.02), rel=1e-12)
        assert hi2 == pytest.approx(hi1 * math.exp(-0.02), rel=1e-12)

    @pytest.mark.parametrize("k", [1.0, 1.6])
    def test_equals_simulating_the_price_drift(self, engine, k):
        """The shifted band is exactly the band of the same paths simulated
        with the drift lowered by the dividend (draw for draw), with or
        without the calibration factor."""
        start, mu, sigma, h = self.ARGS
        d = math.log(1.15) / 252.0
        _, lo_s, hi_s = engine.run_monte_carlo(start, mu, sigma, h, seed=9, band_scale=k, band_log_shift=-d * h)
        _, lo_p, hi_p = engine.run_monte_carlo(start, mu - d, sigma, h, seed=9, band_scale=k)
        assert lo_s == pytest.approx(lo_p, rel=1e-10)
        assert hi_s == pytest.approx(hi_p, rel=1e-10)

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), "x", None])
    def test_invalid_shift_is_ignored(self, engine, bad):
        a = engine.run_monte_carlo(*self.ARGS, seed=7)
        b = engine.run_monte_carlo(*self.ARGS, seed=7, band_log_shift=bad)
        assert a == b


# ---------------------------------------------------------------------------
# 3. compute_band_scale (pure)
# ---------------------------------------------------------------------------
class TestComputeBandScale:
    def test_well_calibrated_errors_give_about_one(self):
        scale, n = compute_band_scale(_gaussian_rows(4000, 1.0, seed=1))
        assert n == 4000
        assert 1.0 <= scale < 1.06

    def test_errors_twice_too_wide_give_about_two(self):
        scale, _ = compute_band_scale(_gaussian_rows(4000, 2.0, seed=2))
        assert scale == pytest.approx(2.0, rel=0.05)

    def test_too_narrow_errors_never_shrink_the_band(self):
        scale, _ = compute_band_scale(_gaussian_rows(2000, 0.4, seed=3))
        assert scale == 1.0

    def test_capped(self):
        scale, _ = compute_band_scale(_gaussian_rows(2000, 10.0, seed=4))
        assert scale == MC_BAND_CALIBRATION_MAX_SCALE

    def test_recorded_scale_is_undone(self):
        # The published band was already widened 2x and errors still match
        # the PUBLISHED band: measured against the raw band that is 2x, so
        # the factor stays ~2 instead of collapsing to 1 (no oscillation).
        scale, _ = compute_band_scale(_gaussian_rows(4000, 1.0, seed=5, scale_recorded=2.0))
        assert scale == pytest.approx(2.0, rel=0.05)

    def test_nothing_usable_is_none(self):
        assert compute_band_scale([]) == (None, 0)
        bad = [(0.0, 1.0, 2.0, None), (1.0, -1.0, 2.0, None), (1.5, 2.0, 2.0, None),
               (float("nan"), 1.0, 2.0, None), ("x", 1.0, 2.0, None), (1.5, 1.0, 2.0, 0.0)]
        assert compute_band_scale(bad) == (None, 0)


# ---------------------------------------------------------------------------
# 4. ForecastTracker.mc_band_calibration / record_forecasts(model_band_scales=)
# ---------------------------------------------------------------------------
AS_OF = datetime(2026, 6, 1, 20, 0, tzinfo=timezone.utc)


def _bdays(n, end="2026-05-01"):
    return [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end=end, periods=n)]


class TestMcBandCalibrationRead:
    def test_band_scale_column_exists(self, tmp_path):
        t = _make_tracker(tmp_path)
        cols = {r[1] for r in sqlite3.connect(t._db_path).execute("PRAGMA table_info(forecast_errors)")}
        assert "band_scale" in cols

    def test_record_forecasts_stores_band_scale_with_bounds_only(self, tmp_path):
        t = _make_tracker(tmp_path)
        ts = datetime(2026, 5, 4, 15, 0, tzinfo=timezone.utc)
        t.record_forecasts("AAA", 10, {MODEL_MONTE_CARLO: 100.0, "arima": 101.0}, ts,
                           model_bounds={MODEL_MONTE_CARLO: (90.0, 110.0)},
                           model_band_scales={MODEL_MONTE_CARLO: 1.7, "arima": 1.7})
        got = dict(sqlite3.connect(t._db_path).execute(
            "SELECT model_name, band_scale FROM forecast_errors WHERE symbol='AAA'").fetchall())
        assert got == {MODEL_MONTE_CARLO: 1.7, "arima": None}

    def test_insufficient_history_is_unchanged_band(self, tmp_path):
        t = _make_tracker(tmp_path)
        rows = _gaussian_rows(10, 2.0, seed=6)
        _insert_matured_mc_rows(t._db_path, "AAA", 10, _bdays(10), *zip(*[r[:3] for r in rows]))
        out = t.mc_band_calibration("AAA", [10], as_of=AS_OF)
        assert out["reason"] is None
        info = out["by_horizon"][10]
        assert info["scale"] == 1.0 and info["n"] == 10 and info["reason"].startswith("insufficient")

    def test_wide_errors_widen_and_other_symbols_do_not_leak(self, tmp_path):
        t = _make_tracker(tmp_path)
        wide = _gaussian_rows(120, 1.8, seed=7)
        ok = _gaussian_rows(120, 1.0, seed=8)
        _insert_matured_mc_rows(t._db_path, "WIDE", 10, _bdays(120), *zip(*[r[:3] for r in wide]))
        _insert_matured_mc_rows(t._db_path, "OK", 10, _bdays(120), *zip(*[r[:3] for r in ok]))
        k_wide = t.mc_band_calibration("WIDE", [10], as_of=AS_OF)["by_horizon"][10]["scale"]
        k_ok = t.mc_band_calibration("OK", [10], as_of=AS_OF)["by_horizon"][10]["scale"]
        assert 1.4 < k_wide < 2.3
        assert 1.0 <= k_ok < 1.25

    def test_no_lookahead_outcomes_due_on_or_after_as_of_day_are_ignored(self, tmp_path):
        """Perturbation test: rows whose due date is not strictly before the
        forecast's US/Eastern day must not move the factor, whatever their
        (future) outcome is."""
        t = _make_tracker(tmp_path)
        past = _gaussian_rows(80, 1.5, seed=9)
        _insert_matured_mc_rows(t._db_path, "LKA", 10, _bdays(80, end="2026-05-01"), *zip(*[r[:3] for r in past]))
        base = t.mc_band_calibration("LKA", [10], as_of=AS_OF)["by_horizon"][10]
        # Forecast days whose 10-business-day due date is on/after 2026-06-01:
        future_days = _bdays(8, end="2026-05-29")
        _insert_matured_mc_rows(t._db_path, "LKA", 10, future_days, [1e6] * 8, [90.0] * 8, [110.0] * 8)
        after = t.mc_band_calibration("LKA", [10], as_of=AS_OF)["by_horizon"][10]
        assert after == base

    def test_pre_f1_rows_without_forecast_day_are_ignored(self, tmp_path):
        t = _make_tracker(tmp_path)
        conn = sqlite3.connect(t._db_path)
        for i in range(60):
            conn.execute(
                """INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts,
                   forecast_price, actual_price, forecast_lower, forecast_upper, recorded_at)
                   VALUES ('OLD', ?, 10, ?, 100, 500, 90, 110, ?)""",
                (MODEL_MONTE_CARLO, f"2026-04-0{1 + i % 9}T15:00:00+00:00", "x"))
        conn.commit()
        conn.close()
        info = t.mc_band_calibration("OLD", [10], as_of=AS_OF)["by_horizon"][10]
        assert info["scale"] == 1.0 and info["n"] == 0

    def test_read_error_fails_to_unchanged_band(self, tmp_path, monkeypatch):
        t = _make_tracker(tmp_path)

        def boom():
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(t, "_get_conn", boom)
        out = t.mc_band_calibration("AAA", [10, 30], as_of=AS_OF)
        assert out["reason"] == "error"
        assert all(v["scale"] == 1.0 for v in out["by_horizon"].values())


class TestBandCalibrationLookback:
    def test_helper_values(self):
        assert band_calibration_lookback_days(180, 10, 40, 3) == 180  # floor
        assert band_calibration_lookback_days(180, 30, 40, 3) == 180 or \
            band_calibration_lookback_days(180, 30, 40, 3) >= 180
        assert band_calibration_lookback_days(180, 90, 40, 3) == math.ceil(4 * 90 * 365.25 / 252)
        assert band_calibration_lookback_days(180, 90, 40, 3) in (521, 522, 523)
        # min_rows term dominates when min_independent is tiny
        assert band_calibration_lookback_days(10, 5, 400, 1) == math.ceil(405 * 365.25 / 252)
        # never shortens window_days
        assert band_calibration_lookback_days(5000, 90, 40, 3) == 5000

    def test_h90_calibrates_from_wider_window_and_ignores_older_rows(self, tmp_path):
        t = _make_tracker(tmp_path)
        rows = _gaussian_rows(200, 1.6, seed=21)
        days = _bdays(200, end="2026-01-23")  # all matured at AS_OF, ~140-420 days old
        _insert_matured_mc_rows(t._db_path, "L90", 90, days, *zip(*[r[:3] for r in rows]))
        info = t.mc_band_calibration("L90", [90], as_of=AS_OF)["by_horizon"][90]
        assert info["reason"] is None and info["n"] == 200 and info["n_eff"] >= 3
        assert info["scale"] > 1.2
        # Rows older than the h=90 window (~522 d) are excluded: perturb them.
        old_days = _bdays(60, end="2024-06-14")
        _insert_matured_mc_rows(t._db_path, "L90", 90, old_days, [1e6] * 60, [90.0] * 60, [110.0] * 60)
        assert t.mc_band_calibration("L90", [90], as_of=AS_OF)["by_horizon"][90] == info

    def test_h10_window_unchanged_at_180_days(self, tmp_path):
        t = _make_tracker(tmp_path)
        rows = _gaussian_rows(300, 1.0, seed=22)
        days = _bdays(300, end="2026-05-01")
        _insert_matured_mc_rows(t._db_path, "L10", 10, days, *zip(*[r[:3] for r in rows]))
        since = (pd.Timestamp(AS_OF) - pd.Timedelta(days=180)).isoformat()
        expected = sum(1 for d in days if f"{d}T15:00:00+00:00" >= since)
        assert 0 < expected < 300
        mixed = t.mc_band_calibration("L10", [10, 90], as_of=AS_OF)["by_horizon"][10]
        alone = t.mc_band_calibration("L10", [10], as_of=AS_OF)["by_horizon"][10]
        assert mixed == alone and alone["n"] == expected


# ---------------------------------------------------------------------------
# 5. Coverage evidence (synthetic, deterministic)
# ---------------------------------------------------------------------------
def _simulate_payer(n_days, daily_vol, annual_yield, seed, start=20.0):
    """A total-return GBM with zero drift whose price drops by a monthly
    dividend (every 21 sessions, ``annual_yield / 12`` of the price).
    Returns ``(adjusted_total_return_closes, raw_price_closes)``; the
    adjusted series is what the pipeline's dividend-adjusted bars look like."""
    rng = np.random.default_rng(seed)
    tr = np.cumsum(rng.normal(0.0, daily_vol, n_days))
    adj = start * np.exp(tr)
    raw = adj.copy()
    if annual_yield > 0:
        factor = 1.0
        out = np.empty(n_days)
        for i in range(n_days):
            if i > 0 and i % 21 == 0:
                factor *= (1.0 - annual_yield / 12.0)
            out[i] = adj[i] * factor
        raw = out
    return adj, raw


def _coverage(engine, adj, raw, annual_yield, horizon, use_dividend_drift, window=252, step=3,
              return_point_bias=False):
    """Band coverage on the RAW price; optionally also the mean log error of
    the Monte Carlo median against the TOTAL-RETURN outcome
    (``raw[t] * adj[t+h] / adj[t]``, what #1376 stores as ``actual_price``)."""
    below = above = n = 0
    point_err = []
    log_adj = np.log(adj)
    for t in range(window, len(adj) - horizon, step):
        r = np.diff(log_adj[t - window:t + 1])
        sd = float(r.std(ddof=1))
        mu = ForecastingEngine.shrink_drift(float(r.mean()), sd, len(r))
        shift = 0.0
        if use_dividend_drift:
            shift = -ForecastingEngine.dividend_daily_log_drift(annual_yield) * horizon
        _, lo, hi, med = engine.run_monte_carlo(float(raw[t]), mu, sd, horizon, simulations=2000, seed=t,
                                                return_median=True, band_log_shift=shift)
        actual = raw[t + horizon]
        below += actual < lo
        above += actual > hi
        n += 1
        point_err.append(math.log(raw[t] * adj[t + horizon] / adj[t] / med))
    out = (1.0 - (below + above) / n, below / n, above / n)
    if return_point_bias:
        return out + (float(np.mean(point_err)),)
    return out


class TestCoverageSimulation:
    """Scored like the ledger: the RAW price at the due date against a band
    built from the dividend-adjusted history."""

    HORIZON = 30
    VOL = 0.008
    YIELD = 0.15

    def _pooled(self, engine, annual_yield, use_dividend_drift):
        cov, below, above = [], [], []
        for seed in (11, 12, 13, 14):
            adj, raw = _simulate_payer(1500, self.VOL, annual_yield, seed)
            c, b, a = _coverage(engine, adj, raw, annual_yield, self.HORIZON, use_dividend_drift)
            cov.append(c), below.append(b), above.append(a)
        return float(np.mean(cov)), float(np.mean(below)), float(np.mean(above))

    def test_non_payer_band_holds_about_90_percent(self, engine):
        cov, below, above = self._pooled(engine, 0.0, use_dividend_drift=True)
        assert 0.85 <= cov <= 0.95, (cov, below, above)

    def test_dividend_payer_without_fix_misses_low(self, engine):
        cov, below, above = self._pooled(engine, self.YIELD, use_dividend_drift=False)
        # The total-return band sits above the price path: misses pile up below.
        assert below - above > 0.05, (cov, below, above)

    def test_dividend_payer_with_fix_holds_about_90_percent_and_balanced(self, engine):
        cov, below, above = self._pooled(engine, self.YIELD, use_dividend_drift=True)
        assert 0.85 <= cov <= 0.95, (cov, below, above)
        assert abs(below - above) < 0.04, (cov, below, above)

    def test_point_forecast_is_unbiased_on_total_return_for_a_payer(self, engine):
        """The band moves down for a 15% yielder, but the Monte Carlo point
        does not: against the total-return outcome (the point score since
        #1376) its median error is the same as a non-payer's, near zero."""
        biases = {}
        for y in (0.0, self.YIELD):
            errs = []
            for seed in (11, 12, 13, 14):
                adj, raw = _simulate_payer(1500, self.VOL, y, seed)
                errs.append(_coverage(engine, adj, raw, y, self.HORIZON, True, return_point_bias=True)[3])
            biases[y] = float(np.mean(errs))
        # Same total-return paths for both (same seeds): identical bias.
        assert biases[self.YIELD] == pytest.approx(biases[0.0], abs=1e-9), biases
        # And far smaller than the dividend over the horizon (~1.66% at 15%, 30 d).
        assert abs(biases[self.YIELD]) < 0.5 * math.log(1.0 + self.YIELD) * self.HORIZON / 252.0, biases

    def test_calibration_restores_coverage_out_of_sample(self, tmp_path):
        """A symbol whose errors run 1.7x wider than its band (what the
        ledger shows for high-yield names) and one whose band is right.
        Fit the factor on the first 150 daily outcomes, score the next 150:
        the raw band holds ~67%, the calibrated band ~90%, and the
        well-calibrated symbol is left (almost) alone."""
        t = _make_tracker(tmp_path)
        # Only the first 150 days' outcomes are written to the ledger (the fit
        # set); the last 150 rows are scored against the factor out of sample.
        fit = _bdays(150, end="2026-05-01")
        results = {}
        for sym, mult, seed in (("HIYLD", 1.7, 21), ("PLAIN", 1.0, 22)):
            rows = _gaussian_rows(300, mult, seed=seed)
            _insert_matured_mc_rows(t._db_path, sym, 10, fit, *zip(*[r[:3] for r in rows[:150]]))
            k = t.mc_band_calibration(sym, [10], as_of=AS_OF, window_days=600)["by_horizon"][10]["scale"]
            held_raw = held_cal = 0
            for a, lo, hi, _ in rows[150:]:
                med = math.sqrt(lo * hi)
                held_raw += lo <= a <= hi
                lo_k = med * (lo / med) ** k
                hi_k = med * (hi / med) ** k
                held_cal += lo_k <= a <= hi_k
            results[sym] = (k, held_raw / 150.0, held_cal / 150.0)
        k_hi, raw_hi, cal_hi = results["HIYLD"]
        k_pl, raw_pl, cal_pl = results["PLAIN"]
        assert raw_hi < 0.80, results
        assert 0.84 <= cal_hi <= 0.96, results
        assert 1.0 <= k_pl < 1.2 and 0.84 <= cal_pl <= 0.97, results
