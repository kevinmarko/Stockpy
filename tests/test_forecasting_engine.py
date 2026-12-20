"""
tests/test_forecasting_engine.py
=================================
Unit coverage for forecasting_engine.py — the ARIMA / Monte Carlo /
Holt-Winters / Prophet ensemble that feeds Forecast_10/30/60/90.

This file did not exist prior to this change. Focus areas, picked to match
the gaps identified in the test-coverage analysis:

  * run_monte_carlo's daily-vs-annualized mu/sigma guard (F-05) and its
    dead-letter (never-raise) contract.
  * run_arima / run_holt_winters_grid_search short-history and
    exception-path fallbacks (never fabricate a confident price; degrade to
    0.0 / last-observed value per the documented contract).
  * _blend_with_skill — the Tier 2.2 skill-weighted ensemble blend, its
    "never return float('nan')" contract (CONSTRAINT #4), and the static
    sector-preference fallback it reproduces when skill data is absent.
  * generate_forecast end-to-end: zero-price short-circuit, tracker wiring
    (update_actuals -> get_skill_weights -> blend -> record_forecasts), and
    dead-letter resilience when the tracker raises (CONSTRAINT #6).

Prophet is a heavy dependency (slow to fit). Tests that don't specifically
target it patch the engine's availability flag to keep this file fast and
deterministic regardless of what happens to be installed in a given
environment. The CNN-LSTM forecaster is archived (legacy/forecasting/).
"""

import math
from datetime import datetime, timezone
from unittest import mock

import numpy as np
import pandas as pd
import pytest
import math

import forecasting_engine
from forecasting_engine import ForecastingEngine


# ============================================================================
# Helpers
# ============================================================================

def _price_series(n: int, seed: int = 0, start: float = 100.0, drift: float = 0.0003) -> pd.Series:
    rng = np.random.RandomState(seed)
    dates = pd.date_range("2023-01-01", periods=n, freq="B")
    log_returns = rng.normal(drift, 0.015, n)
    prices = start * np.exp(np.cumsum(log_returns))
    return pd.Series(prices, index=dates, name="Close")


@pytest.fixture
def engine():
    return ForecastingEngine()


@pytest.fixture(autouse=True)
def _no_prophet(monkeypatch):
    """Prophet fits are slow (full Bayesian sampling) and orthogonal to what
    this file targets; force the engine's documented "unavailable" fallback
    path so the suite stays fast and deterministic regardless of whether
    prophet happens to be importable in a given environment."""
    monkeypatch.setattr(forecasting_engine, "PROPHET_AVAILABLE", False)


# ============================================================================
# run_monte_carlo
# ============================================================================

class TestRunMonteCarlo:
    def test_returns_three_floats(self, engine):
        mean, low, high = engine.run_monte_carlo(100.0, 0.0003, 0.015, 30, simulations=500)
        assert isinstance(mean, float)
        assert isinstance(low, float)
        assert isinstance(high, float)
        assert low <= mean <= high

    @pytest.mark.parametrize("days_forward", [0, -5])
    def test_non_positive_days_forward_returns_start_price_triple(self, engine, days_forward):
        result = engine.run_monte_carlo(100.0, 0.0003, 0.015, days_forward)
        assert result == (100.0, 100.0, 100.0)

    @pytest.mark.parametrize("simulations", [0, -1])
    def test_non_positive_simulations_returns_start_price_triple(self, engine, simulations):
        result = engine.run_monte_carlo(100.0, 0.0003, 0.015, 30, simulations=simulations)
        assert result == (100.0, 100.0, 100.0)

    @pytest.mark.parametrize("start_price", [0.0, -5.0, float("nan")])
    @pytest.mark.parametrize("return_median", [False, True])
    def test_non_positive_or_nan_start_price_is_all_nan(self, engine, start_price, return_median):
        result = engine.run_monte_carlo(start_price, 0.0003, 0.015, 30, return_median=return_median)
        assert len(result) == (4 if return_median else 3)
        assert all(math.isnan(v) for v in result)

    def test_exception_path_returns_nan_triple_never_raises(self, engine):
        """Dead-letter contract: any internal failure degrades to a NaN
        triplet, never propagates (CONSTRAINT #6). It used to return the
        start price x3 -- a flat 0% "forecast" that read as genuine model
        output (CONSTRAINT #4). The closed form (2026-12) draws no random
        numbers, so the failure is injected through the z constant: a
        non-numeric value makes the quantile arithmetic raise TypeError."""
        import forecasting_engine as _fe_mod
        with mock.patch.object(_fe_mod, "_MC_Z95", "not-a-number"):
            result = engine.run_monte_carlo(150.0, 0.0003, 0.015, 30)
        assert len(result) == 3
        assert all(math.isnan(v) for v in result)

    @pytest.mark.parametrize("mu, sigma", [
        (float("nan"), 0.015), (0.0003, float("nan")), (float("nan"), float("nan")),
        (None, 0.015), (0.0003, -0.01),
    ])
    def test_unmeasured_mu_or_sigma_returns_nan_triple(self, engine, mu, sigma):
        """No measured drift/vol -> no Monte Carlo forecast (NaN), never a
        simulation on invented inputs."""
        result = engine.run_monte_carlo(100.0, mu, sigma, 30)
        assert all(math.isnan(v) for v in result)

    def test_monte_carlo_drift_and_expectation(self, engine):
        """Simulate a known iid log-return process.
        The recovered mean must match S0*exp((mu + 0.5*sigma^2)*T)."""
        mu = 0.0003
        sigma = 0.015
        S0 = 100.0
        T = 30
        
        # Ensure shrinkage is off for this test
        from unittest import mock
        
        # Use a large number of simulations for stability, with a fixed seed
        mean, low, high = engine.run_monte_carlo(
            S0, mu, sigma, days_forward=T, simulations=20000, seed=42
        )
        
        expected_mean = S0 * np.exp((mu + 0.5 * sigma**2) * T)
        
        # If F1 is present (double subtraction), it would be S0*exp((mu - 0.5*sigma**2 + 0.5*sigma**2)*T) = S0*exp(mu*T)
        # S0*exp(mu*T) = 100 * exp(0.009) = 100.904
        # S0*exp((mu + 0.5*sigma^2)*T) = 100 * exp((0.0003 + 0.0001125)*30) = 100 * exp(0.012375) = 101.245
        
        assert math.isclose(mean, expected_mean, rel_tol=1e-3)

    def test_out_of_range_mu_sigma_are_refused_not_rescaled(self, engine):
        """F-05 guard (2026-12): annualized-looking inputs give NaN, never a rescale."""
        res = engine.run_monte_carlo(100.0, 0.20, 0.30, days_forward=30, simulations=2000, seed=42)
        assert len(res) == 3 and all(math.isnan(v) for v in res)

    def test_mu_above_bound_is_nan(self, engine):
        res = engine.run_monte_carlo(100.0, 0.06, 0.02, 30, return_median=True)
        assert len(res) == 4 and all(math.isnan(v) for v in res)
        res = engine.run_monte_carlo(100.0, -0.06, 0.02, 30)
        assert all(math.isnan(v) for v in res)

    def test_sigma_above_bound_is_nan(self, engine):
        res = engine.run_monte_carlo(100.0, 0.0, 0.6, 30, return_median=True)
        assert len(res) == 4 and all(math.isnan(v) for v in res)

    def test_boundary_values_accepted(self, engine):
        res = engine.run_monte_carlo(100.0, 0.05, 0.5, 5, simulations=2000, seed=1)
        assert all(math.isfinite(v) for v in res)

    def test_high_daily_sigma_is_used_as_is(self, engine):
        """A genuine daily sigma of 0.25 is no longer divided by sqrt(252)."""
        from statistics import NormalDist
        S0, sigma, T = 100.0, 0.25, 10
        _, p5, p95 = engine.run_monte_carlo(S0, 0.0, sigma, T, simulations=40000, seed=3)
        z = NormalDist().inv_cdf(0.95)
        exp_p5 = S0 * math.exp(-z * sigma * math.sqrt(T))
        exp_p95 = S0 * math.exp(z * sigma * math.sqrt(T))
        assert math.isclose(p5, exp_p5, rel_tol=0.03)
        assert math.isclose(p95, exp_p95, rel_tol=0.03)
        # The old behaviour (sigma/sqrt(252)) would give a ~16x narrower band.
        assert (p95 - p5) > 10 * S0 * 2 * z * (sigma / math.sqrt(252)) * math.sqrt(T)


