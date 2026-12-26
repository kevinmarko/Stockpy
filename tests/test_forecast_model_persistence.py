"""
tests/test_forecast_model_persistence.py
=========================================
PR C (performance overhaul) — Prophet model persistence (the CNN-LSTM half moved to
legacy/tests/test_forecast_model_persistence_cnn_lstm.py with the archived forecaster).

Covers:
  * forecasting/model_persistence.py — pure save/load-path + staleness logic
    (artifact_path, is_fresh, touch, ticker sanitization). No Prophet needed.
  * run_prophet_forecast's persistence wiring, exercised end-to-end with a
    lightweight picklable stand-in Prophet class (the real `prophet` package
    is a slow/optional dependency this suite must not require): cache-miss ->
    fit + save; cache-hit -> skip fit, inference only, same result; disabled
    (default) -> no artifact ever written, behavior unchanged.
  * generate_forecast threads ticker=None for an unlabeled/synthetic row so
    ad-hoc/test calls never touch the on-disk artifact cache.
  * settings defaults: FORECAST_MODEL_PERSISTENCE_ENABLED=False (opt-in,
    matching the FORECAST_USE_GARCH_SIGMA / FORECAST_SKILL_WEIGHTING_ENABLED
    convention), FORECAST_MODEL_RETRAIN_DAYS=7.
"""

from __future__ import annotations

import pickle
import time
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
import pytest

import forecasting_engine
from forecasting_engine import ForecastingEngine
from forecasting import model_persistence as mp


def _price_series(n: int, seed: int = 0, start: float = 100.0) -> pd.Series:
    rng = np.random.RandomState(seed)
    dates = pd.date_range("2023-01-01", periods=n, freq="B")
    log_returns = rng.normal(0.0003, 0.015, n)
    prices = start * np.exp(np.cumsum(log_returns))
    return pd.Series(prices, index=dates, name="Close")


@pytest.fixture
def engine():
    return ForecastingEngine()


@pytest.fixture(autouse=True)
def _isolated_models_dir(tmp_path, monkeypatch):
    """Redirect the artifact cache to a per-test tmp dir so tests never touch
    (or are polluted by) the real ml/models/forecast_cache/ directory."""
    monkeypatch.setattr(mp, "MODELS_DIR", tmp_path / "forecast_cache")


# ============================================================================
# forecasting/model_persistence.py — pure helpers
# ============================================================================

class TestArtifactPath:
    def test_fixed_filename_per_ticker(self):
        p1 = mp.artifact_path("cnn_lstm", "AAPL", ".keras")
        p2 = mp.artifact_path("cnn_lstm", "AAPL", ".keras")
        assert p1 == p2  # same ticker -> same path (overwrite-in-place, not dated)
        assert p1.name == "cnn_lstm_AAPL.keras"

    def test_different_tickers_different_paths(self):
        p1 = mp.artifact_path("prophet", "AAPL", ".pkl")
        p2 = mp.artifact_path("prophet", "MSFT", ".pkl")
        assert p1 != p2

    def test_creates_parent_directory(self):
        p = mp.artifact_path("cnn_lstm", "AAPL", ".keras")
        assert p.parent.exists()

    def test_sanitizes_unsafe_ticker_characters(self):
        p = mp.artifact_path("prophet", "../../etc/passwd", ".pkl")
        assert "/" not in p.name
        assert ".." not in p.name
        # Must still resolve inside MODELS_DIR, never escape it.
        assert p.parent == mp.MODELS_DIR


