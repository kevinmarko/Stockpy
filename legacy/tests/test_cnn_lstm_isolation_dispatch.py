"""
tests/test_cnn_lstm_isolation_dispatch.py
==========================================
Verifies ForecastingEngine.run_cnn_lstm_forecast's dispatch between the
legacy in-process path and the CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED
subprocess path (issue #381, docs/known_issues/cnn_lstm_tf_deadlock.md).

Uses the same TENSORFLOW_AVAILABLE/Sequential monkeypatch technique as
tests/test_forecast_model_persistence.py (collection-order independent,
unlike the sys.modules injection tests/test_forecasting_lookahead.py and
tests/test_cnn_lstm_worker.py use). cnn_lstm_process_pool.run_in_subprocess
is stubbed here, so these tests verify DISPATCH -- which path runs, with
what arguments, how failures propagate -- not the real multiprocessing
mechanics (tests/test_cnn_lstm_process_pool.py) or real TensorFlow model
behavior (tests/test_cnn_lstm_worker.py).
"""

from __future__ import annotations

import math
from unittest import mock

import numpy as np
import pandas as pd
import pytest

import forecasting_engine
from forecasting_engine import ForecastingEngine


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
def _fake_tf_available(monkeypatch):
    """Every test in this file needs TENSORFLOW_AVAILABLE=True to reach
    run_cnn_lstm_forecast's training/dispatch logic at all. Sequential is
    made to raise loudly if ever touched -- the isolated-path tests use that
    to PROVE the legacy in-process path was not entered."""
    monkeypatch.setattr(forecasting_engine, "TENSORFLOW_AVAILABLE", True)
    monkeypatch.setattr(
        forecasting_engine, "Sequential",
        mock.Mock(side_effect=AssertionError("legacy in-process path must not run")),
        raising=False,
    )