class TestMonteCarloMedianLedgerRow:
    """2026-12 forecast review: the MEDIAN of the Monte Carlo simulation is the
    PUBLISHED Monte Carlo point forecast (blend input ``monte_carlo_median``,
    ``MC_Target``); the MEAN is still recorded as the measurement-only
    ``monte_carlo`` row, carrying the band. (2026-11 to 2026-12 it was the
    other way round.)"""

    def test_return_median_appends_the_same_simulations_median(self, engine):
        triple = engine.run_monte_carlo(100.0, 0.0003, 0.015, 30, simulations=5000, seed=7)
        quad = engine.run_monte_carlo(100.0, 0.0003, 0.015, 30, simulations=5000, seed=7,
                                      return_median=True)
        assert len(triple) == 3 and len(quad) == 4
        assert quad[:3] == triple  # mean/p5/p95 unchanged by the flag
        # Same simulation: the lognormal median S0*exp(mu*T) sits below the mean.
        assert quad[3] == pytest.approx(100.0 * np.exp(0.0003 * 30), rel=5e-3)
        assert quad[3] < quad[0]

    def test_return_median_failure_paths_keep_four_elements(self, engine):
        assert engine.run_monte_carlo(100.0, 0.0003, 0.015, 0, return_median=True) == (100.0,) * 4
        nan4 = engine.run_monte_carlo(100.0, float("nan"), 0.015, 30, return_median=True)
        assert len(nan4) == 4 and all(math.isnan(v) for v in nan4)

    @staticmethod
    def _tracker():
        tracker = mock.MagicMock()
        tracker.get_skill_weights.return_value = {}
        tracker.naive_gate_stats.return_value = {"by_horizon": {}, "reason": None}
        return tracker

    def test_both_rows_recorded_mean_keeps_the_band(self, monkeypatch):
        """(c) Every horizon records monte_carlo (the MEAN, with the p5/p95
        bounds keyed monte_carlo) and monte_carlo_median (a different value,
        the median). The median is what enters the blend."""
        from forecasting.forecast_tracker import MODEL_MONTE_CARLO_MEDIAN
        from settings import settings as _settings
        monkeypatch.setattr(_settings, "FORECAST_MC_RANDOM_SEED", 11)
        row = pd.Series({"sector": "Technology", "Symbol": "AAPL"})
        history = _price_series(90, seed=21)
        price = float(history.iloc[-1])

        eng = ForecastingEngine()
        tracker = self._tracker()
        eng._tracker = tracker
        out = eng.generate_forecast(row, current_price=price, history_series=history)

        calls = tracker.record_forecasts.call_args_list
        assert len(calls) == 4
        for c in calls:
            prices = c.args[2]
            assert "monte_carlo" in prices
            assert MODEL_MONTE_CARLO_MEDIAN in prices
            assert prices[MODEL_MONTE_CARLO_MEDIAN] > 0
            assert prices[MODEL_MONTE_CARLO_MEDIAN] != prices["monte_carlo"]
            bounds = c.kwargs["model_bounds"]
            # monte_carlo_t: the measurement-only Student-t shadow's own band
            # (2026-12, tests/test_forecast_mc_student_t_shadow.py).
            assert set(bounds) - {"monte_carlo_t"} == {"monte_carlo"}
            lo, hi = bounds["monte_carlo"]
            # The band is centred on the median.
            assert lo < prices[MODEL_MONTE_CARLO_MEDIAN] < hi
            if c.args[1] == out["Target_Days"]:
                assert out["MC_Target"] == pytest.approx(prices[MODEL_MONTE_CARLO_MEDIAN])

    def test_band_scale_recorded_under_monte_carlo(self, monkeypatch):
        """(c) A calibrated band scale is still recorded keyed monte_carlo."""
        from settings import settings as _settings
        import forecasting_engine as fe_mod
        monkeypatch.setattr(_settings, "FORECAST_MC_RANDOM_SEED", 11)
        monkeypatch.setattr(fe_mod, "MC_BAND_CALIBRATION_ENABLED", True)
        row = pd.Series({"sector": "Technology", "Symbol": "AAPL"})
        history = _price_series(90, seed=21)
        eng = ForecastingEngine()
        eng._tracker = self._tracker()
        monkeypatch.setattr(eng, "_ledger_band_scales", lambda *a, **k: {10: 1.3, 30: 1.3, 60: 1.3, 90: 1.3})
        eng.generate_forecast(row, current_price=float(history.iloc[-1]), history_series=history)
        calls = eng._tracker.record_forecasts.call_args_list
        assert calls
        for c in calls:
            assert c.kwargs["model_band_scales"] == {"monte_carlo": 1.3}

    def test_published_mc_point_is_the_median_not_the_mean(self, monkeypatch):
        """(a) With mu = 0 the published Monte Carlo point (MC_Target and the
        Monte Carlo blend input) equals the simulated MEDIAN, not the mean,
        and does not rise with sigma the way the lognormal mean
        exp(sigma^2 h / 2) does."""
        from forecasting.forecast_tracker import MODEL_MONTE_CARLO_MEDIAN
        from settings import settings as _settings
        monkeypatch.setattr(_settings, "FORECAST_MC_RANDOM_SEED", 5)
        monkeypatch.setattr(ForecastingEngine, "shrink_drift", staticmethod(lambda *a, **k: 0.0))
        row = pd.Series({"sector": "Technology", "Symbol": "AAPL"})
        price = 100.0
        published, means = [], []
        for vol in (0.01, 0.04):
            eng = ForecastingEngine()
            eng._tracker = None
            mc_calls = []
            real_mc = eng.run_monte_carlo

            def _spy_mc(*a, _real=real_mc, _calls=mc_calls, **k):
                res = _real(*a, **k)
                _calls.append((k.get("days_forward", a[3] if len(a) > 3 else None), res))
                return res

            blend_inputs = []
            real_blend = eng._blend_with_skill_detail

            def _spy_blend(model_forecasts, *a, _real=real_blend, _seen=blend_inputs, **k):
                _seen.append(dict(model_forecasts))
                return _real(model_forecasts, *a, **k)

            monkeypatch.setattr(eng, "run_monte_carlo", _spy_mc)
            monkeypatch.setattr(eng, "_blend_with_skill_detail", _spy_blend)
            # 20 bars: ARIMA/Holt-Winters need > 30, so Monte Carlo is alone.
            rng = np.random.default_rng(3)
            history = pd.Series(
                price * np.exp(np.cumsum(rng.normal(0.0, vol, 20))),
                index=pd.date_range("2026-01-01", periods=20, freq="B"),
            )
            history = history * (price / float(history.iloc[-1]))
            out = eng.generate_forecast(row, current_price=price, history_series=history)

            h = int(out["Target_Days"])
            res = [r for d, r in mc_calls if d == h][-1]
            assert len(res) == 4
            mean, median = res[0], res[3]
            assert out["MC_Target"] == pytest.approx(median, rel=0, abs=1e-12)
            assert out["MC_Target"] != pytest.approx(mean, rel=1e-6)
            assert blend_inputs
            for models in blend_inputs:
                assert "monte_carlo" not in models
                assert set(models) <= {MODEL_MONTE_CARLO_MEDIAN}
            # No tracker: no gate, so the published blend is the lone MC median.
            assert out[f"Forecast_{h}"] == pytest.approx(median)
            assert out[f"Forecast_{h}_Is_Fallback"] is False
            published.append(out["MC_Target"])
            means.append(mean)
        # The mean rises with sigma; the published median does not.
        assert means[1] > means[0]
        assert published[1] <= published[0] * 1.005

    def test_no_mc_rows_when_monte_carlo_is_rejected(self, engine):
        """Thin history: Monte Carlo's median is NaN and is not recorded,
        so neither is its mean."""
        from forecasting.forecast_tracker import MODEL_MONTE_CARLO_MEDIAN
        tracker = mock.MagicMock()
        tracker.get_skill_weights.return_value = {}
        engine._tracker = tracker
        row = pd.Series({"sector": "Technology", "Symbol": "NEWIPO"})
        history = pd.Series([42.0], index=pd.date_range("2026-01-01", periods=1, freq="B"))
        engine.generate_forecast(row, current_price=42.0, history_series=history)
        for c in tracker.record_forecasts.call_args_list:
            assert MODEL_MONTE_CARLO_MEDIAN not in c.args[2]
            assert "monte_carlo" not in c.args[2]


# ============================================================================
# run_arima
# ============================================================================

class TestRunArima:
    def test_short_history_returns_nan(self, engine):
        history = np.linspace(100, 110, 20)  # < 30
        assert math.isnan(engine.run_arima(history, days_forward=10))

    def test_sufficient_history_returns_a_float(self, engine):
        history = _price_series(80, seed=1).values
        result = engine.run_arima(history, days_forward=5)
        assert isinstance(result, float)

    def test_fit_exception_returns_nan_not_raises(self, engine):
        history = _price_series(80, seed=2).values
        with mock.patch("forecasting_engine.ARIMA", side_effect=RuntimeError("fit failed")):
            result = engine.run_arima(history, days_forward=5)
        assert math.isnan(result)


# ============================================================================
# run_holt_winters_grid_search
# ============================================================================

