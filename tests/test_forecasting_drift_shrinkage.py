"""
tests/test_forecasting_drift_shrinkage.py
=========================================
2026-11-19 review, finding 12: forecasting_engine.py extrapolated each
window's trailing trend over h days in three places --

  * Monte Carlo's mu was the raw trailing mean daily log return
    (now ``ForecastingEngine.shrink_drift``: mu * max(0, 1 - 1/t^2));
  * ARIMA(1,1,1) was fit with ``trend='t'`` (a constant drift on the
    differenced series; now ``trend='n'``);
  * Holt-Winters always used an additive trend (now level-only competes with
    damped/additive trend, chosen by AICc on the full history).

These tests pin the new behavior, its NaN contract (CONSTRAINT #4) and that
nothing after the forecast origin reaches any of the three models.
"""

import math
from unittest import mock

import numpy as np
import pandas as pd
import pytest

import forecasting_engine
from forecasting_engine import ForecastingEngine


def _gbm(n: int, drift: float, vol: float, seed: int, start: float = 100.0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return start * np.exp(np.cumsum(rng.normal(drift, vol, n)))


def _series(values: np.ndarray) -> pd.Series:
    return pd.Series(values, index=pd.date_range("2024-01-01", periods=len(values), freq="B"), name="Close")


@pytest.fixture
def engine():
    return ForecastingEngine()


@pytest.fixture(autouse=True)
def _no_heavy_models(monkeypatch):
    """Prophet and CNN-LSTM are orthogonal to the drift fix and slow."""
    monkeypatch.setattr(forecasting_engine, "PROPHET_AVAILABLE", False)


# ============================================================================
# shrink_drift
# ============================================================================

class TestShrinkDrift:
    SIGMA = 0.02
    N = 360
    SE = SIGMA / math.sqrt(N)

    def test_weak_drift_is_shrunk_to_exactly_zero(self):
        # t = 0.5: indistinguishable from 0 -> no drift at all.
        assert ForecastingEngine.shrink_drift(0.5 * self.SE, self.SIGMA, self.N) == 0.0
        assert ForecastingEngine.shrink_drift(-0.5 * self.SE, self.SIGMA, self.N) == 0.0

    def test_t_of_exactly_one_is_shrunk_to_zero(self):
        assert ForecastingEngine.shrink_drift(self.SE, self.SIGMA, self.N) == 0.0

    @pytest.mark.parametrize("t", [3.0, 5.0, -3.0, -5.0])
    def test_strong_drift_is_mostly_kept_with_its_sign(self, t):
        mu = t * self.SE
        out = ForecastingEngine.shrink_drift(mu, self.SIGMA, self.N)
        assert out == pytest.approx(mu * (1.0 - 1.0 / t ** 2), rel=1e-12)
        assert math.copysign(1.0, out) == math.copysign(1.0, mu)
        assert abs(out) >= (8.0 / 9.0) * abs(mu) - 1e-15  # |t| >= 3 keeps >= 89%

    def test_magnitude_never_grows_and_sign_never_flips(self):
        for t in np.linspace(-8, 8, 161):
            mu = float(t) * self.SE
            out = ForecastingEngine.shrink_drift(mu, self.SIGMA, self.N)
            assert abs(out) <= abs(mu) + 1e-18
            assert out == 0.0 or math.copysign(1.0, out) == math.copysign(1.0, mu)

    def test_more_data_keeps_more_of_the_same_drift(self):
        mu = 0.001
        short = ForecastingEngine.shrink_drift(mu, self.SIGMA, 600)
        long = ForecastingEngine.shrink_drift(mu, self.SIGMA, 2400)
        assert 0.0 < short < long < mu

    def test_zero_drift_stays_zero(self):
        assert ForecastingEngine.shrink_drift(0.0, self.SIGMA, self.N) == 0.0

    def test_zero_volatility_keeps_drift_whole(self):
        # sigma ~ 0 -> unbounded t-statistic -> nothing to shrink.
        assert ForecastingEngine.shrink_drift(0.001, 0.0, self.N) == 0.001
        assert ForecastingEngine.shrink_drift(0.0, 0.0, self.N) == 0.0

    @pytest.mark.parametrize(
        "mu, sigma, n",
        [
            (float("nan"), 0.02, 360),
            (0.001, float("nan"), 360),
            (float("inf"), 0.02, 360),
            (0.001, float("inf"), 360),
            (None, 0.02, 360),
            (0.001, None, 360),
            ("x", 0.02, 360),
            (0.001, -0.02, 360),  # a negative volatility is not a measurement
            (0.001, 0.02, 1),     # one return: no standard error
            (0.001, 0.02, 0),
        ],
    )
    def test_unmeasurable_inputs_return_nan_never_zero(self, mu, sigma, n):
        out = ForecastingEngine.shrink_drift(mu, sigma, n)
        assert isinstance(out, float)
        assert math.isnan(out)

    def test_nan_drift_makes_monte_carlo_nan(self, engine):
        mu = ForecastingEngine.shrink_drift(0.001, 0.02, 1)
        assert all(math.isnan(x) for x in engine.run_monte_carlo(100.0, mu, 0.02, 30))


class TestGenerateForecastUsesShrunkDrift:
    """Both run_monte_carlo call sites get the shrunk drift, never the raw mean."""

    def _captured_mu(self, engine, monkeypatch, prices, sector="Technology"):
        seen = []
        real = engine.run_monte_carlo

        def spy(start_price, mu, sigma, days_forward, **kw):
            seen.append(mu)
            return real(start_price, mu, sigma, days_forward, **kw)

        monkeypatch.setattr(engine, "run_monte_carlo", spy)
        s = _series(prices)
        engine.generate_forecast(
            {"sector": sector, "Symbol": "TEST"}, current_price=float(s.iloc[-1]),
            history_series=s, precomputed_garch_term_structure={h: 0.30 for h in (10, 30, 60, 90)},
        )
        # Same return series generate_forecast uses (fix 4, 2026-12: bad closes
        # dropped before differencing). log(s).diff() and log(s/s.shift(1))
        # differ in the last bit, and the assertions below compare exactly.
        from forecasting_engine import clean_log_returns
        lr = clean_log_returns(s)
        return seen, float(lr.mean()), float(lr.std()), len(lr)

    def test_weak_trailing_drift_reaches_monte_carlo_as_zero(self, engine, monkeypatch):
        # Seeded so the 360-bar window's realized mean is positive but |t| < 1.
        prices = _gbm(361, drift=0.0, vol=0.015, seed=3)
        seen, mu_raw, sigma, n = self._captured_mu(engine, monkeypatch, prices)
        assert abs(mu_raw / (sigma / math.sqrt(n))) < 1.0
        assert mu_raw != 0.0
        assert seen and all(m == 0.0 for m in seen)

    def test_strong_trailing_drift_reaches_monte_carlo_shrunk(self, engine, monkeypatch):
        prices = _gbm(361, drift=0.004, vol=0.01, seed=5)
        seen, mu_raw, sigma, n = self._captured_mu(engine, monkeypatch, prices)
        expected = ForecastingEngine.shrink_drift(mu_raw, sigma, n)
        assert 0.0 < expected < mu_raw
        assert seen and all(m == expected for m in seen)

    def test_target_days_outside_horizons_also_gets_shrunk_drift(self, engine, monkeypatch):
        # A sector config whose Target_Days is not one of 10/30/60/90 runs
        # the second run_monte_carlo call site.
        monkeypatch.setitem(engine.sector_configs, "ZZTest", {"days": 45, "model": "MC"})
        prices = _gbm(361, drift=0.004, vol=0.01, seed=5)
        seen, mu_raw, sigma, n = self._captured_mu(engine, monkeypatch, prices, sector="ZZTest")
        expected = ForecastingEngine.shrink_drift(mu_raw, sigma, n)
        assert len(seen) == 5  # 4 horizons + the 45-day target
        assert all(m == expected for m in seen)


# ============================================================================
# ARIMA: no drift term
# ============================================================================

class TestArimaHasNoDriftTerm:
    def test_arima_is_fit_with_trend_n_and_order_111(self, engine):
        captured = {}

        class FakeArima:
            def __init__(self, endog, *a, **k):
                captured.update(k)

            def fit(self):
                return object()

        with mock.patch.object(forecasting_engine, "ARIMA", FakeArima):
            engine.run_arima_fit(_gbm(120, 0.001, 0.01, seed=1))
        assert captured["trend"] == "n"
        assert captured["order"] == (1, 1, 1)

    @pytest.mark.parametrize("seed", [0, 1, 2])
    def test_strong_trend_is_not_extrapolated(self, engine, seed):
        """On a steady +0.2%/day series a trend='t' fit forecast ~+2..5% at
        h=30; the no-drift fit must stay within 1% of the last close."""
        prices = _gbm(300, drift=0.002, vol=0.01, seed=seed)
        f30 = engine.forecast_from_arima_fit(engine.run_arima_fit(prices), 30)
        assert math.isfinite(f30)
        assert abs(math.log(f30 / prices[-1])) < 0.01


# ============================================================================
# Holt-Winters: level-only competes, chosen by AICc
# ============================================================================

class TestHoltWintersTrendSelection:
    def test_random_walk_selects_level_only(self, engine):
        prices = _gbm(300, drift=0.0, vol=0.015, seed=0)
        fitted = engine.run_holt_winters_fit(prices)
        assert fitted.model.trend is None
        f30 = engine.forecast_from_hw_fit(fitted, 30, prices)
        assert abs(math.log(f30 / prices[-1])) < 0.01

    def test_genuine_linear_trend_still_selects_a_trend(self, engine):
        rng = np.random.default_rng(0)
        prices = 100.0 + 0.5 * np.arange(300) + rng.normal(0, 0.3, 300)
        fitted = engine.run_holt_winters_fit(prices)
        assert fitted.model.trend == "add"
        assert engine.forecast_from_hw_fit(fitted, 30, prices) > prices[-1] + 10.0

    def test_lowest_aicc_wins_and_ties_keep_level_only(self, engine):
        built = []

        def fake_es(aiccs):
            class FakeES:
                def __init__(self, endog, trend=None, damped_trend=False, seasonal=None):
                    self.key = (trend, damped_trend)
                    built.append(self.key)

                def fit(self):
                    res = mock.Mock()
                    res.aicc = aiccs[self.key]
                    res.key = self.key
                    return res
            return FakeES

        hist = _gbm(80, 0.0, 0.01, seed=2)
        lvl, damp, add = (None, False), ("add", True), ("add", False)
        with mock.patch.object(forecasting_engine, "ExponentialSmoothing", fake_es({lvl: 10.0, damp: 9.0, add: 11.0})):
            assert engine.run_holt_winters_fit(hist).key == damp
        with mock.patch.object(forecasting_engine, "ExponentialSmoothing", fake_es({lvl: 10.0, damp: 10.0, add: 10.0})):
            assert engine.run_holt_winters_fit(hist).key == lvl
        # Non-finite AICc never wins over a finite one, and with none finite
        # the first successful (most parsimonious) candidate is kept.
        with mock.patch.object(forecasting_engine, "ExponentialSmoothing", fake_es({lvl: float("nan"), damp: 12.0, add: float("inf")})):
            assert engine.run_holt_winters_fit(hist).key == damp
        with mock.patch.object(forecasting_engine, "ExponentialSmoothing", fake_es({lvl: float("nan"), damp: float("nan"), add: float("nan")})):
            assert engine.run_holt_winters_fit(hist).key == lvl
        assert built[:3] == [lvl, damp, add]

    def test_a_failing_candidate_is_skipped(self, engine):
        real = forecasting_engine.ExponentialSmoothing

        def es(endog, trend=None, damped_trend=False, seasonal=None):
            if trend is None:
                raise RuntimeError("level-only fit failed")
            return real(endog, trend=trend, damped_trend=damped_trend, seasonal=seasonal)

        prices = _gbm(120, 0.0, 0.01, seed=4)
        with mock.patch.object(forecasting_engine, "ExponentialSmoothing", side_effect=es):
            fitted = engine.run_holt_winters_fit(prices)
        assert fitted is not None and fitted.model.trend == "add"

    def test_every_candidate_failing_returns_none_and_nan(self, engine):
        prices = _gbm(120, 0.0, 0.01, seed=4)
        with mock.patch.object(forecasting_engine, "ExponentialSmoothing", side_effect=RuntimeError("boom")):
            assert engine.run_holt_winters_fit(prices) is None
            assert math.isnan(engine.run_holt_winters_grid_search(prices, 30))


# ============================================================================
# No lookahead: rows after the forecast origin never reach the three models
# ============================================================================

class TestDriftModelsAreLookaheadFree:
    ORIGIN = 300

    def _forecast_at_origin(self, engine, monkeypatch, prices):
        """generate_forecast exactly as ForecastingStep calls it at a past
        origin: only rows <= origin are passed. MC seed pinned."""
        from settings import settings
        monkeypatch.setattr(settings, "FORECAST_MC_RANDOM_SEED", 11)
        s = _series(prices).iloc[: self.ORIGIN]
        res = engine.generate_forecast(
            {"sector": "Technology", "Symbol": "TEST"}, current_price=float(s.iloc[-1]),
            history_series=s, precomputed_garch_term_structure={h: 0.30 for h in (10, 30, 60, 90)},
            persist=False,
        )
        hist = s.values
        lr = np.log(s / s.shift(1)).dropna()
        per_model = {
            "mu": ForecastingEngine.shrink_drift(float(lr.mean()), float(lr.std()), len(lr)),
            "arima_30": engine.forecast_from_arima_fit(engine.run_arima_fit(hist), 30),
            "hw_30": engine.forecast_from_hw_fit(engine.run_holt_winters_fit(hist), 30, hist),
        }
        return res, per_model

    def test_perturbing_rows_after_origin_changes_nothing(self, engine, monkeypatch):
        base = _gbm(400, 0.0008, 0.012, seed=9)
        future_shock = base.copy()
        future_shock[self.ORIGIN:] *= np.exp(np.linspace(0.0, 1.5, len(base) - self.ORIGIN))
        r0, m0 = self._forecast_at_origin(engine, monkeypatch, base)
        r1, m1 = self._forecast_at_origin(engine, monkeypatch, future_shock)
        assert m0 == m1
        for key in ("MC_Target", "ARIMA", "Forecast_10", "Forecast_30", "Forecast_60", "Forecast_90"):
            assert r0[key] == r1[key], key

    def test_perturbing_the_origin_bar_does_change_the_models(self, engine, monkeypatch):
        """Sensitivity check, so the test above cannot pass vacuously."""
        base = _gbm(400, 0.0008, 0.012, seed=9)
        bumped = base.copy()
        bumped[self.ORIGIN - 1] *= 1.05
        _, m0 = self._forecast_at_origin(engine, monkeypatch, base)
        _, m1 = self._forecast_at_origin(engine, monkeypatch, bumped)
        assert m0["arima_30"] != m1["arima_30"]
        assert m0["hw_30"] != m1["hw_30"]