class TestIsFresh:
    def test_missing_file_is_not_fresh(self, tmp_path):
        assert mp.is_fresh(tmp_path / "nope.pkl", retrain_days=7) is False

    def test_just_written_file_is_fresh(self, tmp_path):
        f = tmp_path / "a.pkl"
        f.write_bytes(b"x")
        assert mp.is_fresh(f, retrain_days=7) is True

    def test_stale_file_beyond_retrain_window(self, tmp_path, monkeypatch):
        f = tmp_path / "a.pkl"
        f.write_bytes(b"x")
        # Jump the wall clock 8 days forward relative to the file's mtime.
        future = time.time() + 8 * 86400
        monkeypatch.setattr(mp.time, "time", lambda: future)
        assert mp.is_fresh(f, retrain_days=7) is False

    def test_boundary_just_inside_window_is_fresh(self, tmp_path, monkeypatch):
        f = tmp_path / "a.pkl"
        f.write_bytes(b"x")
        future = time.time() + 6 * 86400  # inside a 7-day window
        monkeypatch.setattr(mp.time, "time", lambda: future)
        assert mp.is_fresh(f, retrain_days=7) is True

    def test_stat_failure_degrades_to_false_never_raises(self, tmp_path, monkeypatch):
        f = tmp_path / "a.pkl"
        f.write_bytes(b"x")

        def _raise(*a, **k):
            raise OSError("simulated stat failure")

        monkeypatch.setattr(Path, "stat", _raise)
        assert mp.is_fresh(f, retrain_days=7) is False


class TestTouch:
    def test_touch_never_raises_on_bad_path(self):
        # A path whose parent doesn't exist -> OSError swallowed, not raised.
        mp.touch(Path("/nonexistent_dir_xyz/model.pkl"))


# ============================================================================
# run_prophet_forecast — persistence wiring (fakeable without the real
# `prophet` package)
# ============================================================================

class _FakeProphetModel:
    """Minimal picklable stand-in for a fitted Prophet model."""

    def __init__(self, daily_seasonality=False, weekly_seasonality=True,
                 yearly_seasonality=False):
        self.fitted = False
        self.fit_calls = 0
        self.history_dates = None

    def fit(self, df):
        self.fitted = True
        self.fit_calls += 1
        self._last_close = float(df["y"].iloc[-1])
        # Like prophet.Prophet: the fit remembers the dates it was fit on.
        if "ds" in df:
            self.history_dates = pd.to_datetime(df["ds"])
        return self

    def make_future_dataframe(self, periods, freq="D", include_history=True):
        # Same signature as prophet.Prophet.make_future_dataframe; the engine
        # passes freq="B" since forecasting rebuild F2 (trading-day horizon).
        return pd.DataFrame({"ds": pd.date_range("2023-01-01", periods=periods + 1, freq=freq)})

    def predict(self, future):
        # Deterministic "forecast": last observed close, flat.
        n = len(future)
        val = getattr(self, "_last_close", 100.0)
        return pd.DataFrame({
            "yhat": [val] * n,
            "yhat_lower": [val * 0.95] * n,
            "yhat_upper": [val * 1.05] * n,
        })


@pytest.fixture(autouse=True)
def _fake_prophet(monkeypatch):
    monkeypatch.setattr(forecasting_engine, "PROPHET_AVAILABLE", True)
    monkeypatch.setattr(forecasting_engine, "Prophet", _FakeProphetModel, raising=False)