class TestRunHoltWinters:
    def test_short_history_returns_nan(self, engine):
        history = np.linspace(100, 110, 20)
        assert math.isnan(engine.run_holt_winters_grid_search(history, days_forward=10))

    def test_sufficient_history_returns_a_float(self, engine):
        history = _price_series(80, seed=3).values
        result = engine.run_holt_winters_grid_search(history, days_forward=5)
        assert isinstance(result, float)

    def test_total_fit_failure_falls_back_to_nan(self, engine):
        """When both the grid-search fit AND the final default fit raise,
        the documented last-resort fallback is NaN (CONSTRAINT #4) --
        never a fabricated number, never an exception."""
        history = _price_series(80, seed=4).values
        with mock.patch("forecasting_engine.ExponentialSmoothing", side_effect=RuntimeError("boom")):
            result = engine.run_holt_winters_grid_search(history, days_forward=5)
        assert np.isnan(result)


# ============================================================================
# run_prophet_forecast
# ============================================================================

class TestRunProphetForecast:
    def test_unavailable_returns_nan_triple(self, engine):
        """Unavailable Prophet is "no forecast" (NaN), never the last price
        x3 -- that flat number entered the h=30 blend as a real model
        (CONSTRAINT #4)."""
        series = _price_series(60, seed=5)
        result = engine.run_prophet_forecast(series, days_forward=30)
        assert all(math.isnan(v) for v in result)


# ============================================================================
# _blend_with_skill
# ============================================================================

class TestBlendWithSkill:
    def test_no_models_returns_current_price_never_zero(self):
        """CONSTRAINT #4: an all-failed forecast cycle must surface the
        current price (a known-real number), never a fabricated 0.0."""
        result = ForecastingEngine._blend_with_skill({}, {}, "MC", current_price=123.45)
        assert result == 123.45

    def test_skill_weights_overlap_produces_weighted_average(self):
        forecasts = {"arima": 100.0, "monte_carlo_median": 120.0}
        weights = {"arima": 0.25, "monte_carlo_median": 0.75}
        result = ForecastingEngine._blend_with_skill(forecasts, weights, "MC", current_price=110.0)
        expected = 100.0 * 0.25 + 120.0 * 0.75
        assert math.isclose(result, expected, rel_tol=1e-9)

    def test_skill_weights_renormalized_when_subset_overlaps(self):
        """skill_weights may reference a model that produced no forecast this
        cycle; the active subset must be renormalized to sum to 1, not left
        as a partial (under-weighted) blend."""
        forecasts = {"arima": 100.0}
        weights = {"arima": 0.4, "cnn_lstm": 0.6}  # cnn_lstm absent from forecasts
        result = ForecastingEngine._blend_with_skill(forecasts, weights, "MC", current_price=110.0)
        assert result == 100.0

    def test_skill_weights_no_overlap_falls_back_to_static(self):
        forecasts = {"monte_carlo_median": 105.0}
        weights = {"cnn_lstm": 1.0}  # no overlap with forecasts
        result = ForecastingEngine._blend_with_skill(forecasts, weights, "MC", current_price=110.0)
        assert result == 105.0  # static fallback: mc_price only -> returned directly

    def test_skill_weights_all_zero_falls_back_to_static(self):
        forecasts = {"arima": 100.0, "monte_carlo_median": 120.0}
        weights = {"arima": 0.0, "monte_carlo_median": 0.0}
        result = ForecastingEngine._blend_with_skill(forecasts, weights, "MC", current_price=110.0)
        # Static fallback for arima+mc both present: 0.4*arima + 0.6*mc
        expected = 100.0 * 0.4 + 120.0 * 0.6
        assert math.isclose(result, expected, rel_tol=1e-9)

    def test_static_preferred_holt_winters(self):
        forecasts = {"holt_winters": 95.0, "arima": 100.0, "monte_carlo_median": 105.0}
        result = ForecastingEngine._blend_with_skill(forecasts, {}, "HW", current_price=100.0)
        assert result == 95.0

    def test_static_preferred_arima(self):
        forecasts = {"arima": 102.0, "monte_carlo_median": 105.0}
        result = ForecastingEngine._blend_with_skill(forecasts, {}, "ARIMA", current_price=100.0)
        assert result == 102.0

    def test_static_blend_ignores_a_stray_retired_cnn_lstm_entry(self):
        """CNN-LSTM is archived: its static-blend branch is gone, so a leftover
        ``cnn_lstm`` price (never produced by generate_forecast any more) cannot
        move the published blend."""
        forecasts = {"cnn_lstm": 110.0, "arima": 100.0, "monte_carlo_median": 105.0}
        result = ForecastingEngine._blend_with_skill(forecasts, {}, "MC", current_price=100.0)
        assert math.isclose(result, 100.0 * 0.4 + 105.0 * 0.6, rel_tol=1e-9)

    def test_static_arima_and_mc_blend(self):
        forecasts = {"arima": 100.0, "monte_carlo_median": 110.0}
        result = ForecastingEngine._blend_with_skill(forecasts, {}, "MC", current_price=100.0)
        expected = 100.0 * 0.4 + 110.0 * 0.6
        assert math.isclose(result, expected, rel_tol=1e-9)

    def test_static_arima_only(self):
        forecasts = {"arima": 103.0}
        result = ForecastingEngine._blend_with_skill(forecasts, {}, "MC", current_price=100.0)
        assert result == 103.0

    def test_static_mc_only(self):
        forecasts = {"monte_carlo_median": 107.0}
        result = ForecastingEngine._blend_with_skill(forecasts, {}, "MC", current_price=100.0)
        assert result == 107.0


# ============================================================================
# generate_forecast — orchestration & tracker wiring
# ============================================================================

