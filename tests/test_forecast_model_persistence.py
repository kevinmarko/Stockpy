"""
tests/test_forecast_model_persistence.py
=========================================
PR C (performance overhaul) — CNN-LSTM + Prophet model persistence.

Covers:
  * forecasting/model_persistence.py — pure save/load-path + staleness logic
    (artifact_path, is_fresh, touch, ticker sanitization). No TF/Prophet needed.
  * run_prophet_forecast's persistence wiring, exercised end-to-end with a
    lightweight picklable stand-in Prophet class (the real `prophet` package
    is a slow/optional dependency this suite must not require): cache-miss ->
    fit + save; cache-hit -> skip fit, inference only, same result; disabled
    (default) -> no artifact ever written, behavior unchanged.
  * run_cnn_lstm_forecast's persistence wiring: the cache-HIT path (the new
    code) exercised via a fake `tf.keras.models.load_model`, proving the
    expensive Sequential/model.fit() path is skipped entirely; the
    TensorFlow-unavailable safety path (ticker + persistence enabled but no
    TF installed) stays byte-identical to the pre-PR-C zero-result contract.
  * generate_forecast threads ticker=None for an unlabeled/synthetic row so
    ad-hoc/test calls never touch the on-disk artifact cache.
  * settings defaults: FORECAST_MODEL_PERSISTENCE_ENABLED=False (opt-in,
    matching the FORECAST_USE_GARCH_SIGMA / FORECAST_SKILL_WEIGHTING_ENABLED
    convention), FORECAST_MODEL_RETRAIN_DAYS=7.
"""

from __future__ import annotations

import contextlib
import logging
import math
import pickle
import sys
import time
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
import pytest

import forecasting_engine
from tests._tensorflow_stub import stub_module
from forecasting_engine import ForecastingEngine
from forecasting import model_persistence as mp


def _price_series(n: int, seed: int = 0, start: float = 100.0) -> pd.Series:
    rng = np.random.RandomState(seed)
    dates = pd.date_range("2023-01-01", periods=n, freq="B")
    log_returns = rng.normal(0.0003, 0.015, n)
    prices = start * np.exp(np.cumsum(log_returns))
    return pd.Series(prices, index=dates, name="Close")


def _bars_df(n: int, seed: int = 0) -> pd.DataFrame:
    close = _price_series(n, seed=seed)
    return pd.DataFrame(
        {"Open": close.values, "High": close.values * 1.01,
         "Low": close.values * 0.99, "Close": close.values,
         "Volume": [10000.0] * n},
        index=close.index,
    )


@pytest.fixture
def engine():
    return ForecastingEngine()


@pytest.fixture(autouse=True)
def _isolated_models_dir(tmp_path, monkeypatch):
    """Redirect the artifact cache to a per-test tmp dir so tests never touch
    (or are polluted by) the real ml/models/forecast_cache/ directory."""
    monkeypatch.setattr(mp, "MODELS_DIR", tmp_path / "forecast_cache")


@pytest.fixture(autouse=True)
def _force_legacy_in_process_cnn_lstm_path(monkeypatch):
    """The CNN-LSTM persistence tests below (TestCnnLstmCacheHit) monkeypatch
    forecasting_engine.tf directly to a fake/stub tf.keras.models namespace --
    an in-process-only technique that a real subprocess worker (spawned with a
    fresh interpreter, unaware of this monkeypatch) would never see.
    CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED defaults True as of 2026-07-31
    (docs/known_issues/cnn_lstm_tf_deadlock.md, Round 7); pin it False here so
    this file keeps testing the persistence WIRING logic it's actually about,
    not real subprocess dispatch (covered separately by
    tests/test_cnn_lstm_isolation_dispatch.py)."""
    monkeypatch.setattr("settings.settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED", False)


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


# ============================================================================
# run_cnn_lstm_forecast — persistence wiring
# ============================================================================

class _FakeKerasModel:
    def __init__(self, n_horizons: int, out_value: float = 55.0):
        self.output_shape = (None, n_horizons)
        self._out_value = out_value
        self.predict_calls = 0

    def predict(self, X, verbose=0):
        self.predict_calls += 1
        n_horizons = self.output_shape[-1]
        return np.array([[self._out_value] * n_horizons])