class TestProphetPersistenceDisabled:
    def test_disabled_never_touches_artifact_cache(self, engine, monkeypatch):
        monkeypatch.setattr("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", False)
        series = _price_series(60)
        engine.run_prophet_forecast(series, days_forward=30, ticker="AAPL")
        assert not mp.MODELS_DIR.exists() or not list(mp.MODELS_DIR.glob("prophet_*"))

    def test_no_ticker_never_touches_artifact_cache(self, engine, monkeypatch):
        with mock.patch("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True):
            series = _price_series(60)
            engine.run_prophet_forecast(series, days_forward=30, ticker=None)
        assert not mp.MODELS_DIR.exists() or not list(mp.MODELS_DIR.glob("prophet_*"))


class TestProphetPersistenceEnabled:
    def test_cache_miss_fits_and_persists_artifact(self, engine):
        with mock.patch("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True), \
             mock.patch("settings.settings.FORECAST_MODEL_RETRAIN_DAYS", 7):
            series = _price_series(60)
            yhat, lo, hi = engine.run_prophet_forecast(series, days_forward=30, ticker="AAPL")
        artifact = mp.artifact_path("prophet", "AAPL", ".pkl")
        assert artifact.exists()
        with open(artifact, "rb") as f:
            saved = pickle.load(f)
        assert isinstance(saved, _FakeProphetModel)
        assert saved.fit_calls == 1
        assert yhat == pytest.approx(float(series.iloc[-1]))

    def test_cache_hit_skips_fit_and_uses_cached_model(self, engine):
        artifact = mp.artifact_path("prophet", "AAPL", ".pkl")
        series = _price_series(60)  # different prices than the cached fit
        cached = _FakeProphetModel()
        # Pre-fit once, out of band, on a history ending on the SAME last bar
        # as `series` (e.g. a second cycle on the same day) -- the only case
        # the cache is reused.
        cached.fit(pd.DataFrame({"ds": series.index[-3:], "y": [40.0, 41.0, 42.0]}))
        cached.fit_calls = 0  # reset counter to prove the NEW call doesn't refit
        with open(artifact, "wb") as f:
            pickle.dump(cached, f)
        mp.touch(artifact)

        with mock.patch("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True), \
             mock.patch("settings.settings.FORECAST_MODEL_RETRAIN_DAYS", 7):
            yhat, lo, hi = engine.run_prophet_forecast(series, days_forward=30, ticker="AAPL")

        # The cached model's fit() was never called again -- inference only.
        with open(artifact, "rb") as f:
            reloaded = pickle.load(f)
        assert reloaded.fit_calls == 0
        # Result reflects the CACHED model's state (42.0), not a fresh fit on `series`.
        assert yhat == pytest.approx(42.0)

    @pytest.mark.parametrize("offset_bars", [5, -5])
    def test_fresh_cache_fit_on_other_history_end_is_refit(self, engine, offset_bars):
        """A cached model fit up to an OLDER last bar (5 bars stale) would
        forecast from that old date and never see the newest bars; one fit
        past the current last bar would be lookahead. Both are refit on the
        current history (and the refit replaces the artifact)."""
        series = _price_series(60)
        artifact = mp.artifact_path("prophet", "AAPL", ".pkl")
        cached = _FakeProphetModel()
        end = series.index[-1] - pd.tseries.offsets.BDay(offset_bars)
        cached.fit(pd.DataFrame({"ds": pd.date_range(end=end, periods=3, freq="B"),
                                 "y": [40.0, 41.0, 42.0]}))
        with open(artifact, "wb") as f:
            pickle.dump(cached, f)
        mp.touch(artifact)

        with mock.patch("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True), \
             mock.patch("settings.settings.FORECAST_MODEL_RETRAIN_DAYS", 7):
            yhat, lo, hi = engine.run_prophet_forecast(series, days_forward=30, ticker="AAPL")

        assert yhat == pytest.approx(float(series.iloc[-1]))  # not the cached 42.0
        with open(artifact, "rb") as f:
            reloaded = pickle.load(f)
        assert reloaded.fit_calls == 1
        assert reloaded.history_dates.max() == series.index[-1]

    def test_cached_model_without_fit_dates_is_refit(self, engine):
        artifact = mp.artifact_path("prophet", "AAPL", ".pkl")
        cached = _FakeProphetModel()
        cached.fit(pd.DataFrame({"y": [42.0]}))  # no ds -> fit end unknown
        with open(artifact, "wb") as f:
            pickle.dump(cached, f)
        mp.touch(artifact)
        with mock.patch("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True), \
             mock.patch("settings.settings.FORECAST_MODEL_RETRAIN_DAYS", 7):
            series = _price_series(60)
            yhat, _, _ = engine.run_prophet_forecast(series, days_forward=30, ticker="AAPL")
        assert yhat == pytest.approx(float(series.iloc[-1]))

    def test_stale_cache_triggers_refit(self, engine, monkeypatch):
        artifact = mp.artifact_path("prophet", "AAPL", ".pkl")
        cached = _FakeProphetModel()
        cached.fit(pd.DataFrame({"y": [42.0]}))
        with open(artifact, "wb") as f:
            pickle.dump(cached, f)
        mp.touch(artifact)

        future = time.time() + 8 * 86400
        monkeypatch.setattr(mp.time, "time", lambda: future)

        with mock.patch("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True), \
             mock.patch("settings.settings.FORECAST_MODEL_RETRAIN_DAYS", 7):
            series = _price_series(60)
            yhat, lo, hi = engine.run_prophet_forecast(series, days_forward=30, ticker="AAPL")

        # Stale -> refit against `series`, not the cached 42.0 value.
        assert yhat == pytest.approx(float(series.iloc[-1]))

    def test_corrupt_cache_degrades_to_refit_never_raises(self, engine):
        artifact = mp.artifact_path("prophet", "AAPL", ".pkl")
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_bytes(b"not a valid pickle")
        mp.touch(artifact)

        with mock.patch("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True), \
             mock.patch("settings.settings.FORECAST_MODEL_RETRAIN_DAYS", 7):
            series = _price_series(60)
            yhat, lo, hi = engine.run_prophet_forecast(series, days_forward=30, ticker="AAPL")
        assert yhat == pytest.approx(float(series.iloc[-1]))


class TestProphetForecastSavedWithModel:
    """2026-12: the forecast is saved in the artifact, so a later cycle on the
    same bar repeats neither the fit nor the predict."""

    @pytest.fixture(autouse=True)
    def _persistence_on(self, monkeypatch):
        monkeypatch.setattr("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True)
        monkeypatch.setattr("settings.settings.FORECAST_MODEL_RETRAIN_DAYS", 7)

    @pytest.fixture
    def predicts(self, monkeypatch):
        calls = []
        real = _FakeProphetModel.predict

        def _counting(self, future):
            calls.append(len(future))
            return real(self, future)

        monkeypatch.setattr(_FakeProphetModel, "predict", _counting)
        return calls

    def test_second_cycle_on_the_same_bar_neither_fits_nor_predicts(self, engine, predicts):
        series = _price_series(60)
        first = engine.run_prophet_forecast(series, days_forward=30, ticker="AAPL")
        assert len(predicts) == 1
        assert engine.run_prophet_forecast(series, days_forward=30, ticker="AAPL") == first
        assert len(predicts) == 1

    def test_new_bar_refits_and_replaces_the_saved_forecast(self, engine, predicts):
        series = _price_series(60)
        engine.run_prophet_forecast(series.iloc[:-1], days_forward=30, ticker="AAPL")
        yhat, _, _ = engine.run_prophet_forecast(series, days_forward=30, ticker="AAPL")
        assert yhat == pytest.approx(float(series.iloc[-1]))
        assert len(predicts) == 2
        assert engine.run_prophet_forecast(series, days_forward=30, ticker="AAPL")[0] == yhat
        assert len(predicts) == 2

    def test_another_horizon_is_predicted_not_reused(self, engine, predicts):
        series = _price_series(60)
        engine.run_prophet_forecast(series, days_forward=30, ticker="AAPL")
        engine.run_prophet_forecast(series, days_forward=10, ticker="AAPL")
        assert len(predicts) == 2

    @pytest.mark.parametrize("saved", [
        None, {}, {30: (1.0, 2.0)}, {30: (float("nan"), 1.0, 2.0)}, {30: ("x", 1, 2)},
    ])
    def test_unusable_saved_forecast_is_predicted(self, engine, predicts, saved):
        series = _price_series(60)
        model = _FakeProphetModel()
        model.fit(pd.DataFrame({"ds": series.index, "y": series.values}))
        setattr(model, forecasting_engine._PROPHET_FORECAST_ATTR, saved)
        with open(mp.artifact_path("prophet", "AAPL", ".pkl"), "wb") as f:
            pickle.dump(model, f)
        yhat, _, _ = engine.run_prophet_forecast(series, days_forward=30, ticker="AAPL")
        assert yhat == pytest.approx(float(series.iloc[-1]))
        assert len(predicts) == 1

    def test_non_finite_forecast_is_never_saved(self, engine, monkeypatch):
        monkeypatch.setattr(_FakeProphetModel, "predict", lambda self, future: pd.DataFrame({
            "yhat": [float("nan")], "yhat_lower": [1.0], "yhat_upper": [2.0]}))
        engine.run_prophet_forecast(_price_series(60), days_forward=30, ticker="AAPL")
        with open(mp.artifact_path("prophet", "AAPL", ".pkl"), "rb") as f:
            assert not hasattr(pickle.load(f), forecasting_engine._PROPHET_FORECAST_ATTR)

    def test_persist_false_saves_nothing(self, engine):
        engine.run_prophet_forecast(_price_series(60), days_forward=30, ticker="AAPL", persist=False)
        assert not mp.artifact_path("prophet", "AAPL", ".pkl").exists()


# ============================================================================
# metadata sidecar helpers
# ============================================================================

class TestModelPersistenceMetadataHelpers:
    def test_round_trip(self, tmp_path):
        path = tmp_path / "x_meta.json"
        assert mp.write_metadata(path, {"a": 1, "b": [1, 2]})
        assert mp.read_metadata(path) == {"a": 1, "b": [1, 2]}
        assert not list(tmp_path.glob("*.tmp"))

    def test_missing_corrupt_or_non_object_reads_none(self, tmp_path):
        assert mp.read_metadata(tmp_path / "missing.json") is None
        bad = tmp_path / "bad.json"
        bad.write_text("{nope")
        assert mp.read_metadata(bad) is None
        bad.write_text("[1, 2]")
        assert mp.read_metadata(bad) is None

    def test_write_failure_returns_false_never_raises(self, tmp_path):
        target = tmp_path / "file_not_dir"
        target.write_text("x")
        assert mp.write_metadata(target / "meta.json", {"a": 1}) is False


# ============================================================================
# generate_forecast — ticker threading
# ============================================================================

class TestGenerateForecastTickerThreading:
    def test_unlabeled_row_passes_none_ticker(self, engine, monkeypatch):
        monkeypatch.setattr(forecasting_engine, "PROPHET_AVAILABLE", True)
        captured = {}

        def _fake_prophet(history_series, days_forward, ticker=None, **_kw):
            captured["prophet_ticker"] = ticker
            last = float(history_series.iloc[-1])
            return last, last, last

        monkeypatch.setattr(engine, "run_prophet_forecast", _fake_prophet)

        series = _price_series(80)
        row = pd.Series({"sector": "Technology"})  # no Symbol/Ticker key
        engine.generate_forecast(row, current_price=100.0, history_series=series)

        assert captured["prophet_ticker"] is None

    def test_labeled_row_passes_real_ticker(self, engine, monkeypatch):
        monkeypatch.setattr(forecasting_engine, "PROPHET_AVAILABLE", True)
        captured = {}

        def _fake_prophet(history_series, days_forward, ticker=None, **_kw):
            captured["prophet_ticker"] = ticker
            last = float(history_series.iloc[-1])
            return last, last, last

        monkeypatch.setattr(engine, "run_prophet_forecast", _fake_prophet)

        series = _price_series(80)
        row = pd.Series({"sector": "Technology", "Symbol": "aapl"})
        engine.generate_forecast(row, current_price=100.0, history_series=series)

        assert captured["prophet_ticker"] == "AAPL"


# ============================================================================
# settings defaults
# ============================================================================

class TestSettingsDefaults:
    def test_persistence_enabled_by_default(self):
        """Checked against the field's own coded default, not a freshly
        constructed ``Settings()`` -- the latter still reads a real,
        operator-populated ``.env``, so it is not a reliable stand-in for
        "the project default" on a machine with its own ``.env``."""
        from settings import Settings
        assert Settings.model_fields["FORECAST_MODEL_PERSISTENCE_ENABLED"].default is True

    def test_retrain_days_default_is_seven(self):
        from settings import Settings
        assert Settings.model_fields["FORECAST_MODEL_RETRAIN_DAYS"].default == 7