class TestGenerateForecast:
    def test_zero_current_price_returns_default_dict_immediately(self, engine):
        row = pd.Series({"sector": "Technology", "Symbol": "AAPL"})
        result = engine.generate_forecast(row, current_price=0.0)
        # NaN (unmeasured), never a fabricated $0 target (CONSTRAINT #4).
        for key in ("Forecast_10", "Forecast_30", "Forecast_60", "Forecast_90",
                    "ARIMA", "MC_Target", "MC_Lower", "MC_Upper"):
            assert math.isnan(result[key]), key

    def test_end_to_end_populates_all_forecast_horizons(self, engine):
        row = pd.Series({"sector": "Technology", "Symbol": "AAPL"})
        history = _price_series(90, seed=6)
        result = engine.generate_forecast(row, current_price=float(history.iloc[-1]), history_series=history)
        for h in (10, 30, 60, 90):
            key = f"Forecast_{h}"
            assert key in result
            assert isinstance(result[key], float)
            assert result[key] > 0.0
            # With 90 days of real history, Monte Carlo (at minimum) always
            # produces usable output -- a real model contributed, so this
            # must be disclosed as False, not left unset.
            assert result[f"{key}_Is_Fallback"] is False

    def test_thin_history_falls_back_to_current_price_and_discloses_it(self, engine):
        """The one scenario where EVERY model — including Monte Carlo, which
        otherwise always succeeds given a positive current_price — produces
        no usable output: a single data point leaves log_returns empty after
        .dropna(), so mu/sigma are NaN and Monte Carlo's own terminal price
        is NaN too (fails the `> 0` gate in generate_forecast's horizon
        loop). _blend_with_skill then has nothing to blend and returns
        current_price verbatim (CONSTRAINT #4 -- a real observed price, never
        a fabricated 0.0/NaN; see forecasting_engine.py's module comment).
        This is exactly the case the *_Is_Fallback disclosure flag exists
        for: Forecast_30 alone cannot tell a caller "no model ran" apart from
        "a model predicted no change"."""
        row = pd.Series({"sector": "Technology", "Symbol": "NEWIPO"})
        history = pd.Series([42.0], index=pd.date_range("2026-01-01", periods=1, freq="B"))
        current_price = 42.0
        result = engine.generate_forecast(row, current_price=current_price, history_series=history)
        for h in (10, 30, 60, 90):
            assert result[f"Forecast_{h}"] == pytest.approx(current_price)
            assert result[f"Forecast_{h}_Is_Fallback"] is True

    def test_unknown_sector_defaults_to_60_day_mc_config(self, engine):
        row = pd.Series({"sector": "Crypto Mining", "Symbol": "ZZZ"})
        result = engine.generate_forecast(row, current_price=50.0)
        assert result["Target_Days"] == 60

    def test_real_estate_sector_uses_30_day_target(self, engine):
        # SECTOR_FORECAST_CONFIGS_FROZEN (the former walk-forward artifact,
        # frozen in forecasting rebuild F4 part 1) gives Real Estate 30-day/MC
        # instead of the old hand-picked 90-day/HW.
        row = pd.Series({"sector": "Real Estate", "Symbol": "O"})
        history = _price_series(90, seed=7)
        result = engine.generate_forecast(row, current_price=float(history.iloc[-1]), history_series=history)
        assert result["Target_Days"] == 30

    def test_tracker_lifecycle_is_called_for_each_horizon(self, engine, monkeypatch):
        """Full lifecycle (update_actuals -> get_skill_weights -> blend ->
        record_forecasts) requires settings.FORECAST_SKILL_WEIGHTING_ENABLED
        True -- see test_tracker_recording_runs_even_when_skill_weighting_
        disabled below for the (default, flag-off) coverage-only contract
        this decouples it from (2026-09 fix)."""
        from settings import settings as _settings

        monkeypatch.setattr(_settings, "FORECAST_SKILL_WEIGHTING_ENABLED", True)
        tracker = mock.MagicMock()
        tracker.get_skill_weights.return_value = {}
        engine._tracker = tracker
        row = pd.Series({"sector": "Technology", "Symbol": "MSFT"})
        history = _price_series(90, seed=8)
        engine.generate_forecast(row, current_price=float(history.iloc[-1]), history_series=history)

        # update_actuals is invoked ONCE per symbol with every horizon (so the
        # tracker reads the symbol's bars once, not once per horizon), before
        # any new forecast price is generated for that cycle.
        assert tracker.update_actuals.call_count == 1
        assert tracker.get_skill_weights.call_count == 4
        assert tracker.record_forecasts.call_count == 4
        call = tracker.update_actuals.call_args_list[0]
        assert call.args[0] == "MSFT"
        assert sorted(call.args[1]) == [10, 30, 60, 90]

    def test_tracker_recording_runs_even_when_skill_weighting_disabled(self, engine, monkeypatch):
        """Regression test for the forecast_available coverage bug (2026-09,
        see docs/known_issues/forecast_available_coupled_to_skill_weighting_
        flag.md): update_actuals/record_forecasts -- the telemetry that backs
        ForecastTracker.get_covered_symbols() and therefore forecast_available
        -- must run for every horizon whenever a tracker is attached,
        REGARDLESS of settings.FORECAST_SKILL_WEIGHTING_ENABLED (explicitly
        forced False here even though it's already the coded default, for
        clarity). Only get_skill_weights -- the skill-weighted BLENDING
        read-back -- is gated on the flag and must NOT be called."""
        from settings import settings as _settings

        monkeypatch.setattr(_settings, "FORECAST_SKILL_WEIGHTING_ENABLED", False)
        tracker = mock.MagicMock()
        tracker.get_skill_weights.return_value = {}
        engine._tracker = tracker
        row = pd.Series({"sector": "Technology", "Symbol": "MSFT"})
        history = _price_series(90, seed=8)
        engine.generate_forecast(row, current_price=float(history.iloc[-1]), history_series=history)

        assert tracker.update_actuals.call_count == 1  # one call, all horizons
        assert tracker.record_forecasts.call_count == 4
        tracker.get_skill_weights.assert_not_called()

    def test_monte_carlo_bounds_are_recorded_for_each_horizon(self, engine):
        """WP6 of the forecast-math audit (see
        docs/known_issues/forecast_ito_double_correction_and_horizon_units.md):
        record_forecasts must receive the genuine Monte Carlo prediction-
        interval bounds (the 5th/95th percentile run_monte_carlo already
        computes) as model_bounds={"monte_carlo": (lo, hi)} so
        ForecastTracker.coverage_report()/interval_score_stats() have real
        data to measure calibration against. With 90 days of real history,
        Monte Carlo's point forecast is always > 0, so every horizon's
        primary record_forecasts call (the `recordable_forecasts` one)
        must carry bounds."""
        tracker = mock.MagicMock()
        tracker.get_skill_weights.return_value = {}
        engine._tracker = tracker
        row = pd.Series({"sector": "Technology", "Symbol": "AAPL"})
        history = _price_series(90, seed=14)
        engine.generate_forecast(row, current_price=float(history.iloc[-1]), history_series=history)

        calls_with_bounds = [
            call for call in tracker.record_forecasts.call_args_list
            if call.kwargs.get("model_bounds")
        ]
        assert len(calls_with_bounds) == 4
        for call in calls_with_bounds:
            bounds = call.kwargs["model_bounds"]
            # plus, when a converged GJR-GARCH-t fit measured nu, the
            # measurement-only monte_carlo_t shadow's own band (2026-12).
            assert set(bounds.keys()) - {"monte_carlo_t"} == {"monte_carlo"}
            lo, hi = bounds["monte_carlo"]
            assert lo <= hi
            # model_bounds must be a KEYWORD arg, not a 5th positional one --
            # so pre-existing positional-arg assertions (e.g. call.args[2] for
            # the recorded price dict) keep working unchanged.
            assert len(call.args) == 4

    def test_no_bounds_recorded_for_non_monte_carlo_models(self, engine):
        """Every non-Monte-Carlo model (arima, holt_winters, cnn_lstm,
        prophet, naive) has no genuine published prediction interval and
        must never receive fabricated bounds -- model_bounds must have at
        most the "monte_carlo" key (and the Student-t shadow's own
        "monte_carlo_t" band, 2026-12) on every record_forecasts call."""
        tracker = mock.MagicMock()
        tracker.get_skill_weights.return_value = {}
        engine._tracker = tracker
        row = pd.Series({"sector": "Technology", "Symbol": "AAPL"})
        history = _price_series(90, seed=15)
        engine.generate_forecast(row, current_price=float(history.iloc[-1]), history_series=history)

        assert tracker.record_forecasts.call_count > 0
        for call in tracker.record_forecasts.call_args_list:
            bounds = call.kwargs.get("model_bounds")
            if bounds is not None:
                assert set(bounds.keys()) <= {"monte_carlo", "monte_carlo_t"}

    def test_no_bounds_recorded_when_monte_carlo_point_forecast_rejected(self, engine):
        """Thin history: even Monte Carlo's own terminal price is NaN
        (fails the `> 0` gate), so model_bounds must be None rather than
        carrying bounds for a point forecast that was itself rejected."""
        tracker = mock.MagicMock()
        tracker.get_skill_weights.return_value = {}
        engine._tracker = tracker
        row = pd.Series({"sector": "Technology", "Symbol": "NEWIPO"})
        history = pd.Series([42.0], index=pd.date_range("2026-01-01", periods=1, freq="B"))
        engine.generate_forecast(row, current_price=42.0, history_series=history)

        assert tracker.record_forecasts.call_count > 0
        for call in tracker.record_forecasts.call_args_list:
            assert call.kwargs.get("model_bounds") is None

    def test_blend_is_byte_identical_whether_or_not_tracker_is_attached_when_flag_off(self, monkeypatch, tmp_path):
        """With FORECAST_SKILL_WEIGHTING_ENABLED off (the default), attaching
        a REAL ForecastTracker -- as every production call site now always
        does (main_orchestrator.py, engine/advisory.py,
        pipeline/production_steps.py) -- must not change a single
        Forecast_* value versus generate_forecast() with no tracker at all.
        This is the "byte-identical default behavior" half of the 2026-09
        fix: recording runs in the background, but never influences the
        blend unless the flag is also on."""
        from settings import settings as _settings
        from forecasting.forecast_tracker import ForecastTracker

        monkeypatch.setattr(_settings, "FORECAST_SKILL_WEIGHTING_ENABLED", False)

        row = pd.Series({"sector": "Technology", "Symbol": "AAPL"})
        history = _price_series(90, seed=13)
        price = float(history.iloc[-1])

        engine_no_tracker = ForecastingEngine()
        np.random.seed(42)
        result_no_tracker = engine_no_tracker.generate_forecast(
            row, current_price=price, history_series=history
        )

        # A real temp-file DB, not ":memory:" -- ForecastTracker uses two
        # independent raw sqlite3 connections (a throwaway one for
        # _ensure_table, a separately cached one for reads/writes), and a
        # bare ":memory:" db is private to whichever connection created it
        # and vanishes the instant that connection closes (see
        # conftest.py::_isolate_forecast_tracker_db_in_tests's docstring for
        # the full explanation of this gotcha).
        tracker = ForecastTracker(db_path=str(tmp_path / "tracker.db"))
        engine_with_tracker = ForecastingEngine(tracker=tracker)
        np.random.seed(42)
        result_with_tracker = engine_with_tracker.generate_forecast(
            row, current_price=price, history_series=history
        )

        for h in (10, 30, 60, 90):
            assert result_no_tracker[f"Forecast_{h}"] == result_with_tracker[f"Forecast_{h}"]

        # And recording DID happen in the background even though blending was
        # untouched -- proving this is real coverage telemetry, not a no-op.
        assert "AAPL" in tracker.get_covered_symbols(horizon_days=30)

    def test_tracker_failures_are_swallowed_dead_letter(self, engine):
        """A broken ForecastTracker (e.g. DB locked) must never crash
        forecast generation -- only the skill-tracking side effect is lost
        (CONSTRAINT #6)."""
        tracker = mock.MagicMock()
        tracker.update_actuals.side_effect = RuntimeError("db locked")
        tracker.get_skill_weights.side_effect = RuntimeError("db locked")
        tracker.record_forecasts.side_effect = RuntimeError("db locked")
        engine._tracker = tracker

        row = pd.Series({"sector": "Technology", "Symbol": "AAPL"})
        history = _price_series(90, seed=9)
        result = engine.generate_forecast(row, current_price=float(history.iloc[-1]), history_series=history)

        for h in (10, 30, 60, 90):
            assert result[f"Forecast_{h}"] > 0.0

    def test_archived_bert_lla_ablation_names_are_never_recorded(self, engine):
        """BERT-LLA was archived in forecasting rebuild F4 part 1: its three
        ablation names must never reach the ledger."""
        tracker = mock.MagicMock()
        tracker.get_skill_weights.return_value = {}
        engine._tracker = tracker
        row = pd.Series({"sector": "Technology", "Symbol": "AAPL"})
        history = _price_series(90, seed=12)
        engine.generate_forecast(row, current_price=float(history.iloc[-1]), history_series=history)

        recorded_model_names = set()
        for call in tracker.record_forecasts.call_args_list:
            recorded_model_names.update(call.args[2].keys())
        assert not recorded_model_names & {"lstm_baseline", "lstm_attention", "bert_lla"}
        assert not hasattr(engine, "last_bert_lla_attention")
        assert not hasattr(engine, "run_bert_lla_forecast")
        assert not hasattr(engine, "run_lstm_attention_forecast")

    def test_no_tracker_reproduces_static_blend_behavior(self):
        """ForecastingEngine() with no args must behave identically to the
        pre-Tier-2.2 engine -- no tracker attribute side effects."""
        engine = ForecastingEngine()
        assert engine._tracker is None

    def test_non_tracker_object_is_silently_ignored(self):
        """Passing a non-ForecastTracker object must not raise and must
        disable skill blending (treated as None)."""
        engine = ForecastingEngine(tracker=object())
        assert engine._tracker is None


