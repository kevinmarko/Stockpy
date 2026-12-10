"""Lookahead pins for the forecast guards' realized-sigma clamp fallback.

The CNN-LSTM pipeline's lookahead / purge / walk-forward tests that used to live
here moved to ``legacy/tests/test_forecasting_lookahead_cnn_lstm.py`` when that
forecaster was archived (2026-12).
"""
import numpy as np
import pandas as pd

import forecasting_engine
from forecasting_engine import ForecastingEngine


class TestRealizedSigmaClampFallbackLookahead:
    """The F2 clamp's realized-sigma fallback (used when no GARCH sigma
    exists) may use only bars up to and including the forecast origin.

    Each perturbation test passes the FULL series, bars after the origin
    included, mutates ONLY those post-origin bars, and asserts the sigma and
    the guard decisions built on it are bit-identical. ``generate_forecast``
    itself has no origin parameter (its origin is by definition the last bar
    it is given, so handing it later bars would move the origin); the last
    test pins that it calls the helper with exactly its fit history and an
    explicit origin at that history's last bar."""

    @staticmethod
    def _closes(n=320, seed=5):
        rng = np.random.RandomState(seed)
        idx = pd.bdate_range("2024-01-01", periods=n)
        return pd.Series(40.0 * np.exp(np.cumsum(rng.normal(0.0002, 0.018, n))), index=idx)

    @staticmethod
    def _perturb_after(series, origin):
        pert = series.copy()
        n_after = len(series) - origin - 1
        pert.iloc[origin + 1:] = pert.iloc[origin + 1:].to_numpy() * np.linspace(0.2, 9.0, n_after)
        pert.iloc[origin + 1::7] = -5.0  # also invalid bars, which must not matter either
        return pert

    def test_sigma_ignores_post_origin_bars_full_series_passed(self):
        sigma = forecasting_engine.realized_daily_log_sigma
        base = self._closes()
        for origin in (40, 60, 150, 250, 318):
            pert = self._perturb_after(base, origin)
            assert not np.array_equal(base.to_numpy()[origin + 1:], pert.to_numpy()[origin + 1:])
            # positional origin, on a Series and on a raw array
            a = sigma(base, origin=origin)
            assert a is not None
            assert a == sigma(pert, origin=origin)
            assert a == sigma(base.to_numpy(), origin=origin) == sigma(pert.to_numpy(), origin=origin)
            # timestamp-label origin
            ts = base.index[origin]
            assert sigma(base, origin=ts) == sigma(pert, origin=ts) == a

    def test_perturbation_is_not_vacuous(self):
        """Without the origin cut, the same mutation does move the sigma."""
        sigma = forecasting_engine.realized_daily_log_sigma
        base = self._closes()
        pert = self._perturb_after(base, 200)
        assert sigma(base) != sigma(pert)
        assert sigma(base, origin=200) != sigma(base, origin=201)

    def test_guard_decisions_ignore_post_origin_bars(self):
        """The clamp decision for fixed model outputs at the origin is
        bit-identical when only bars after the origin change."""
        base = self._closes()
        origin = 260
        pert = self._perturb_after(base, origin)
        last = float(base.iloc[origin])
        models = {"arima": last * 1e9, "monte_carlo": last * 1.02, "holt_winters": last * 1.30,
                  "cnn_lstm": last * 0.75}
        anchors = {m: last for m in models}

        def _decide(series):
            sig = forecasting_engine.realized_daily_log_sigma(series, origin=origin)
            return [forecasting_engine.apply_forecast_guards(models, anchors, last, sig, h, 4.0, 0.05)
                    for h in (10, 30, 60, 90)]

        a, b = _decide(base), _decide(pert)
        assert a == b
        # Non-vacuous: the clamp really decides something here.
        assert all(any(d[0] == "arima" for d in drops) for _kept, drops in a)

    def test_engine_passes_only_its_fit_history_with_origin_at_its_last_bar(self, monkeypatch):
        from settings import settings as _s
        monkeypatch.setattr(forecasting_engine, "PROPHET_AVAILABLE", False)
        monkeypatch.setattr(_s, "FORECAST_USE_GARCH_SIGMA", False)  # force the fallback
        monkeypatch.setattr(_s, "FORECAST_CLAMP_SIGMA_K", 4.0)
        monkeypatch.setattr(_s, "FORECAST_MC_RANDOM_SEED", 42)
        monkeypatch.setattr(_s, "FORECAST_SKILL_WEIGHTING_ENABLED", False)
        hist = self._closes().iloc[:261]
        calls = []
        real = forecasting_engine.realized_daily_log_sigma

        def _spy(closes, *a, **k):
            calls.append((np.asarray(closes, dtype=float).copy(), k.get("origin")))
            return real(closes, *a, **k)

        monkeypatch.setattr(forecasting_engine, "realized_daily_log_sigma", _spy)
        eng = ForecastingEngine()
        monkeypatch.setattr(eng, "forecast_from_arima_fit", lambda fit, h: float(hist.iloc[-1]) * 1e9)
        eng.generate_forecast(pd.Series({"Symbol": "TST", "sector": "Unknown"}),
                              float(hist.iloc[-1]), history_series=hist)
        assert len(calls) == 1
        closes, origin = calls[0]
        np.testing.assert_array_equal(closes, hist.to_numpy())
        assert origin == len(hist) - 1
        stats = eng.pop_guard_stats()
        assert stats["sigma_realized_fallback"] == 1 and stats["dropped_clamp"] == 4