class _FakeTFKerasModelsNamespace:
    def __init__(self, model_to_return):
        self._model = model_to_return
        self.load_calls = 0

    def load_model(self, path):
        self.load_calls += 1
        return self._model


class _FakeTFKerasNamespace:
    def __init__(self, models_ns):
        self.models = models_ns


class _FakeTF:
    def __init__(self, models_ns):
        self.keras = _FakeTFKerasNamespace(models_ns)


def _write_stamp(engine, horizons, ticker="AAPL", **overrides):
    """Write the cache metadata stamp the current code expects (optionally
    with fields overridden, to simulate a cache saved under other conventions)."""
    stamp = engine._cnn_lstm_cache_stamp(engine._cnn_lstm_walkforward_enabled(), horizons)
    stamp.update(overrides)
    assert mp.write_metadata(mp.artifact_path("cnn_lstm", ticker, "_meta.json"), stamp)
    return stamp


class TestCnnLstmPersistenceDisabled:
    def test_disabled_never_touches_artifact_cache(self, engine, monkeypatch):
        monkeypatch.setattr("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", False)
        df = _bars_df(100)
        engine.run_cnn_lstm_forecast(df, horizons=(10, 30, 60, 90), ticker="AAPL")
        assert not mp.MODELS_DIR.exists() or not list(mp.MODELS_DIR.glob("cnn_lstm_*"))