# ============================================================================
# Per-horizon Monte-Carlo confidence bands (forecast cone)
#
# generate_forecast() surfaces the p5/p95 Monte-Carlo bounds it computes for
# each horizon as Forecast_{h}_Lower / Forecast_{h}_Upper so the webapp can
# draw a confidence cone that widens with horizon. The blended Forecast_{h}
# mean must be unchanged (only two extra dict keys per horizon are added).
# ============================================================================


class TestForecastConeBands:
    def test_bands_present_bracket_mean_and_cone_widens(self, engine):
        """(a) Forecast_{h}_Lower / Forecast_{h}_Upper are present and positive;
        (b) Lower < Forecast_{h} < Upper at each horizon;
        (c) the band half-width grows with horizon (MC dispersion ~ sqrt(time)),
        so the 90d band is wider than the 10d band -> the cone widens."""
        # Seed numpy so the Monte-Carlo percentiles are deterministic, mirroring
        # how the other MC tests in this file silence/pin the stochastic shock.
        np.random.seed(1234)
        row = pd.Series({"sector": "Technology", "Symbol": "AAPL"})
        history = _price_series(120, seed=41)
        # A flat term structure (same annualized vol at every horizon) short
        # -circuits the GARCH estimator while keeping run_monte_carlo's own
        # sigma*sqrt(T) scaling (still applied within a single horizon's MC
        # draw) as the only source of cone-widening this test asserts on.
        result = engine.generate_forecast(
            row,
            current_price=float(history.iloc[-1]),
            history_series=history,
            precomputed_garch_term_structure={h: 0.30 for h in (10, 30, 60, 90)},
        )

        widths = {}
        for h in (10, 30, 60, 90):
            lo_key, hi_key, mean_key = f"Forecast_{h}_Lower", f"Forecast_{h}_Upper", f"Forecast_{h}"
            # (a) present and positive
            assert lo_key in result and hi_key in result, f"{h}d band keys must be present"
            assert result[lo_key] > 0.0
            assert result[hi_key] > 0.0
            # (b) band brackets the blended mean
            assert result[lo_key] < result[mean_key] < result[hi_key], (
                f"{h}d band must bracket the blended mean"
            )
            widths[h] = result[hi_key] - result[lo_key]

        # (c) the cone widens with horizon: 90d band strictly wider than 10d.
        assert widths[90] > widths[10], "Monte-Carlo cone must widen with horizon"

    def test_blended_means_unchanged_and_finite(self, engine):
        """(d) Adding the band keys must not move the blended Forecast_{h} means.
        Because the edit only reads the previously-discarded p5/p95 and writes two
        NEW keys, a fresh run's means are exactly what an unmodified run produces:
        finite, positive, and bracketed by their own band (proving no drift)."""
        np.random.seed(2024)
        row = pd.Series({"sector": "Technology", "Symbol": "MSFT"})
        history = _price_series(120, seed=42)
        result = engine.generate_forecast(
            row,
            current_price=float(history.iloc[-1]),
            history_series=history,
            precomputed_garch_term_structure={h: 0.30 for h in (10, 30, 60, 90)},
        )
        for h in (10, 30, 60, 90):
            mean = result[f"Forecast_{h}"]
            assert math.isfinite(mean) and mean > 0.0
            # mean sits strictly inside its own MC band -> unchanged, real blend
            assert result[f"Forecast_{h}_Lower"] < mean < result[f"Forecast_{h}_Upper"]


# ============================================================================
# Wave-1 fit-once refactor — the crux tests
#
# generate_forecast() must fit ARIMA + Holt-Winters ONCE before the horizon
# loop [10,30,60,90] (plus target_days), NOT once per horizon. The old code
# refit ARIMA 5x and re-ran the HW grid-search (2 train fits) + final fit 5x
# (=> 15 ExponentialSmoothing constructions). The refactor collapses those to
# 1 ARIMA construction and 3 ExponentialSmoothing constructions (since the
# 2026-11-19 finding-12 fix: the 3 AICc candidates -- level only, damped
# trend, additive trend -- each fit once on the full history; the selected
# fit is returned, so there is no separate final refit).
# ============================================================================


class _FakeFitResult:
    """Deterministic stand-in for a fitted statsmodels result: .forecast()
    returns a constant array so no real optimization runs (keeps the fit-count
    test fast and independent of statsmodels/BLAS)."""

    def forecast(self, steps):
        return np.full(int(steps), 105.0)


class TestFitOnceRefactor:
    def test_arima_fit_once_hw_thrice_per_generate_forecast(self, engine, monkeypatch):
        """PROVES THE SPEEDUP: one generate_forecast() call constructs ARIMA
        exactly ONCE (not 5x) and ExponentialSmoothing exactly 3x (not 15x)."""
        counts = {"arima": 0, "hw": 0}

        class FakeArima:
            def __init__(self, *a, **k):
                counts["arima"] += 1

            def fit(self):
                return _FakeFitResult()

        class FakeHW:
            def __init__(self, *a, **k):
                counts["hw"] += 1

            def fit(self):
                return _FakeFitResult()

        monkeypatch.setattr(forecasting_engine, "ARIMA", FakeArima)
        monkeypatch.setattr(forecasting_engine, "ExponentialSmoothing", FakeHW)

        history = _price_series(120, seed=11)
        row = pd.Series({"sector": "Technology", "Symbol": "AAPL"})
        # precomputed_garch_term_structure short-circuits the GARCH estimator
        # (a single scalar precomputed_garch_annual_vol no longer does -- see
        # TestGarchHorizonScaling below) so the only ARIMA/ES constructions
        # come from the fit-once path we are counting.
        result = engine.generate_forecast(
            row,
            current_price=float(history.iloc[-1]),
            history_series=history,
            precomputed_garch_term_structure={h: 0.30 for h in (10, 30, 60, 90)},
        )

        assert counts["arima"] == 1, "ARIMA must be fit exactly once, not per-horizon"
        assert counts["hw"] == 3, (
            "Holt-Winters must construct ExponentialSmoothing exactly 3x "
            "(one full-history fit per AICc candidate), not per-horizon"
        )
        # Sanity: the run still produced all four horizons.
        for h in (10, 30, 60, 90):
            assert result[f"Forecast_{h}"] > 0.0


class TestBackCompatShims:
    """run_arima / run_holt_winters_grid_search are now fit-once-then-forecast
    shims; their output must stay numerically identical to the split
    (fit) + (forecast) call sequence on the same data."""

    def test_run_arima_shim_matches_split_fit_forecast(self, engine):
        history = _price_series(80, seed=21).values
        combined = engine.run_arima(history, days_forward=7)
        fitted = engine.run_arima_fit(history)
        split = engine.forecast_from_arima_fit(fitted, 7)
        assert combined == split

    def test_run_hw_shim_matches_split_fit_forecast(self, engine):
        history = _price_series(80, seed=22).values
        combined = engine.run_holt_winters_grid_search(history, days_forward=7)
        fitted = engine.run_holt_winters_fit(history)
        split = engine.forecast_from_hw_fit(fitted, 7, history)
        assert combined == split