class TestFreshFitIsolationDispatch:
    def test_isolation_enabled_dispatches_to_run_in_subprocess(self, engine):
        horizons = (10, 30, 60, 90)
        fake_result = {"pred_scaled": [0.5, 0.5, 0.5, 0.5], "saved": False}

        with mock.patch("settings.settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED", True), \
             mock.patch("cnn_lstm_process_pool.run_in_subprocess", return_value=fake_result) as mock_run:
            df = _bars_df(340)
            result = engine.run_cnn_lstm_forecast(df, horizons=horizons)

        assert set(result.keys()) == set(horizons)
        mock_run.assert_called_once()
        called_func, called_args = mock_run.call_args[0]
        assert called_func.__name__ == "fit_predict_cnn_lstm"
        X_seq, Y_seq, last_window, num_horizons, max_h, save_path = called_args
        assert num_horizons == 4
        assert max_h == max(horizons)
        assert save_path is None  # persistence not enabled in this test
        assert isinstance(X_seq, np.ndarray) and isinstance(Y_seq, np.ndarray)

    def test_isolation_enabled_and_persistence_enabled_passes_save_path(self, engine, tmp_path, monkeypatch):
        from forecasting import model_persistence as mp
        monkeypatch.setattr(mp, "MODELS_DIR", tmp_path / "forecast_cache")
        fake_result = {"pred_scaled": [0.5, 0.5, 0.5, 0.5], "saved": True}

        with mock.patch("settings.settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED", True), \
             mock.patch("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True), \
             mock.patch("cnn_lstm_process_pool.run_in_subprocess", return_value=fake_result) as mock_run:
            df = _bars_df(340)
            engine.run_cnn_lstm_forecast(df, horizons=(10, 30, 60, 90), ticker="ISOTEST")

        _, called_args = mock_run.call_args[0]
        save_path = called_args[5]
        assert save_path is not None
        assert "ISOTEST" in str(save_path) or "cnn_lstm" in str(save_path)

    def test_worker_no_validation_fit_is_logged_at_info_by_the_parent(self, engine, caplog):
        """The worker process's logging is unconfigured, so when it reports
        validated=False (purge impossible) the parent logs it at INFO -- and
        nothing mentions the old leaking fallback."""
        import logging
        fake_result = {"pred_scaled": [0.5, 0.5, 0.5, 0.5], "saved": False, "validated": False}
        with caplog.at_level(logging.INFO, logger="ForecastingEngine"), \
             mock.patch("settings.settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED", True), \
             mock.patch("cnn_lstm_process_pool.run_in_subprocess", return_value=fake_result):
            engine.run_cnn_lstm_forecast(_bars_df(277), horizons=(10, 30, 60, 90), ticker="LIVE")

        infos = [r for r in caplog.records if r.levelno == logging.INFO]
        assert any("trained without validation data" in r.getMessage() for r in infos)
        assert not any("accepting lookahead leak" in r.getMessage() for r in caplog.records)

    def test_isolated_save_writes_the_cache_stamp_last(self, engine, tmp_path, monkeypatch):
        """After an isolated fit+save the metadata sidecar carries the
        current scaling-convention stamp, so the next cycle can reuse it."""
        from forecasting import model_persistence as mp
        monkeypatch.setattr(mp, "MODELS_DIR", tmp_path / "forecast_cache")
        horizons = (10, 30, 60, 90)
        fake_result = {"pred_scaled": [0.5, 0.5, 0.5, 0.5], "saved": True, "validated": False}

        with mock.patch("settings.settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED", True), \
             mock.patch("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True), \
             mock.patch("cnn_lstm_process_pool.run_in_subprocess", return_value=fake_result):
            engine.run_cnn_lstm_forecast(_bars_df(340), horizons=horizons, ticker="STAMP")

        meta = mp.read_metadata(mp.artifact_path("cnn_lstm", "STAMP", "_meta.json"))
        assert meta == engine._cnn_lstm_cache_stamp(
            engine._cnn_lstm_walkforward_enabled(), horizons
        )
        assert meta["scaling_convention_version"] == ForecastingEngine.LSTM_CACHE_SCALING_VERSION

    def test_partial_save_leaves_no_valid_stamp(self, engine, tmp_path, monkeypatch):
        """The worker overwrites the .keras before the parent saves the
        scalers. If a scaler save then fails, an OLD valid stamp must not
        survive to pair the new model with old scalers on the next load."""
        from forecasting import model_persistence as mp
        monkeypatch.setattr(mp, "MODELS_DIR", tmp_path / "forecast_cache")
        horizons = (10, 30, 60, 90)
        meta_path = mp.artifact_path("cnn_lstm", "PARTIAL", "_meta.json")
        mp.write_metadata(
            meta_path,
            engine._cnn_lstm_cache_stamp(engine._cnn_lstm_walkforward_enabled(), horizons),
        )
        fake_result = {"pred_scaled": [0.5, 0.5, 0.5, 0.5], "saved": True, "validated": False}

        with mock.patch("settings.settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED", True), \
             mock.patch("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True), \
             mock.patch("cnn_lstm_process_pool.run_in_subprocess", return_value=fake_result), \
             mock.patch("pickle.dump", side_effect=OSError("disk full")):
            result = engine.run_cnn_lstm_forecast(_bars_df(340), horizons=horizons, ticker="PARTIAL")

        assert set(result) == set(horizons)  # the save failure never fails the forecast
        stored = mp.read_metadata(meta_path)
        assert ForecastingEngine._cnn_lstm_cache_stamp_mismatch(
            stored, engine._cnn_lstm_cache_stamp(engine._cnn_lstm_walkforward_enabled(), horizons)
        ) is not None

    def test_subprocess_failure_degrades_to_nan_result(self, engine):
        """Timeout / BrokenWorkerPool / a real training exception inside the
        worker must never crash the pipeline -- CONSTRAINT #6 -- and must
        degrade to an honest NaN, not a fabricated 0.0 (CONSTRAINT #4). The
        existing outer try/except in run_cnn_lstm_forecast already covers
        this; this test proves the isolation dispatch doesn't bypass it."""
        horizons = (10, 30, 60, 90)
        with mock.patch("settings.settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED", True), \
             mock.patch("cnn_lstm_process_pool.run_in_subprocess", side_effect=TimeoutError("stuck")):
            df = _bars_df(340)
            result = engine.run_cnn_lstm_forecast(df, horizons=horizons)

        assert set(result.keys()) == set(horizons)
        assert all(math.isnan(v) for v in result.values())

    def test_isolation_enabled_by_default_dispatches_to_subprocess(self, engine):
        """As of 2026-07-31 (docs/known_issues/cnn_lstm_tf_deadlock.md, Round
        7), CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED defaults True -- no override
        needed. This locks in that default: unlike
        test_isolation_enabled_dispatches_to_run_in_subprocess above, this
        test deliberately does NOT patch the setting."""
        horizons = (10, 30, 60, 90)
        fake_result = {"pred_scaled": [0.5, 0.5, 0.5, 0.5], "saved": False}

        with mock.patch("cnn_lstm_process_pool.run_in_subprocess", return_value=fake_result) as mock_run:
            df = _bars_df(340)
            result = engine.run_cnn_lstm_forecast(df, horizons=horizons)

        assert set(result.keys()) == set(horizons)
        mock_run.assert_called_once()
        called_func = mock_run.call_args[0][0]
        assert called_func.__name__ == "fit_predict_cnn_lstm"

    def test_isolation_explicitly_disabled_uses_legacy_in_process_path(self, engine, monkeypatch):
        """CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED=False (an explicit operator
        opt-out from the 2026-07-31 default -- see the test above): the
        legacy path must run to a real result, and the isolation pool must
        never be touched. Both directions are proven at once -- if dispatch
        went the wrong way either function's raising side effect would be
        hit, the outer except would swallow it, and the fit-call / result
        assertions below would fail."""
        import sys
        import types

        working_sequential = mock.MagicMock()
        working_sequential.return_value.predict.return_value = np.ones((1, 4)) * 0.5
        monkeypatch.setattr(forecasting_engine, "Sequential", working_sequential, raising=False)
        monkeypatch.setattr(forecasting_engine, "Conv1D", mock.MagicMock(), raising=False)
        monkeypatch.setattr(forecasting_engine, "LSTM", mock.MagicMock(), raising=False)
        monkeypatch.setattr(forecasting_engine, "Dense", mock.MagicMock(), raising=False)
        monkeypatch.setattr(forecasting_engine, "MaxPooling1D", mock.MagicMock(), raising=False)

        # EarlyStopping is imported locally (`from tensorflow.keras.callbacks
        # import EarlyStopping`) inside the legacy branch -- mock the real
        # import target via sys.modules rather than a module-level name, and
        # scope it to this test via monkeypatch so it can't leak into other
        # test files' collection order.
        import importlib.machinery

        mock_callbacks = types.ModuleType('tensorflow.keras.callbacks')
        mock_callbacks.EarlyStopping = mock.MagicMock()
        mock_keras = types.ModuleType('tensorflow.keras')
        mock_keras.callbacks = mock_callbacks
        mock_tf = types.ModuleType('tensorflow')
        mock_tf.keras = mock_keras
        mock_tf.random = mock.MagicMock()  # tf.random.set_seed(...) -- CNN-LSTM reproducibility seed
        for _m in (mock_tf, mock_keras, mock_callbacks):
            _m.__spec__ = importlib.machinery.ModuleSpec(_m.__name__, None)
        monkeypatch.setitem(sys.modules, 'tensorflow', mock_tf)
        monkeypatch.setitem(sys.modules, 'tensorflow.keras', mock_keras)
        monkeypatch.setitem(sys.modules, 'tensorflow.keras.callbacks', mock_callbacks)
        # The legacy branch reads the MODULE-GLOBAL `tf` name (set at
        # forecasting_engine.py's own import time), not a fresh per-call
        # import -- same fragility as Sequential/Conv1D/etc above, same fix.
        monkeypatch.setattr(forecasting_engine, "tf", mock_tf, raising=False)

        with mock.patch("settings.settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED", False), \
             mock.patch(
                 "cnn_lstm_process_pool.run_in_subprocess",
                 side_effect=AssertionError("isolation path must not run when disabled"),
             ):
            df = _bars_df(340)
            result = engine.run_cnn_lstm_forecast(df, horizons=(10, 30, 60, 90))

        assert set(result.keys()) == {10, 30, 60, 90}
        working_sequential.return_value.fit.assert_called_once()


class TestCachedModelIsolationDispatch:
    def test_isolation_enabled_dispatches_cached_predict_to_subprocess(self, engine, tmp_path, monkeypatch):
        import pickle
        from sklearn.preprocessing import MinMaxScaler
        from forecasting import model_persistence as mp

        monkeypatch.setattr(mp, "MODELS_DIR", tmp_path / "forecast_cache")

        horizons = (10, 30, 60, 90)
        df = _bars_df(120)
        df_features = engine.build_lstm_features(df)
        feature_cols = engine.LSTM_FEATURE_COLS
        scaler_X = MinMaxScaler().fit(df_features[feature_cols].values)
        scaler_y = MinMaxScaler().fit(df_features[["Close"]].values)

        keras_path = mp.artifact_path("cnn_lstm", "AAPL", ".keras")
        scaler_x_path = mp.artifact_path("cnn_lstm", "AAPL", "_scaler_x.pkl")
        scaler_y_path = mp.artifact_path("cnn_lstm", "AAPL", "_scaler_y.pkl")
        keras_path.write_bytes(b"stub")  # load happens in the (mocked) subprocess
        with open(scaler_x_path, "wb") as f:
            pickle.dump(scaler_X, f)
        with open(scaler_y_path, "wb") as f:
            pickle.dump(scaler_y, f)
        for p in (keras_path, scaler_x_path, scaler_y_path):
            mp.touch(p)
        # A reusable cache must carry the current scaling-convention stamp.
        mp.write_metadata(
            mp.artifact_path("cnn_lstm", "AAPL", "_meta.json"),
            engine._cnn_lstm_cache_stamp(engine._cnn_lstm_walkforward_enabled(), horizons),
        )

        fake_result = {"pred_scaled": [0.5, 0.5, 0.5, 0.5]}
        with mock.patch("settings.settings.FORECAST_MODEL_PERSISTENCE_ENABLED", True), \
             mock.patch("settings.settings.FORECAST_MODEL_RETRAIN_DAYS", 7), \
             mock.patch("settings.settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED", True), \
             mock.patch("cnn_lstm_process_pool.run_in_subprocess", return_value=fake_result) as mock_run:
            result = engine.run_cnn_lstm_forecast(df, horizons=horizons, ticker="AAPL")

        assert set(result.keys()) == set(horizons)
        mock_run.assert_called_once()
        called_func = mock_run.call_args[0][0]
        assert called_func.__name__ == "load_predict_cnn_lstm"