class TestCnnLstmTensorFlowUnavailableSafety:
    def test_persistence_enabled_but_tf_absent_returns_nan_result(self, engine, monkeypatch):
        """TENSORFLOW_AVAILABLE is checked BEFORE any persistence logic runs --
        enabling the flag with no TF installed must never raise and must
        degrade to an honest NaN, not a fabricated 0.0 forecast
        (CONSTRAINT #4)."""
        monkeypatch.setattr(forecasting_engine, "TENSORFLOW_AVAILABLE", False)
        with mock.patch("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True):
            df = _bars_df(100)
            result = engine.run_cnn_lstm_forecast(
                df, horizons=(10, 30, 60, 90), ticker="AAPL"
            )
        assert set(result.keys()) == {10, 30, 60, 90}
        assert all(math.isnan(v) for v in result.values())


class TestCnnLstmCacheHit:
    def test_cache_hit_skips_training_and_uses_loaded_model(self, engine, monkeypatch):
        horizons = (10, 30, 60, 90)
        fake_model = _FakeKerasModel(n_horizons=len(horizons), out_value=0.5)
        fake_models_ns = _FakeTFKerasModelsNamespace(fake_model)
        fake_tf = _FakeTF(fake_models_ns)

        monkeypatch.setattr(forecasting_engine, "TENSORFLOW_AVAILABLE", True)
        monkeypatch.setattr(forecasting_engine, "tf", fake_tf, raising=False)
        # Prove the expensive fresh-train path is never entered: Sequential
        # raising makes any fallthrough into the training try-block fail loudly.
        monkeypatch.setattr(
            forecasting_engine, "Sequential",
            mock.Mock(side_effect=AssertionError("fresh training path must not run")),
            raising=False,
        )

        df = _bars_df(120)
        # scaler_X/scaler_y must be real (fitted) MinMaxScalers so .transform()/
        # .inverse_transform() work -- fit them on this engine's own feature build
        # so column counts line up exactly with what run_cnn_lstm_forecast expects.
        df_features = engine.build_lstm_features(df)
        feature_cols = engine.LSTM_FEATURE_COLS
        from sklearn.preprocessing import MinMaxScaler
        scaler_X = MinMaxScaler().fit(df_features[feature_cols].values)
        scaler_y = MinMaxScaler().fit(df_features[["Close"]].values)

        keras_path = mp.artifact_path("cnn_lstm", "AAPL", ".keras")
        scaler_x_path = mp.artifact_path("cnn_lstm", "AAPL", "_scaler_x.pkl")
        scaler_y_path = mp.artifact_path("cnn_lstm", "AAPL", "_scaler_y.pkl")
        keras_path.write_bytes(b"stub")  # load_model() is faked, contents irrelevant
        with open(scaler_x_path, "wb") as f:
            pickle.dump(scaler_X, f)
        with open(scaler_y_path, "wb") as f:
            pickle.dump(scaler_y, f)
        for p in (keras_path, scaler_x_path, scaler_y_path):
            mp.touch(p)
        _write_stamp(engine, horizons)

        with mock.patch("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True), \
             mock.patch("settings.settings.FORECAST_MODEL_RETRAIN_DAYS", 7):
            result = engine.run_cnn_lstm_forecast(df, horizons=horizons, ticker="AAPL")

        assert fake_models_ns.load_calls == 1
        assert fake_model.predict_calls == 1
        assert set(result.keys()) == set(horizons)
        # Every horizon comes from the same constant-output fake model.
        vals = list(result.values())
        assert all(v == pytest.approx(vals[0]) for v in vals)

    def test_single_horizon_path_never_persists(self, engine):
        """days_forward is explicitly out of scope for persistence (see
        docstring) -- must behave exactly as if persistence were disabled."""
        with mock.patch("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True):
            df = _bars_df(100)
            engine.run_cnn_lstm_forecast(df, days_forward=30, ticker="AAPL")
        assert not mp.MODELS_DIR.exists() or not list(mp.MODELS_DIR.glob("cnn_lstm_*"))


class TestCnnLstmCacheConventionStamp:
    """A fresh-by-mtime cache is reused only when its metadata stamp matches
    the current scaling convention and walk-forward flag, and its scaler_y
    range still covers the latest close; otherwise it is refit (INFO log)."""

    HORIZONS = (10, 30, 60, 90)

    @pytest.fixture
    def cache(self, engine, monkeypatch):
        fake_model = _FakeKerasModel(n_horizons=len(self.HORIZONS), out_value=0.5)
        fake_models_ns = _FakeTFKerasModelsNamespace(fake_model)
        monkeypatch.setattr(forecasting_engine, "TENSORFLOW_AVAILABLE", True)
        fake_tf = _FakeTF(fake_models_ns)
        fake_tf.random = mock.MagicMock()  # the refit seeds tf.random before Sequential
        monkeypatch.setattr(forecasting_engine, "tf", fake_tf, raising=False)
        # A refit reaches Sequential; record it and stop there (the refit's
        # own outcome is covered elsewhere -- here only reuse-vs-refit matters).
        refit = mock.Mock(side_effect=RuntimeError("refit path entered"))
        monkeypatch.setattr(forecasting_engine, "Sequential", refit, raising=False)
        # The layer names stay None at import while CNN-LSTM subprocess isolation
        # is on (TF is not imported in the parent, #1281), and the refit builds
        # its layer list before Sequential is called. Stub them so the refit
        # reaches Sequential whether or not an earlier test imported TF.
        for _layer in ("Conv1D", "LSTM", "Dense", "MaxPooling1D"):
            monkeypatch.setattr(forecasting_engine, _layer, mock.MagicMock(), raising=False)
        # The in-process refit also runs `from tensorflow.keras.callbacks import
        # EarlyStopping` before Sequential. Until 2026-11-23 these tests got that
        # module from tests/test_forecasting_lookahead.py's stub, which leaked
        # into every test module (docs/known_issues/tensorflow_test_stub_leak_2026_11.md),
        # and failed when run alone. Provide it here, for this test only.
        tf_stub, keras_stub, callbacks_stub = (
            stub_module(n) for n in ("tensorflow", "tensorflow.keras", "tensorflow.keras.callbacks")
        )
        callbacks_stub.EarlyStopping = mock.MagicMock()
        keras_stub.callbacks = callbacks_stub
        tf_stub.keras = keras_stub
        for _module in (tf_stub, keras_stub, callbacks_stub):
            monkeypatch.setitem(sys.modules, _module.__name__, _module)

        from sklearn.preprocessing import MinMaxScaler

        def write(df, *, scaler_close=None):
            df_features = engine.build_lstm_features(df)
            cols = engine.LSTM_FEATURE_COLS
            scaler_X = MinMaxScaler().fit(df_features[cols].values)
            close = df_features[["Close"]].values if scaler_close is None else scaler_close
            scaler_y = MinMaxScaler().fit(close)
            keras_path = mp.artifact_path("cnn_lstm", "AAPL", ".keras")
            keras_path.write_bytes(b"stub")
            for suffix, obj in (("_scaler_x.pkl", scaler_X), ("_scaler_y.pkl", scaler_y)):
                with open(mp.artifact_path("cnn_lstm", "AAPL", suffix), "wb") as f:
                    pickle.dump(obj, f)
            for suffix in (".keras", "_scaler_x.pkl", "_scaler_y.pkl"):
                mp.touch(mp.artifact_path("cnn_lstm", "AAPL", suffix))

        return {"write": write, "models_ns": fake_models_ns, "refit": refit}

    def _run(self, engine, df, walkforward=None):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True))
            stack.enter_context(mock.patch("settings.settings.FORECAST_MODEL_RETRAIN_DAYS", 7))
            if walkforward is not None:
                stack.enter_context(mock.patch(
                    "settings.settings.FORECAST_CNN_LSTM_WALKFORWARD_SCALING", walkforward
                ))
            return engine.run_cnn_lstm_forecast(df, horizons=self.HORIZONS, ticker="AAPL")

    @staticmethod
    def _not_reused_infos(caplog):
        return [
            r.getMessage() for r in caplog.records
            if r.levelno == logging.INFO and "not reused" in r.getMessage()
        ]

    @pytest.mark.parametrize("walkforward", [False, True])
    def test_stamped_matching_cache_is_reused(self, engine, cache, walkforward, caplog):
        df = _bars_df(277)  # live size: a refit really reaches training
        cache["write"](df)
        with mock.patch("settings.settings.FORECAST_CNN_LSTM_WALKFORWARD_SCALING", walkforward):
            _write_stamp(engine, self.HORIZONS)
        with caplog.at_level(logging.INFO, logger="ForecastingEngine"):
            result = self._run(engine, df, walkforward=walkforward)
        assert cache["models_ns"].load_calls == 1
        cache["refit"].assert_not_called()
        assert all(np.isfinite(v) for v in result.values())
        assert self._not_reused_infos(caplog) == []

    def test_old_unstamped_cache_is_refit(self, engine, cache, caplog):
        """A cache saved before stamping (e.g. the old train-only scalers)
        has no _meta.json and must be refit, not reused until staleness."""
        df = _bars_df(277)  # live size: a refit really reaches training
        cache["write"](df)
        with caplog.at_level(logging.INFO, logger="ForecastingEngine"):
            self._run(engine, df)
        assert cache["models_ns"].load_calls == 0
        cache["refit"].assert_called_once()
        infos = self._not_reused_infos(caplog)
        assert len(infos) == 1 and "stamp" in infos[0]

    def test_older_scaling_convention_version_is_refit(self, engine, cache, caplog):
        df = _bars_df(277)  # live size: a refit really reaches training
        cache["write"](df)
        _write_stamp(
            engine, self.HORIZONS,
            scaling_convention_version=ForecastingEngine.LSTM_CACHE_SCALING_VERSION - 1,
        )
        with caplog.at_level(logging.INFO, logger="ForecastingEngine"):
            self._run(engine, df)
        assert cache["models_ns"].load_calls == 0
        cache["refit"].assert_called_once()
        assert "scaling_convention_version" in self._not_reused_infos(caplog)[0]

    @pytest.mark.parametrize("saved_with,running_with", [(True, False), (False, True)])
    def test_walkforward_flag_mismatch_is_refit(self, engine, cache, saved_with, running_with, caplog):
        """A cache trained with FORECAST_CNN_LSTM_WALKFORWARD_SCALING one way
        must not be reused after the flag is flipped."""
        df = _bars_df(277)  # live size: a refit really reaches training
        cache["write"](df)
        with mock.patch("settings.settings.FORECAST_CNN_LSTM_WALKFORWARD_SCALING", saved_with):
            _write_stamp(engine, self.HORIZONS)
        with caplog.at_level(logging.INFO, logger="ForecastingEngine"):
            self._run(engine, df, walkforward=running_with)
        assert cache["models_ns"].load_calls == 0
        cache["refit"].assert_called_once()
        assert "walkforward_scaling" in self._not_reused_infos(caplog)[0]

    def test_unreadable_or_saving_stamp_is_refit(self, engine, cache):
        df = _bars_df(277)  # live size: a refit really reaches training
        cache["write"](df)
        meta_path = mp.artifact_path("cnn_lstm", "AAPL", "_meta.json")
        meta_path.write_text("{not json")
        self._run(engine, df)
        assert cache["models_ns"].load_calls == 0
        mp.write_metadata(meta_path, {"status": "saving"})
        self._run(engine, df)
        assert cache["models_ns"].load_calls == 0
        assert cache["refit"].call_count == 2

    def test_latest_close_far_outside_cached_scaler_range_is_refit(self, engine, cache, caplog):
        """AAPL-shaped: a stamped cache whose scaler_y tops out far below the
        latest close (e.g. [171, 285] vs 349) is refit."""
        df = _bars_df(277)  # live size: a refit really reaches training
        last_close = float(engine.build_lstm_features(df)["Close"].iloc[-1])
        lo, hi = last_close * 0.49, last_close * 0.82  # ~[171, 285] at a 349 close
        cache["write"](df, scaler_close=np.array([[lo], [hi]]))
        _write_stamp(engine, self.HORIZONS)
        with caplog.at_level(logging.INFO, logger="ForecastingEngine"):
            self._run(engine, df)
        assert cache["models_ns"].load_calls == 0
        cache["refit"].assert_called_once()
        assert "outside cached scaler_y range" in self._not_reused_infos(caplog)[0]

    def test_latest_close_slightly_above_cached_range_is_still_reused(self, engine, cache):
        df = _bars_df(277)  # live size: a refit really reaches training
        last_close = float(engine.build_lstm_features(df)["Close"].iloc[-1])
        # Range width 0.2*close; close sits 10% of that width above the max.
        hi = last_close - 0.02 * last_close
        lo = hi - 0.2 * last_close
        cache["write"](df, scaler_close=np.array([[lo], [hi]]))
        _write_stamp(engine, self.HORIZONS)
        self._run(engine, df)
        assert cache["models_ns"].load_calls == 1
        cache["refit"].assert_not_called()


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
        monkeypatch.setattr(forecasting_engine, "TENSORFLOW_AVAILABLE", True)
        monkeypatch.setattr(forecasting_engine, "PROPHET_AVAILABLE", True)
        captured = {}

        def _fake_lstm(history_df, horizons=(10, 30, 60, 90), days_forward=None, ticker=None, **_kw):
            captured["cnn_lstm_called"] = True  # retired 2026-12: must stay unset
            return {h: 0.0 for h in horizons}

        def _fake_prophet(history_series, days_forward, ticker=None, **_kw):
            captured["prophet_ticker"] = ticker
            last = float(history_series.iloc[-1])
            return last, last, last

        monkeypatch.setattr(engine, "run_cnn_lstm_forecast", _fake_lstm)
        monkeypatch.setattr(engine, "run_prophet_forecast", _fake_prophet)

        series = _price_series(80)
        row = pd.Series({"sector": "Technology"})  # no Symbol/Ticker key
        engine.generate_forecast(row, current_price=100.0, history_series=series)

        assert "cnn_lstm_called" not in captured  # retired: generate_forecast never calls it
        assert captured["prophet_ticker"] is None

    def test_labeled_row_passes_real_ticker(self, engine, monkeypatch):
        monkeypatch.setattr(forecasting_engine, "TENSORFLOW_AVAILABLE", True)
        monkeypatch.setattr(forecasting_engine, "PROPHET_AVAILABLE", True)
        captured = {}

        def _fake_lstm(history_df, horizons=(10, 30, 60, 90), days_forward=None, ticker=None, **_kw):
            captured["cnn_lstm_called"] = True  # retired 2026-12: must stay unset
            return {h: 0.0 for h in horizons}

        def _fake_prophet(history_series, days_forward, ticker=None, **_kw):
            captured["prophet_ticker"] = ticker
            last = float(history_series.iloc[-1])
            return last, last, last

        monkeypatch.setattr(engine, "run_cnn_lstm_forecast", _fake_lstm)
        monkeypatch.setattr(engine, "run_prophet_forecast", _fake_prophet)

        series = _price_series(80)
        row = pd.Series({"sector": "Technology", "Symbol": "aapl"})
        engine.generate_forecast(row, current_price=100.0, history_series=series)

        assert "cnn_lstm_called" not in captured  # retired: generate_forecast never calls it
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