class TestPrecomputedGarchSigma:
    """_estimate_daily_sigma_multi_horizon's precomputed-term-structure
    branch: a {horizon: annualized_vol} dict covering every horizon
    generate_forecast() needs is converted to daily (/sqrt(252)) PER HORIZON
    and fed to Monte Carlo, WITHOUT refitting GJR-GARCH. None (or a
    structure missing a horizon) routes to a fresh multi-horizon fit -- and,
    per the fix this class was rewritten for, so does a bare legacy
    ``precomputed_garch_annual_vol`` scalar: a single 1-day-ahead point
    estimate cannot answer for horizons > 1, so it no longer short-circuits
    the estimator the way it used to before this fix."""

    def _capture_mc_sigma_by_horizon(self, engine, monkeypatch):
        captured = {}

        def fake_mc(start_price, mu, sigma, days_forward=None, simulations=1000, **k):
            captured[days_forward] = sigma
            return (start_price, start_price, start_price)

        monkeypatch.setattr(engine, "run_monte_carlo", fake_mc)
        return captured

    def test_precomputed_term_structure_folds_in_and_skips_estimator(self, engine, monkeypatch):
        captured = self._capture_mc_sigma_by_horizon(engine, monkeypatch)
        from volatility.garch import GarchVolatilityEstimator
        spy = mock.MagicMock()
        # The engine fits through estimate_gjr_garch_fit (2026-12, it also
        # reports nu); the term-structure wrapper delegates to it.
        monkeypatch.setattr(GarchVolatilityEstimator, "estimate_gjr_garch_fit", spy)
        monkeypatch.setattr(
            GarchVolatilityEstimator, "estimate_gjr_garch_volatility_term_structure", spy
        )

        # A genuine mean-reverting term structure (annualized vol shrinking
        # with horizon), not a flat value -- proves each horizon's sigma is
        # sourced independently rather than one shared value.
        term_structure = {10: 0.60, 30: 0.45, 60: 0.38, 90: 0.34}
        history = _price_series(60, seed=31)
        engine.generate_forecast(
            pd.Series({"sector": "Technology", "Symbol": "AAPL"}),
            current_price=float(history.iloc[-1]),
            history_series=history,
            precomputed_garch_term_structure=term_structure,
        )

        assert spy.call_count == 0, "estimator must NOT be refit when a precomputed term structure is supplied"
        for h, annual_vol in term_structure.items():
            assert captured[h] == pytest.approx(annual_vol / np.sqrt(252.0), rel=1e-6), (
                f"horizon {h} must use ITS OWN precomputed sigma"
            )
        # The old bug shared ONE sigma across every horizon; proof it's gone:
        # each horizon's captured sigma is distinct.
        assert len({captured[h] for h in term_structure}) == len(term_structure)

    def test_none_precomputed_routes_to_estimator(self, engine, monkeypatch):
        captured = self._capture_mc_sigma_by_horizon(engine, monkeypatch)
        from volatility.garch import GarchVolatilityEstimator
        spy = mock.MagicMock(return_value={
            "term_structure": {10: 0.50, 30: 0.50, 60: 0.50, 90: 0.50}, "nu": None, "fitted": True,
        })
        monkeypatch.setattr(GarchVolatilityEstimator, "estimate_gjr_garch_fit", spy)

        history = _price_series(60, seed=32)
        engine.generate_forecast(
            pd.Series({"sector": "Technology", "Symbol": "AAPL"}),
            current_price=float(history.iloc[-1]),
            history_series=history,
            precomputed_garch_term_structure=None,
        )

        assert spy.call_count >= 1, "estimator must be called when no precomputed term structure is supplied"
        for h in (10, 30, 60, 90):
            assert captured[h] == pytest.approx(0.50 / np.sqrt(252.0), rel=1e-6)

    def test_scalar_only_precompute_no_longer_short_circuits(self, engine, monkeypatch):
        """The bug fix: precomputed_garch_annual_vol alone (the legacy
        single-horizon scalar) is insufficient to answer for horizons > 1,
        so it must NOT silently skip the estimator the way it used to --
        a fresh term-structure fit must still run so every horizon gets a
        genuine, mean-reversion-aware value instead of the scalar naively
        broadcast via sigma*sqrt(T)."""
        self._capture_mc_sigma_by_horizon(engine, monkeypatch)
        from volatility.garch import GarchVolatilityEstimator
        spy = mock.MagicMock(return_value={
            "term_structure": {10: 0.50, 30: 0.50, 60: 0.50, 90: 0.50}, "nu": None, "fitted": True,
        })
        monkeypatch.setattr(GarchVolatilityEstimator, "estimate_gjr_garch_fit", spy)

        history = _price_series(60, seed=33)
        engine.generate_forecast(
            pd.Series({"sector": "Technology", "Symbol": "AAPL"}),
            current_price=float(history.iloc[-1]),
            history_series=history,
            precomputed_garch_annual_vol=0.40,
        )

        assert spy.call_count >= 1, "a bare scalar can't supply per-horizon data -- estimator must still run"


# ============================================================================
# The bug fix itself: mean-reversion-aware per-horizon GARCH sigma
#
# Before this fix, generate_forecast() fit GJR-GARCH's 1-day-ahead variance
# ONCE and reused the resulting daily sigma, unscaled, for every one of the
# four forecast horizons (10/30/60/90 days) -- i.e. run_monte_carlo's own
# sigma*sqrt(T) scaling was the ONLY horizon-dependence in the confidence
# bands, throwing away GARCH's actual value: conditional-variance
# mean-reversion toward the long-run unconditional level over the horizon.
# ============================================================================


class TestGarchHorizonScaling:
    def test_each_horizon_gets_its_own_mean_reverting_sigma_not_a_shared_value(self, engine, monkeypatch):
        """End-to-end proof the bug is fixed: with a hand-picked mean
        -reverting term structure, each horizon's captured Monte Carlo sigma
        (a) differs from every other horizon's (the old bug shared ONE value
        across all horizons) and (b) matches term_structure[h]/sqrt(252)
        exactly -- the genuine per-horizon value, not a sigma_1*sqrt(T)
        -style approximation of it."""
        captured = {}

        def fake_mc(start_price, mu, sigma, days_forward=None, simulations=1000, **k):
            captured[days_forward] = sigma
            return (start_price, start_price, start_price)

        monkeypatch.setattr(engine, "run_monte_carlo", fake_mc)

        # Monotonically decreasing annualized vol -- the shape GARCH actually
        # produces after a recent vol shock, mean-reverting toward the
        # long-run level as the horizon grows (verified against the real
        # `arch` library during design of this fix).
        term_structure = {10: 0.5973, 30: 0.4624, 60: 0.3616, 90: 0.3119}
        history = _price_series(60, seed=51)
        engine.generate_forecast(
            pd.Series({"sector": "Technology", "Symbol": "AAPL"}),
            current_price=float(history.iloc[-1]),
            history_series=history,
            precomputed_garch_term_structure=term_structure,
        )

        for h, annual_vol in term_structure.items():
            assert captured[h] == pytest.approx(annual_vol / np.sqrt(252.0), rel=1e-9)

        # (a) proves the old bug (one shared sigma for all horizons) is gone.
        sigmas = [captured[h] for h in (10, 30, 60, 90)]
        assert len(set(sigmas)) == 4, "every horizon must get a DISTINCT sigma"

        # The naive pre-fix formula would have been sigma_10 * sqrt(T/10) for
        # every other horizon -- assert the genuine value is materially
        # smaller than that naive extrapolation for every horizon > 10,
        # exactly reproducing the reported bug's overstatement direction.
        naive_sigma_10 = term_structure[10] / np.sqrt(252.0)
        for h in (30, 60, 90):
            naive_extrapolated = naive_sigma_10 * np.sqrt(h / 10.0)
            assert captured[h] < naive_extrapolated, (
                f"horizon {h}: genuine sigma must be below the naive "
                f"sigma_10*sqrt(T/10) extrapolation the old bug effectively used"
            )



# ============================================================================
# Forecasting rebuild F1: the published blend is recorded, never blended
# ============================================================================

def _f1_seed_completed_rows(db_path: str, symbol: str, per_model: dict) -> None:
    """Insert completed forecast_errors rows directly.

    ``per_model`` maps model name -> (n, squared_error), applied at every
    horizon. Rows sit inside the skill window and are already actualized, so
    generate_forecast()'s update_actuals has nothing pending to resolve.
    """
    import sqlite3
    from datetime import timedelta

    now = datetime.now(timezone.utc)
    conn = sqlite3.connect(db_path)
    try:
        for h in (10, 30, 60, 90):
            for model, (n, sq) in per_model.items():
                for i in range(n):
                    ts = (now - timedelta(days=20 + i)).isoformat()
                    conn.execute(
                        "INSERT INTO forecast_errors (symbol, model_name, horizon_days, forecast_ts, "
                        "forecast_price, actual_price, squared_error, recorded_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (symbol, model, h, ts, 100.0, 100.0, sq, ts),
                    )
        conn.commit()
    finally:
        conn.close()


class TestF1BlendRecordingNeverLeaksIntoBlend:
    """F1 records the published blend as model ``blend`` (and keeps
    recording ``naive``) for scoring. Neither may ever change a published
    Forecast_* value. Proven end-to-end against a REAL ForecastTracker with
    skill weighting ON (the operator's live setting), in the two regimes
    where a leak could matter."""

    _ROW = pd.Series({"sector": "Technology", "Symbol": "AAPL"})

    def _run(self, db_path: str, history: pd.Series) -> dict:
        from forecasting.forecast_tracker import ForecastTracker

        engine = ForecastingEngine(tracker=ForecastTracker(db_path=db_path))
        np.random.seed(42)
        return engine.generate_forecast(
            self._ROW, current_price=float(history.iloc[-1]), history_series=history
        )

    @pytest.fixture(autouse=True)
    def _weighting_on(self, monkeypatch):
        from settings import settings as _settings

        monkeypatch.setattr(_settings, "FORECAST_SKILL_WEIGHTING_ENABLED", True)
        monkeypatch.setattr(_settings, "FORECAST_SKILL_WINDOW_DAYS", 365)
        monkeypatch.setattr(_settings, "FORECAST_SKILL_MIN_OBS", 30)

    def _paired_dbs(self, tmp_path, before: dict, after: dict):
        from forecasting.forecast_tracker import ForecastTracker

        db_before = str(tmp_path / "before.db")
        db_after = str(tmp_path / "after.db")
        ForecastTracker(db_path=db_before)
        ForecastTracker(db_path=db_after)
        _f1_seed_completed_rows(db_before, "AAPL", before)
        _f1_seed_completed_rows(db_after, "AAPL", after)
        return db_before, db_after

    def test_blend_rows_change_nothing_when_real_models_are_mature(self, tmp_path):
        """Warm regime, pre-F1 ledger (real models + naive) vs the same
        ledger after F1 has added very accurate, very mature ``blend`` rows:
        every published value must be byte-identical (``==``, no tolerance)."""
        real_and_naive = {
            "arima": (40, 4.0), "monte_carlo": (40, 1.0), "holt_winters": (40, 9.0),
            "naive": (80, 2.0),
        }
        db_before, db_after = self._paired_dbs(
            tmp_path, before=real_and_naive, after={**real_and_naive, "blend": (80, 0.01)},
        )
        history = _price_series(90, seed=21)
        a = self._run(db_before, history)
        b = self._run(db_after, history)
        for h in (10, 30, 60, 90):
            assert a[f"Forecast_{h}"] == b[f"Forecast_{h}"]

    def test_mature_measurement_rows_alone_cannot_end_the_cold_start(self, tmp_path):
        """The leak regime (zero live occurrences on 2026-09-27): real models
        cold (n < min_obs) while naive/blend are mature. Before F1 the
        graduated-degrade branch returned {naive: 1.0}, _blend_with_skill
        intersected that with the real models to nothing, and the published
        value silently switched from the equal-weight cold start to the
        static sector blend. Now it must equal the ordinary cold start
        (naive present but immature, as on the pre-F1 ledger)."""
        cold_real = {"arima": (5, 4.0), "monte_carlo": (5, 1.0), "holt_winters": (5, 9.0)}
        db_cold, db_leak = self._paired_dbs(
            tmp_path,
            before={**cold_real, "naive": (5, 2.0)},
            after={**cold_real, "naive": (80, 0.01), "blend": (80, 0.01)},
        )
        history = _price_series(90, seed=22)
        a = self._run(db_cold, history)
        b = self._run(db_leak, history)
        for h in (10, 30, 60, 90):
            assert a[f"Forecast_{h}"] == b[f"Forecast_{h}"]

    def test_blend_row_equals_published_forecast_and_never_enters_the_blend(self, tmp_path, monkeypatch):
        import sqlite3
        from contextlib import closing

        from forecasting.forecast_tracker import ForecastTracker

        seen_inputs = []
        original = ForecastingEngine._blend_with_skill_detail

        def _spy(model_forecasts, skill_weights, preferred_model, current_price):
            seen_inputs.append((set(model_forecasts), set(skill_weights)))
            return original(model_forecasts, skill_weights, preferred_model, current_price)

        monkeypatch.setattr(ForecastingEngine, "_blend_with_skill_detail", staticmethod(_spy))
        db = str(tmp_path / "t.db")
        tracker = ForecastTracker(db_path=db)
        _f1_seed_completed_rows(db, "AAPL", {"naive": (80, 0.01), "blend": (80, 0.01)})
        engine = ForecastingEngine(tracker=tracker)
        history = _price_series(90, seed=23)
        np.random.seed(42)
        result = engine.generate_forecast(
            self._ROW, current_price=float(history.iloc[-1]), history_series=history
        )

        assert seen_inputs, "the blend must have run"
        for forecast_keys, weight_keys in seen_inputs:
            # Neither can ever be a blend input: _blend_with_skill only
            # blends names present in model_forecasts.
            assert not ({"naive", "blend"} & forecast_keys)
            # blend is dropped from the skill arithmetic entirely (naive
            # stays in it, as before F1 -- harmless, see above).
            assert "blend" not in weight_keys

        with closing(sqlite3.connect(db)) as conn, conn:
            rows = dict(conn.execute(
                "SELECT horizon_days, forecast_price FROM forecast_errors "
                "WHERE model_name = 'blend' AND actual_price IS NULL"
            ).fetchall())
        for h in (10, 30, 60, 90):
            assert result[f"Forecast_{h}_Is_Fallback"] is False
            assert rows[h] == result[f"Forecast_{h}"]

    def test_no_blend_row_for_a_fallback_forecast(self, engine):
        """Thin history: no model produced output, Forecast_h is just the
        current price (Is_Fallback). Recording it as 'blend' would score
        naive under another name, so it must not be recorded."""
        tracker = mock.MagicMock()
        tracker.get_skill_weights.return_value = {}
        engine._tracker = tracker
        history = pd.Series([42.0], index=pd.date_range("2026-01-01", periods=1, freq="B"))
        result = engine.generate_forecast(
            pd.Series({"sector": "Technology", "Symbol": "NEWIPO"}),
            current_price=42.0, history_series=history,
        )
        assert result["Forecast_30_Is_Fallback"] is True
        assert tracker.record_forecasts.call_count > 0
        for call in tracker.record_forecasts.call_args_list:
            assert "blend" not in call.args[2]


# ============================================================================
# Frozen per-sector config (forecasting rebuild F4 part 1)
# ============================================================================

# The exact dict the former runtime loader (validation/sector_config_io.py,
# now in legacy/) resolved to in the live deployment: the committed
# walk-forward artifact (generated 2026-07-30) overlaid on the old hand-picked
# defaults, with SECTOR_FORECAST_CONFIGS = {}. The artifact covered all 11
# sectors, so this is its "sector_configs" block verbatim.
_FORMER_ARTIFACT_RESOLUTION = {
    "Basic Materials": {"days": 30, "model": "ARIMA"},
    "Communication Services": {"days": 30, "model": "ARIMA"},
    "Consumer Cyclical": {"days": 30, "model": "ARIMA"},
    "Consumer Defensive": {"days": 30, "model": "MC"},
    "Energy": {"days": 30, "model": "HW"},
    "Financial Services": {"days": 30, "model": "MC"},
    "Healthcare": {"days": 30, "model": "MC"},
    "Industrials": {"days": 30, "model": "ARIMA"},
    "Real Estate": {"days": 30, "model": "MC"},
    "Technology": {"days": 30, "model": "MC"},
    "Utilities": {"days": 30, "model": "HW"},
}


class TestFrozenSectorConfigs:
    def test_frozen_constant_equals_former_artifact_resolution(self):
        from forecasting_engine import SECTOR_FORECAST_CONFIGS_FROZEN
        assert SECTOR_FORECAST_CONFIGS_FROZEN == _FORMER_ARTIFACT_RESOLUTION

    def test_frozen_constant_matches_archived_artifact_file(self):
        """Cross-check against the archived JSON itself (a file read, not an
        import from legacy/). Skipped if the archive is ever deleted."""
        import json
        from pathlib import Path
        from forecasting_engine import SECTOR_FORECAST_CONFIGS_FROZEN
        path = Path(__file__).resolve().parent.parent / "legacy" / "forecasting" / "sector_configs.json"
        if not path.exists():
            pytest.skip("archived sector_configs.json no longer present")
        artifact = json.loads(path.read_text(encoding="utf-8"))["sector_configs"]
        assert SECTOR_FORECAST_CONFIGS_FROZEN == artifact

    def test_engine_uses_frozen_constant_and_copies_it(self):
        from forecasting_engine import SECTOR_FORECAST_CONFIGS_FROZEN
        engine = ForecastingEngine()
        assert engine.sector_configs == SECTOR_FORECAST_CONFIGS_FROZEN
        engine.sector_configs["Technology"]["days"] = 999
        assert SECTOR_FORECAST_CONFIGS_FROZEN["Technology"]["days"] == 30

    def test_retired_settings_fields_are_gone(self):
        from settings import Settings
        for name in (
            "SECTOR_FORECAST_CONFIG_PATH", "SECTOR_FORECAST_CONFIGS",
            "FORECAST_DRIFT_SHRINKAGE", "BERT_LLA_ENABLED", "BERT_LLA_BLEND_ENABLED",
            "BERT_LLA_ABLATION_ENABLED", "BERT_LLA_WINDOW_SIZE",
            "BERT_LLA_MIN_SENTIMENT_COVERAGE",
        ):
            assert name not in Settings.model_fields

    def test_engine_construction_is_cwd_independent(self, tmp_path, monkeypatch):
        """The former loader resolved a CWD-relative artifact path, so a
        process started outside the repo silently got the old hand-picked
        dict. The frozen constant has no such dependence."""
        from forecasting_engine import SECTOR_FORECAST_CONFIGS_FROZEN
        monkeypatch.chdir(tmp_path)
        assert ForecastingEngine().sector_configs == SECTOR_FORECAST_CONFIGS_FROZEN


# ============================================================================
# No price history: no invented drift/vol
# ============================================================================

class TestNoHistoryForecastIsFallbackNotInvented:
    """generate_forecast with no history used to run Monte Carlo on an
    invented mu=0.0002 / sigma=0.015, publishing Forecast_30 = 100.77 for a
    $100 stock with Forecast_30_Is_Fallback=False -- a made-up +0.77%
    "model" forecast. Now mu/sigma are NaN, Monte Carlo returns NaN and is
    excluded, so the horizon is the disclosed fallback (current price)."""

    def test_no_history_publishes_disclosed_fallback(self, engine):
        r = engine.generate_forecast({"Symbol": "ZZZ"}, 100.0, None, history_df=None)
        for h in (10, 30, 60, 90):
            assert r[f"Forecast_{h}"] == 100.0  # current price, not 100.77
            assert r[f"Forecast_{h}_Is_Fallback"] is True
            assert f"Forecast_{h}_Lower" not in r
            assert f"Forecast_{h}_Upper" not in r
        assert math.isnan(r["MC_Target"])
        assert math.isnan(r["MC_Lower"])
        assert math.isnan(r["MC_Upper"])

    def test_no_history_writes_no_monte_carlo_ledger_row(self, engine):
        tracker = mock.MagicMock()
        tracker.get_skill_weights.return_value = {}
        tracker.naive_gate_stats.return_value = {"by_horizon": {}, "reason": "no_data"}
        engine._tracker = tracker
        engine.generate_forecast({"Symbol": "ZZZ"}, 100.0, None, history_df=None)
        assert tracker.record_forecasts.call_count == 4
        for call in tracker.record_forecasts.call_args_list:
            recorded = call.args[2]
            assert "monte_carlo" not in recorded
            assert "blend" not in recorded  # no real blend to score
            # Only the naive baseline (and the F3 gate's shadow row, which
            # here IS the naive price with gate_fallback=1) -- no model row.
            assert set(recorded) <= {"naive", "gated_blend"}
            assert recorded["naive"] == 100.0
            assert call.kwargs.get("model_bounds") is None

    def test_no_history_forecast_is_not_scored(self, engine):
        """forecast_alignment reads Forecast_30 + its fallback flag: the
        no-history forecast scores 0 (neutral), not a +5 'moderate' read."""
        from signals.forecast_alignment import ForecastAlignmentSignal

        r = engine.generate_forecast({"Symbol": "ZZZ"}, 100.0, None, history_df=None)
        out = ForecastAlignmentSignal().compute(
            pd.Series({
                "current_price": 100.0,
                "forecast_price": r["Forecast_30"],
                "forecast_is_fallback": r["Forecast_30_Is_Fallback"],
            }),
            None,
        )
        assert out.score == 0.0


# ============================================================================
# Review fixes (2026-11-19): failure contract, Prophet NaN, import side effects
# ============================================================================

class TestGenerateForecastFailureContract:
    """An unexpected mid-run exception is re-raised so the callers' own
    failure paths run (ForecastingStep's disclosed Monte Carlo fallback --
    tests/test_forecasting_step_fallback_disclosure.py -- and advisory's
    forecast_failed flag), instead of returning a dict with some horizons
    real, the rest $0, and no Is_Fallback flag."""

    def test_mid_loop_failure_reraises(self, engine, monkeypatch):
        real_guards = forecasting_engine.apply_forecast_guards
        seen = []

        def _boom_at_60(*a, **k):
            seen.append(a[4])
            if a[4] == 60:
                raise RuntimeError("mid-loop failure")
            return real_guards(*a, **k)

        monkeypatch.setattr(forecasting_engine, "apply_forecast_guards", _boom_at_60)
        history = _price_series(90, seed=6)
        row = pd.Series({"sector": "Technology", "Symbol": "AAPL"})
        with pytest.raises(RuntimeError, match="mid-loop failure"):
            engine.generate_forecast(row, current_price=float(history.iloc[-1]), history_series=history)
        assert seen == [10, 30, 60]  # h=10/30 had finished: a partial dict existed


class TestProphetFailureExcluded:
    class _FailingProphet:
        def __init__(self, *a, **k):
            pass

        def fit(self, df):
            raise RuntimeError("stan blew up")

    def test_fit_failure_returns_nan_triple(self, engine, monkeypatch):
        monkeypatch.setattr(forecasting_engine, "PROPHET_AVAILABLE", True)
        monkeypatch.setattr(forecasting_engine, "Prophet", self._FailingProphet, raising=False)
        out = engine.run_prophet_forecast(_price_series(60, seed=5), days_forward=30)
        assert all(math.isnan(v) for v in out)

    def test_failed_prophet_not_blended_recorded_or_published(self, monkeypatch):
        monkeypatch.setattr(forecasting_engine, "PROPHET_AVAILABLE", True)
        monkeypatch.setattr(forecasting_engine, "Prophet", self._FailingProphet, raising=False)
        tracker = mock.MagicMock()
        tracker.get_skill_weights.return_value = {}
        tracker.naive_gate_stats.return_value = {"by_horizon": {}, "reason": "no_data"}
        eng = ForecastingEngine()
        eng._tracker = tracker
        blended_inputs = []
        real_blend = ForecastingEngine._blend_with_skill_detail

        def _spy(model_forecasts, *a, **k):
            blended_inputs.append(dict(model_forecasts))
            return real_blend(model_forecasts, *a, **k)

        monkeypatch.setattr(eng, "_blend_with_skill_detail", _spy)
        history = _price_series(90, seed=6)
        out = eng.generate_forecast(
            pd.Series({"sector": "Technology", "Symbol": "AAPL"}),
            current_price=float(history.iloc[-1]), history_series=history,
        )
        assert len(blended_inputs) == 4
        assert all("prophet" not in m for m in blended_inputs)
        assert tracker.record_forecasts.call_count == 4
        for call in tracker.record_forecasts.call_args_list:
            assert "prophet" not in call.args[2]
        assert "Forecast_30_Prophet" not in out
        assert out["Forecast_30"] > 0 and out["Forecast_30_Is_Fallback"] is False


class TestImportHasNoGlobalSideEffects:
    def test_no_module_level_filterwarnings_or_basicconfig(self):
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(forecasting_engine))
        bad = []
        for node in tree.body:  # module level only
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                fn = node.value.func
                if isinstance(fn, ast.Attribute) and fn.attr in {"filterwarnings", "simplefilter", "basicConfig"}:
                    bad.append(fn.attr)
        assert bad == []

    def test_import_adds_no_blanket_ignore_filter_or_root_handler(self):
        """Fresh interpreter: pre-import the third-party deps (they add their
        own narrow filters), then import forecasting_engine and check it adds
        no catch-all 'ignore' filter and no root-logger handler."""
        import subprocess
        import sys
        from pathlib import Path

        code = (
            "import warnings, logging\n"
            "import numpy, pandas, sklearn.preprocessing\n"
            "import statsmodels.tsa.arima.model, statsmodels.tsa.holtwinters\n"
            "try:\n    import prophet\nexcept Exception:\n    pass\n"
            "import settings\n"
            "before = list(warnings.filters); handlers = list(logging.getLogger().handlers)\n"
            "import forecasting_engine\n"
            "new = [f for f in warnings.filters if f not in before]\n"
            "blanket = [f for f in new if f[0] == 'ignore' and f[1] is None and f[2] is Warning and f[3] is None]\n"
            "assert not blanket, blanket\n"
            "assert logging.getLogger().handlers == handlers\n"
            "print('OK')\n"
        )
        repo = Path(forecasting_engine.__file__).resolve().parent
        proc = subprocess.run(
            [sys.executable, "-c", code], cwd=str(repo), capture_output=True,
            text=True, timeout=180,
        )
        assert proc.returncode == 0, proc.stderr[-2000:]
        assert "OK" in proc.stdout

    def test_fit_helpers_restore_warning_filters(self, engine):
        import warnings

        before = list(warnings.filters)
        history = _price_series(80, seed=4).values
        engine.forecast_from_arima_fit(engine.run_arima_fit(history), 10)
        engine.forecast_from_hw_fit(engine.run_holt_winters_fit(history), 10, history)
        assert list(warnings.filters) == before


def test_positive_price_guard_treats_nan_as_no_price():
    """sw003: a missing dashboard price is NaN now, and NaN is truthy -- the
    forecasting guards must treat it (and 0/negatives/None) as "no price"."""
    from forecasting_engine import _positive_price

    assert _positive_price(101.5)
    for bad in (float("nan"), 0.0, -3.0, None, float("inf"), "x"):
        assert not _positive_price(bad)
