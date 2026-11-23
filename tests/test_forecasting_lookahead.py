import sys
from unittest.mock import MagicMock, patch
import numpy as np
import pandas as pd

import types

import importlib.machinery

# Fake TensorFlow modules, installed only while this module's tests run (see
# _tensorflow_stub_for_this_module below)
mock_tf = types.ModuleType('tensorflow')
mock_keras = types.ModuleType('tensorflow.keras')
mock_models = types.ModuleType('tensorflow.keras.models')
mock_layers = types.ModuleType('tensorflow.keras.layers')
mock_callbacks = types.ModuleType('tensorflow.keras.callbacks')
for _m in (mock_tf, mock_keras, mock_models, mock_layers, mock_callbacks):
    _m.__spec__ = importlib.machinery.ModuleSpec(_m.__name__, None)

# Wire them together just in case
mock_tf.keras = mock_keras
mock_keras.models = mock_models
mock_keras.layers = mock_layers
mock_keras.callbacks = mock_callbacks
mock_tf.random = MagicMock()  # tf.random.set_seed(...) -- CNN-LSTM reproducibility seed

# Create the specific mock class for Sequential
mock_sequential = MagicMock()
# By default, predict should return a 2D array of shape (1, 4) with dummy scaled values
mock_sequential.return_value.predict.return_value = np.ones((1, 4)) * 0.5
mock_models.Sequential = mock_sequential

# Add other required imports
mock_layers.Conv1D = MagicMock()
mock_layers.LSTM = MagicMock()
mock_layers.Dense = MagicMock()
mock_layers.MaxPooling1D = MagicMock()
mock_callbacks.EarlyStopping = MagicMock()

_TF_STUBS = {
    'tensorflow': mock_tf,
    'tensorflow.keras': mock_keras,
    'tensorflow.keras.models': mock_models,
    'tensorflow.keras.layers': mock_layers,
    'tensorflow.keras.callbacks': mock_callbacks,
}

# Imported as-is, with no stub in sys.modules. Importing it under the stub made
# its own find_spec probe (CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED, the default)
# report TensorFlow as installed whenever this file was the first to import it.
import forecasting_engine

import pytest
from sklearn.preprocessing import MinMaxScaler
from forecasting_engine import ForecastingEngine

from tests._tensorflow_stub import scoped_tensorflow_stub

# Sequential/Conv1D/LSTM/Dense/MaxPooling1D are bound at forecasting_engine's
# MODULE level only if `import tensorflow` succeeded when the module was first
# imported process-wide, which is whatever the real environment provided (None
# when TensorFlow isn't installed), no matter what sys.modules['tensorflow'] is
# later. So they, the module-global `tf` and the availability flag are bound
# directly.
_ENGINE_BINDINGS = {
    "TENSORFLOW_AVAILABLE": True,
    "tf": mock_tf,
    "Sequential": mock_models.Sequential,
    "Conv1D": mock_layers.Conv1D,
    "LSTM": mock_layers.LSTM,
    "Dense": mock_layers.Dense,
    "MaxPooling1D": mock_layers.MaxPooling1D,
}


@pytest.fixture(scope="module", autouse=True)
def _tensorflow_stub_for_this_module():
    """The fake TensorFlow, for this module's tests only.

    sys.modules needs it at call time too: the legacy in-process branch runs
    ``from tensorflow.keras.callbacks import EarlyStopping`` inside
    run_cnn_lstm_forecast. It and the bindings above used to be applied at
    module level, which leaked them into every later test module in the worker
    (forecasting_engine.TENSORFLOW_AVAILABLE stayed True;
    docs/known_issues/tensorflow_test_stub_leak_2026_11.md).
    """
    with scoped_tensorflow_stub(_TF_STUBS, forecasting_engine, _ENGINE_BINDINGS):
        yield


@pytest.fixture(autouse=True)
def _force_legacy_in_process_cnn_lstm_path(monkeypatch):
    """This whole file drives run_cnn_lstm_forecast through the module-level
    `mock_tf`/`Sequential` injection above (sys.modules-style, matching this
    file's own docstring/comments) -- i.e. every assertion here (fit_kwargs,
    numpy/tf seeding, MinMaxScaler.fit call args) is checking the LEGACY
    in-process training path's own behavior. CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED
    defaults True as of 2026-07-31 (docs/known_issues/cnn_lstm_tf_deadlock.md,
    Round 7) -- routing through the real subprocess pool here would bypass
    every mock in this file (a spawned worker gets a fresh interpreter, real
    installed TensorFlow, none of mock_tf) and either hang or silently start
    running real, slow training instead of the fast deterministic mocked path
    this file is built around. Isolation dispatch itself has its own dedicated
    coverage in tests/test_cnn_lstm_isolation_dispatch.py."""
    monkeypatch.setattr("settings.settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED", False)


@pytest.fixture
def sine_wave_data():
    """Generates a deterministic sine-wave series (340 days).

    340 raw rows survives build_lstm_features' warm-up dropna at ~319 feature
    rows -- comfortably above the lookback + max_horizon - 1 +
    LSTM_MIN_TRAINING_WINDOWS = 209-row floor run_cnn_lstm_forecast needs
    (see the min_required gate there), so the model really trains and no
    consuming test passes on the zero-fallback sentinel.
    """
    PERIODS = 340
    dates = pd.date_range(end="2026-06-24", periods=PERIODS)
    # Sine wave for Close
    t = np.linspace(0, 6 * np.pi, PERIODS)
    close = 100.0 + 10.0 * np.sin(t)

    df = pd.DataFrame({
        "Open": close - 0.5,
        "High": close + 0.5,
        "Low": close - 0.5,
        "Close": close,
        "Volume": [1000.0] * PERIODS
    }, index=dates)
    return df

def test_forecasting_scaler_fit_on_rows_through_origin(sine_wave_data):
    """
    Asserts:
    1. MinMaxScaler.fit is called on every feature row up to the forecast
       origin (the last available close). Only the last max_horizon rows lack
       a realized target, and those are excluded from the training WINDOWS,
       not from the scaler -- withholding lookback + max_horizon rows (the old
       behavior) left the scaler blind to the newest prices.
    2. The forecast horizon shape is correct.
    """
    engine = ForecastingEngine()
    horizons = (10, 30, 60, 90)

    # Pre-calculate features to know the expected length after dropna
    df_features = engine.build_lstm_features(sine_wave_data)
    N_features = len(df_features)
    expected_train_len = N_features
    
    fit_call_args = []
    
    # Store the original fit method to call it so scaling doesn't break
    original_fit = MinMaxScaler.fit
    
    def mock_fit(self, X, y=None):
        fit_call_args.append(X)
        return original_fit(self, X, y)
        
    with patch.object(MinMaxScaler, 'fit', autospec=True, side_effect=mock_fit):
        forecasts = engine.run_cnn_lstm_forecast(sine_wave_data, horizons=horizons)
        
        # Verify TensorFlow forecast returned result or fallback
        assert isinstance(forecasts, dict)
        assert len(forecasts) == len(horizons)
        for h in horizons:
            assert h in forecasts

        # Guard against the silent-zero fallback: a dict with the right keys
        # is also what run_cnn_lstm_forecast returns when it gives up early
        # (insufficient history, or zero supervised windows built) -- neither
        # of those should be able to happen with this fixture's row count, so
        # a real (mocked) predict() must have run and produced non-zero,
        # inverse-transformed prices.
        for h in horizons:
            assert forecasts[h] != 0.0, (
                f"forecast for horizon {h} was exactly 0.0 -- the model "
                "likely never trained (insufficient-history gate or empty "
                "window-building silently degraded to the zero sentinel)."
            )

        # Verify the MinMaxScaler fit arguments
        # MinMaxScaler is fit on feature matrix X (columns: feature_cols) and Close price y.
        # We expect fit to be called at least twice (once for X, once for y)
        assert len(fit_call_args) >= 2, "MinMaxScaler.fit was not called as expected."
        
        for arg in fit_call_args:
            # The length of the passed training slice must be exactly expected_train_len
            assert len(arg) == expected_train_len, (
                f"MinMaxScaler.fit was called on size {len(arg)} but training slice expected {expected_train_len}."
            )


def test_legacy_in_process_path_seeds_numpy_and_tf_before_fit(sine_wave_data):
    """The in-process fallback branch (CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED
    off) must seed np.random/tf.random with CNN_LSTM_RANDOM_SEED before
    building the model, same as the subprocess-isolated path in
    cnn_lstm_worker.py (tests/test_cnn_lstm_worker.py)."""
    from cnn_lstm_worker import CNN_LSTM_RANDOM_SEED

    engine = ForecastingEngine()
    with patch("numpy.random.seed") as mock_np_seed:
        engine.run_cnn_lstm_forecast(sine_wave_data, horizons=(10, 30, 60, 90))

    mock_np_seed.assert_called_once_with(CNN_LSTM_RANDOM_SEED)
    mock_tf.random.set_seed.assert_called_with(CNN_LSTM_RANDOM_SEED)


# =============================================================================
# fit_scalers_walkforward_windows() -- opt-in walk-forward scaler (B1)
# =============================================================================
# Phase-1 audit item B1: settings.FORECAST_CNN_LSTM_WALKFORWARD_SCALING (default
# False) gates a stricter, per-window expanding-min/max scaler alternative to
# fit_scalers_on_train's single train/reserve split. These tests prove (a) the
# new function is itself causal via the same perturbation style as
# TestMakeDirectMultistepWindowsIndexing, and (b) the flag actually routes
# run_cnn_lstm_forecast to the new path when True and never when False/unset.

class TestFitScalersWalkforwardWindowsIndexing:
    def test_perturbing_rows_at_or_after_a_windows_end_never_changes_that_window(self):
        """Causality proof: a naive re-implementation could easily let a
        window's expanding min/max leak rows at or after its own end. Two
        DataFrames sharing an identical prefix but diverging only in the last
        few rows must produce byte-identical X/Y for every window whose own
        reach (window rows + horizon targets) never touches the diverging
        region."""
        rng = np.random.default_rng(42)
        lookback = 4
        horizons = [2]
        feature_cols = ["F0", "F1"]
        n_rows = 40
        n_reserve = 0  # exercise the full array as "train" for this unit test

        base_values = rng.normal(loc=50, scale=10, size=(n_rows, 2))
        close_values = rng.normal(loc=100, scale=5, size=n_rows)
        df_base = pd.DataFrame(base_values, columns=feature_cols)
        df_base["Close"] = close_values

        df_perturbed = df_base.copy()
        perturb_start = n_rows - 3
        df_perturbed.iloc[perturb_start:, :] = df_perturbed.iloc[perturb_start:, :] + 1000.0

        X_a, Y_a = ForecastingEngine.fit_scalers_walkforward_windows(
            df_base, feature_cols, lookback, horizons, n_reserve
        )
        X_b, Y_b = ForecastingEngine.fit_scalers_walkforward_windows(
            df_perturbed, feature_cols, lookback, horizons, n_reserve
        )
        assert X_a.shape == X_b.shape and X_a.shape[0] > 0

        max_h = max(horizons)
        safe_windows = 0
        for k in range(X_a.shape[0]):
            end = lookback + k
            last = end - 1
            target_idx = [last + h for h in horizons]
            if end <= perturb_start and max(target_idx) < perturb_start:
                safe_windows += 1
                np.testing.assert_array_equal(X_a[k], X_b[k])
                np.testing.assert_array_equal(Y_a[k], Y_b[k])
        assert safe_windows > 0, "fixture produced no windows entirely before the perturbed region"

    def test_window_scale_matches_hand_computed_expanding_minmax(self):
        """Direct correctness check (not just causality): window k's scaled
        values equal (x - running_min) / (running_max - running_min) computed
        by hand over rows [0, window_end)."""
        lookback = 3
        horizons = [1]
        feature_cols = ["F0"]
        values = np.array([1.0, 5.0, 2.0, 8.0, 3.0, 9.0, 4.0, 10.0], dtype=float)
        df = pd.DataFrame({"F0": values, "Close": values})

        X_seq, Y_seq = ForecastingEngine.fit_scalers_walkforward_windows(
            df, feature_cols, lookback, horizons, n_reserve=0
        )
        # First window: end=lookback=3, last=2 -> expanding stats over rows [0,2]
        # inclusive = values[0:3] = [1,5,2] -> min=1, max=5.
        lo, hi = values[0:3].min(), values[0:3].max()
        expected_window0 = (values[0:3] - lo) / (hi - lo)
        np.testing.assert_allclose(X_seq[0, :, 0], expected_window0)
        expected_label0 = (values[3] - lo) / (hi - lo)  # last+h = 2+1 = 3
        np.testing.assert_allclose(Y_seq[0], [expected_label0])


class TestWalkforwardScalingOptIn:
    def test_default_off_never_calls_walkforward_path(self, sine_wave_data):
        """settings.FORECAST_CNN_LSTM_WALKFORWARD_SCALING is False unless
        explicitly enabled, so run_cnn_lstm_forecast must keep using
        make_direct_multistep_windows -- the pre-existing, unaffected path."""
        engine = ForecastingEngine()
        horizons = (10, 30, 60, 90)
        calls = {"direct": 0, "walkforward": 0}
        orig_direct = ForecastingEngine.make_direct_multistep_windows
        orig_wf = ForecastingEngine.fit_scalers_walkforward_windows

        def spy_direct(*a, **kw):
            calls["direct"] += 1
            return orig_direct(*a, **kw)

        def spy_wf(*a, **kw):
            calls["walkforward"] += 1
            return orig_wf(*a, **kw)

        with patch.object(ForecastingEngine, "make_direct_multistep_windows", staticmethod(spy_direct)), \
             patch.object(ForecastingEngine, "fit_scalers_walkforward_windows", staticmethod(spy_wf)):
            forecasts = engine.run_cnn_lstm_forecast(sine_wave_data, horizons=horizons)

        assert calls == {"direct": 1, "walkforward": 0}
        assert isinstance(forecasts, dict) and len(forecasts) == len(horizons)

    def test_opt_in_flag_routes_to_walkforward_path(self, sine_wave_data, monkeypatch):
        """settings.FORECAST_CNN_LSTM_WALKFORWARD_SCALING=True must route
        run_cnn_lstm_forecast through fit_scalers_walkforward_windows instead
        (Phase-1 audit item B1)."""
        from settings import settings as live_settings
        monkeypatch.setattr(
            live_settings, "FORECAST_CNN_LSTM_WALKFORWARD_SCALING", True, raising=False
        )

        engine = ForecastingEngine()
        horizons = (10, 30, 60, 90)
        calls = {"direct": 0, "walkforward": 0}
        orig_direct = ForecastingEngine.make_direct_multistep_windows
        orig_wf = ForecastingEngine.fit_scalers_walkforward_windows

        def spy_direct(*a, **kw):
            calls["direct"] += 1
            return orig_direct(*a, **kw)

        def spy_wf(*a, **kw):
            calls["walkforward"] += 1
            return orig_wf(*a, **kw)

        with patch.object(ForecastingEngine, "make_direct_multistep_windows", staticmethod(spy_direct)), \
             patch.object(ForecastingEngine, "fit_scalers_walkforward_windows", staticmethod(spy_wf)):
            forecasts = engine.run_cnn_lstm_forecast(sine_wave_data, horizons=horizons)

        assert calls == {"direct": 0, "walkforward": 1}
        assert isinstance(forecasts, dict) and len(forecasts) == len(horizons)


# =============================================================================
# purged_train_val_split() -- purge/embargo at the internal train/val boundary
# =============================================================================
# make_direct_multistep_windows() uses stride-1 overlapping windows (adjacent
# windows share lookback-1 raw rows). Keras's own validation_split=0.2 has no
# purge, so the training windows immediately before the internal train/val
# boundary are near-duplicates of the first validation windows -- optimistically
# biasing the val_loss EarlyStopping selects on. These tests prove the purge
# actually removes every overlapping window and that run_cnn_lstm_forecast
# routes through it instead of Keras's unpurged validation_split kwarg.

class TestPurgedTrainValSplit:
    def test_no_raw_row_overlap_between_train_and_val_windows(self):
        """Window k covers raw rows [k, k+lookback). After the purge, the last
        training window's raw span must not intersect the first validation
        window's raw span at all."""
        lookback = 10
        max_h = 30
        n_samples = 200
        X_seq = np.arange(n_samples).reshape(-1, 1, 1).repeat(lookback, axis=1)
        Y_seq = np.arange(n_samples).reshape(-1, 1)

        X_tr, Y_tr, X_val, Y_val = ForecastingEngine.purged_train_val_split(
            X_seq, Y_seq, lookback, max_h
        )
        assert len(X_tr) > 0 and len(X_val) > 0

        last_train_window_idx = len(X_tr) - 1
        first_val_window_idx = n_samples - len(X_val)
        
        max_train_label_idx = last_train_window_idx + lookback - 1 + max_h
        min_val_input_idx = first_val_window_idx
        
        assert max_train_label_idx < min_val_input_idx, (
            f"Train label extends to {max_train_label_idx} which leaks into "
            f"validation input starting at {min_val_input_idx}"
        )

    def test_val_fraction_matches_unpurged_boundary(self):
        """The purge only trims the training side; the validation set itself
        must still be exactly the chronologically-last val_fraction of
        windows, matching Keras's own validation_split semantics."""
        lookback = 5
        max_h = 10
        n_samples = 100
        X_seq = np.zeros((n_samples, lookback, 1))
        Y_seq = np.zeros((n_samples, 1))

        _, _, X_val, _ = ForecastingEngine.purged_train_val_split(
            X_seq, Y_seq, lookback, max_h, val_fraction=0.2
        )
        assert len(X_val) == 20

    @pytest.mark.parametrize("n_samples", [5, 107, 170])
    def test_impossible_purge_trains_on_all_windows_without_validation(self, n_samples, caplog):
        """When the embargo (lookback - 1 + max_h) leaves no training window
        -- 107 windows is the live ~256-row refit -- the split must return
        every window as training data and an EMPTY validation set. It must
        never fall back to an unpurged (leaking) split."""
        import logging
        lookback, max_h = 60, 90
        X_seq = np.arange(n_samples, dtype=float).reshape(-1, 1, 1).repeat(lookback, axis=1)
        Y_seq = np.arange(n_samples, dtype=float).reshape(-1, 1)

        with caplog.at_level(logging.INFO, logger="ForecastingEngine"):
            X_tr, Y_tr, X_val, Y_val = ForecastingEngine.purged_train_val_split(
                X_seq, Y_seq, lookback, max_h
            )
        np.testing.assert_array_equal(X_tr, X_seq)
        np.testing.assert_array_equal(Y_tr, Y_seq)
        assert len(X_val) == 0 and len(Y_val) == 0
        assert X_val.shape[1:] == X_seq.shape[1:] and Y_val.shape[1:] == Y_seq.shape[1:]
        assert not any("accepting lookahead leak" in r.getMessage() for r in caplog.records)
        assert not any(r.levelno >= logging.WARNING for r in caplog.records)
        assert any(
            r.levelno == logging.INFO and "without validation data" in r.getMessage()
            for r in caplog.records
        )

    def test_smallest_possible_purge_is_kept(self):
        """One window above the impossibility threshold the purged split is
        still used -- the no-validation path is only for when it can't be."""
        lookback, max_h = 60, 90
        embargo = lookback - 1 + max_h
        # n - round(0.2 n) - embargo >= 1  ->  n = 187 is the first size that works
        n_samples = 187
        assert ForecastingEngine.purged_train_val_split(
            np.zeros((186, lookback, 1)), np.zeros((186, 1)), lookback, max_h
        )[2].shape[0] == 0
        X_seq = np.zeros((n_samples, lookback, 1))
        Y_seq = np.zeros((n_samples, 1))
        X_tr, _, X_val, _ = ForecastingEngine.purged_train_val_split(X_seq, Y_seq, lookback, max_h)
        assert len(X_val) == round(0.2 * n_samples)
        assert len(X_tr) == n_samples - len(X_val) - embargo >= 1

    def test_run_cnn_lstm_forecast_uses_validation_data_not_validation_split(self):
        """When a purged split is possible (a long history), the in-process
        training path must call model.fit with an explicit purged
        validation_data=(...) and val_loss early stopping, never the
        unpurged validation_split kwarg."""
        import cnn_lstm_worker
        engine = ForecastingEngine()
        horizons = (10, 30, 60, 90)
        history = _trending_history(520)

        fit_mock = forecasting_engine.Sequential.return_value.fit
        fit_mock.reset_mock()
        forecasts = engine.run_cnn_lstm_forecast(history, horizons=horizons)
        assert isinstance(forecasts, dict) and len(forecasts) == len(horizons)

        assert fit_mock.called, "model.fit was never called"
        fit_args, fit_kwargs = fit_mock.call_args
        assert "validation_data" in fit_kwargs, (
            "run_cnn_lstm_forecast must pass a purged validation_data=(...) "
            "split, not rely on Keras's unpurged validation_split kwarg"
        )
        assert "validation_split" not in fit_kwargs
        assert len(fit_kwargs["validation_data"][0]) > 0
        assert fit_kwargs["epochs"] == cnn_lstm_worker.CNN_LSTM_EPOCHS
        es_kwargs = sys.modules["tensorflow.keras.callbacks"].EarlyStopping.call_args.kwargs
        assert es_kwargs["monitor"] == "val_loss"
        assert es_kwargs["restore_best_weights"] is True

    def test_live_size_refit_trains_without_validation_and_never_leaks(self, caplog):
        """The live ~256-feature-row refit (~107 windows) cannot be purged:
        model.fit must get every window, NO validation_data, the fixed
        no-validation epoch cap shared with the subprocess worker, and early
        stopping on the training loss -- and nothing may log the old
        'accepting lookahead leak' fallback."""
        import logging
        import cnn_lstm_worker
        engine = ForecastingEngine()
        history = _trending_history(277)

        fit_mock = forecasting_engine.Sequential.return_value.fit
        fit_mock.reset_mock()
        captured = {}
        orig = ForecastingEngine.purged_train_val_split

        def spy(X_seq, Y_seq, lookback, max_h, val_fraction=0.2):
            captured["n_windows"] = len(X_seq)
            return orig(X_seq, Y_seq, lookback, max_h, val_fraction)

        with caplog.at_level(logging.INFO, logger="ForecastingEngine"), \
             patch.object(ForecastingEngine, "purged_train_val_split", staticmethod(spy)):
            forecasts = engine.run_cnn_lstm_forecast(history, horizons=(10, 30, 60, 90))

        assert all(np.isfinite(v) for v in forecasts.values())
        assert fit_mock.call_count == 1
        fit_args, fit_kwargs = fit_mock.call_args
        assert "validation_data" not in fit_kwargs
        assert "validation_split" not in fit_kwargs
        assert len(fit_args[0]) == captured["n_windows"]
        assert fit_kwargs["epochs"] == cnn_lstm_worker.CNN_LSTM_NO_VAL_EPOCHS
        assert fit_kwargs["batch_size"] == cnn_lstm_worker.CNN_LSTM_BATCH_SIZE
        es_kwargs = sys.modules["tensorflow.keras.callbacks"].EarlyStopping.call_args.kwargs
        assert es_kwargs["monitor"] == "loss"
        assert not any("accepting lookahead leak" in r.getMessage() for r in caplog.records)


# =============================================================================
# build_lstm_features() -- direct perturbation coverage
# =============================================================================
# build_lstm_features()'s own docstring claims its causality "is verified by
# tests/test_indicators_lookahead.py via the perturbation detector" -- but
# that file only exercises the underlying pandas_ta primitives directly
# (ta.rsi/ta.macd/ta.atr/ta.aroon), never this assembled function itself
# (its specific sanitize_ohlcv preprocessing, fillna/ffill warm-up handling,
# and Volatility_20_Annual rolling-std computation were never directly
# proven causal). This closes that gap using the same
# tests.lookahead_check.verify_no_lookahead harness the docstring alludes to.

from tests.lookahead_check import verify_no_lookahead


class TestBuildLstmFeaturesLookahead:
    def test_aroon_oscillator_feature(self, sine_wave_data):
        engine = ForecastingEngine()

        def calc(df, t):
            sliced = df.iloc[:t + 1]
            features = engine.build_lstm_features(sliced)
            if features.empty:
                return float("nan")
            return features["Aroon_Oscillator"].iloc[-1]

        assert verify_no_lookahead(calc, sine_wave_data, t=100)

    def test_coppock_curve_feature(self, sine_wave_data):
        engine = ForecastingEngine()

        def calc(df, t):
            sliced = df.iloc[:t + 1]
            features = engine.build_lstm_features(sliced)
            if features.empty:
                return float("nan")
            return features["Coppock_Curve"].iloc[-1]

        assert verify_no_lookahead(calc, sine_wave_data, t=100)

    def test_chandelier_long_feature(self, sine_wave_data):
        engine = ForecastingEngine()

        def calc(df, t):
            sliced = df.iloc[:t + 1]
            features = engine.build_lstm_features(sliced)
            if features.empty:
                return float("nan")
            return features["Chandelier_Long"].iloc[-1]

        assert verify_no_lookahead(calc, sine_wave_data, t=100)

    def test_volatility_20_annual_feature(self, sine_wave_data):
        """The 20-day rolling-std volatility feature is the most likely spot
        for an accidental centered window (pandas .rolling() defaults to a
        trailing window, but a typo'd `center=True` would silently leak)."""
        engine = ForecastingEngine()

        def calc(df, t):
            sliced = df.iloc[:t + 1]
            features = engine.build_lstm_features(sliced)
            if features.empty:
                return float("nan")
            return features["Volatility_20_Annual"].iloc[-1]

        assert verify_no_lookahead(calc, sine_wave_data, t=100)


# =============================================================================
# make_direct_multistep_windows() -- deterministic index-alignment proof
# =============================================================================
# This static method takes plain numpy arrays (no time index), so the
# perturb-after-t harness doesn't apply directly. Instead, this uses
# index-valued synthetic arrays (scaled_X[i] == i, scaled_close[i] == i) so
# every window's exact row range and every label's exact source index can be
# asserted precisely -- a stronger, more direct proof than a perturbation
# test would give for pure index arithmetic.

class TestMakeDirectMultistepWindowsIndexing:
    def test_windows_never_include_rows_at_or_after_their_own_label(self):
        lookback = 5
        horizons = [1, 3, 5]
        n_features = 2
        n_rows = 30

        # scaled_X[i, :] == i (broadcast across both feature columns);
        # scaled_close[i, 0] == i. Content IS the row index, so any leaked
        # future row is immediately visible in the returned values.
        scaled_X = np.tile(np.arange(n_rows).reshape(-1, 1), (1, n_features)).astype(float)
        scaled_close = np.arange(n_rows).reshape(-1, 1).astype(float)

        X_seq, Y_seq = ForecastingEngine.make_direct_multistep_windows(
            scaled_X, scaled_close, lookback=lookback, horizons=horizons
        )

        max_h = max(horizons)
        expected_n_samples = n_rows - lookback - max_h + 1
        assert X_seq.shape == (expected_n_samples, lookback, n_features)
        assert Y_seq.shape == (expected_n_samples, len(horizons))

        for k in range(expected_n_samples):
            end = lookback + k
            last = end - 1
            # Window k's rows must be exactly [end-lookback, end) -- every
            # row strictly BEFORE the window's own "last" row, never at or
            # after any of this sample's label indices (last+h for h>=1).
            window_rows = X_seq[k, :, 0]
            assert list(window_rows) == list(range(end - lookback, end))
            assert window_rows.max() == last
            # Labels are exactly close[last+h] for each horizon -- strictly
            # AFTER the window's last row, confirming direction of the
            # prediction target relative to the window (not leaked INTO it).
            expected_labels = [last + h for h in horizons]
            assert list(Y_seq[k]) == expected_labels
            for label_idx in expected_labels:
                assert label_idx > last, (
                    "A label index fell at or before the window's own last "
                    "row -- this would mean the window could see its own "
                    "label's timestamp, a genuine lookahead bug."
                )

    def test_perturbing_rows_beyond_a_windows_reach_never_changes_that_window(self):
        """Direct perturbation-style proof: two windows/labels sharing the
        same early samples must be byte-identical whether or not far-future
        rows exist at all."""
        lookback = 4
        horizons = [2]
        n_features = 1

        long_X = np.arange(40).reshape(-1, 1).astype(float)
        long_close = np.arange(40).reshape(-1, 1).astype(float)
        short_X = long_X[:20].copy()
        short_close = long_close[:20].copy()

        X_long, Y_long = ForecastingEngine.make_direct_multistep_windows(
            long_X, long_close, lookback=lookback, horizons=horizons
        )
        X_short, Y_short = ForecastingEngine.make_direct_multistep_windows(
            short_X, short_close, lookback=lookback, horizons=horizons
        )

        # Every window/label pair computable from the short array must be
        # identical in the long array -- truncating (or extending) the
        # series far in the future must never retroactively change an
        # earlier window.
        n_shared = X_short.shape[0]
        assert n_shared > 0
        np.testing.assert_array_equal(X_long[:n_shared], X_short)
        np.testing.assert_array_equal(Y_long[:n_shared], Y_short)


# =============================================================================
# Live-sized history, scaler range and walk-forward inference convention
# (2026-11-19 review findings 1, 6, 7)
# =============================================================================

def _trending_history(n_rows: int, seed: int = 7) -> pd.DataFrame:
    """A rising random-walk series whose last close is its all-time high --
    the AAPL-in-November shape where the old reserve-the-tail scaler topped
    out far below the last close."""
    rng = np.random.default_rng(seed)
    close = 100.0 * np.exp(np.cumsum(0.002 + 0.01 * rng.standard_normal(n_rows)))
    close[-1] = close.max() * 1.01
    dates = pd.date_range(end="2026-11-18", periods=n_rows, freq="B")
    return pd.DataFrame({
        "Open": close * 0.999,
        "High": close * 1.005,
        "Low": close * 0.995,
        "Close": close,
        "Volume": [1_000_000.0] * n_rows,
    }, index=dates)


class TestLiveSizedHistory:
    def test_min_required_is_honest_labeled_window_floor(self):
        engine = ForecastingEngine()
        assert engine.LSTM_LOOKBACK + 90 - 1 + engine.LSTM_MIN_TRAINING_WINDOWS == 209

    def test_256_feature_rows_now_train(self):
        """~277 daemon bars -> ~256 feature rows used to be skipped by the
        310-row gate for every symbol. It must now train and emit real
        (non-NaN) forecasts."""
        engine = ForecastingEngine()
        history = _trending_history(277)
        n_feat = len(engine.build_lstm_features(history))
        assert 209 <= n_feat <= 260, n_feat

        fit_mock = forecasting_engine.Sequential.return_value.fit
        fit_mock.reset_mock()
        forecasts = engine.run_cnn_lstm_forecast(history, horizons=(10, 30, 60, 90))
        assert fit_mock.called, "model never trained on a ~256-row history"
        assert all(np.isfinite(v) for v in forecasts.values()), forecasts

    def test_below_floor_skips_with_info_log(self, caplog):
        import logging
        engine = ForecastingEngine()
        history = _trending_history(200)  # < 209 feature rows after warm-up
        with caplog.at_level(logging.INFO, logger=forecasting_engine.logger.name):
            forecasts = engine.run_cnn_lstm_forecast(
                history, horizons=(10, 30, 60, 90), ticker="TEST"
            )
        assert all(np.isnan(v) for v in forecasts.values())
        msgs = [r for r in caplog.records if "insufficient history" in r.getMessage()]
        assert msgs and msgs[0].levelno >= logging.INFO
        assert "TEST" in msgs[0].getMessage()

    def test_scaler_range_covers_latest_close(self):
        """scaler_y must be fit on data that includes the last close, so its
        max is >= the latest price and the model can forecast at today's
        level instead of being pinned to an old range."""
        engine = ForecastingEngine()
        history = _trending_history(277)
        df_features = engine.build_lstm_features(history)
        last_close = float(df_features["Close"].iloc[-1])

        fitted = []
        original_fit = MinMaxScaler.fit

        def spy_fit(self, X, y=None):
            fitted.append(np.asarray(X))
            return original_fit(self, X, y)

        with patch.object(MinMaxScaler, "fit", autospec=True, side_effect=spy_fit):
            engine.run_cnn_lstm_forecast(history, horizons=(10, 30, 60, 90))

        close_fits = [a for a in fitted if a.ndim == 2 and a.shape[1] == 1]
        assert close_fits, "scaler_y was never fit"
        assert close_fits[-1].max() >= last_close
        assert close_fits[-1][-1, 0] == last_close

    def test_training_targets_include_the_newest_labelable_close(self):
        """The last training window's longest-horizon target is the last row:
        only the final max_h rows are withheld, and only as window ENDS."""
        engine = ForecastingEngine()
        history = _trending_history(277)
        captured = {}
        orig = ForecastingEngine.make_direct_multistep_windows

        def spy(scaled_X, scaled_close, lookback, horizons):
            captured["n_rows"] = len(scaled_X)
            X, Y = orig(scaled_X, scaled_close, lookback, horizons)
            captured["Y_last"] = Y[-1]
            captured["close_last"] = scaled_close[-1, 0]
            return X, Y

        with patch.object(ForecastingEngine, "make_direct_multistep_windows", staticmethod(spy)):
            engine.run_cnn_lstm_forecast(history, horizons=(10, 30, 60, 90))
        assert captured["n_rows"] == len(engine.build_lstm_features(history))
        assert captured["Y_last"][-1] == captured["close_last"]

    def test_perturbing_rows_after_origin_never_changes_the_forecast(self):
        """Lookahead check at the forecast level: a forecast made at origin k
        sees only rows before k. Mutating every row from k on (in a longer
        frame) must leave the training inputs, inference window and output
        bit-identical."""
        engine = ForecastingEngine()
        base = _trending_history(320)
        origin = 280
        perturbed = base.copy()
        for col in ("Open", "High", "Low", "Close"):
            perturbed.iloc[origin:, perturbed.columns.get_loc(col)] *= 3.0

        def run(df):
            seq = forecasting_engine.Sequential.return_value
            seq.fit.reset_mock()
            seq.predict.reset_mock()
            out = engine.run_cnn_lstm_forecast(df.iloc[:origin], horizons=(10, 30, 60, 90))
            fit_args, fit_kwargs = seq.fit.call_args
            pred_window = seq.predict.call_args[0][0]
            return out, fit_args, fit_kwargs, pred_window

        out_a, fa, fka, wa = run(base)
        out_b, fb, fkb, wb = run(perturbed)
        assert out_a == out_b
        np.testing.assert_array_equal(fa[0], fb[0])
        np.testing.assert_array_equal(fa[1], fb[1])
        # At this size (~111 windows) a purged split is impossible, so both
        # runs train on every window with no validation data at all.
        assert "validation_data" not in fka and "validation_data" not in fkb
        assert fka == fkb
        np.testing.assert_array_equal(wa, wb)


class TestWalkforwardInferenceConvention:
    def test_inference_window_matches_training_window_convention(self):
        """The inference window for origin E must be scaled exactly like the
        training window that ends at E (expanding min/max through its own last
        row), and inverse-mapping a training target with the inference
        (lo_y, denom_y) must recover that target's real close."""
        engine = ForecastingEngine()
        history = _trending_history(277)
        df_features = engine.build_lstm_features(history)
        cols = engine.LSTM_FEATURE_COLS
        lookback = engine.LSTM_LOOKBACK
        horizons = [10, 30, 60, 90]

        X_seq, Y_seq = ForecastingEngine.fit_scalers_walkforward_windows(
            df_features, cols, lookback, horizons, 0
        )
        # The last training window's last input row is len - max_h - 1.
        last = len(df_features) - max(horizons) - 1
        window, lo_y, denom_y = ForecastingEngine.walkforward_inference_scaling(
            df_features.iloc[:last + 1], cols, lookback
        )
        np.testing.assert_allclose(window[0], X_seq[-1])
        closes = df_features["Close"].values
        recovered = lo_y + Y_seq[-1] * denom_y
        np.testing.assert_allclose(recovered, [closes[last + h] for h in horizons])

    def test_walkforward_run_uses_matching_inference_and_inverse(self, monkeypatch):
        from settings import settings as live_settings
        monkeypatch.setattr(
            live_settings, "FORECAST_CNN_LSTM_WALKFORWARD_SCALING", True, raising=False
        )
        engine = ForecastingEngine()
        history = _trending_history(277)
        df_features = engine.build_lstm_features(history)
        expected_window, lo_y, denom_y = ForecastingEngine.walkforward_inference_scaling(
            df_features, engine.LSTM_FEATURE_COLS, engine.LSTM_LOOKBACK
        )
        seq = forecasting_engine.Sequential.return_value
        seq.predict.reset_mock()
        out = engine.run_cnn_lstm_forecast(history, horizons=(10, 30, 60, 90))
        np.testing.assert_allclose(seq.predict.call_args[0][0], expected_window)
        # The module-level mock predict returns 0.5 for every horizon.
        for v in out.values():
            assert v == pytest.approx(lo_y + 0.5 * denom_y)

    def test_walkforward_inference_ignores_rows_after_origin(self):
        engine = ForecastingEngine()
        base = engine.build_lstm_features(_trending_history(300))
        origin = 250
        pert = base.copy()
        pert.iloc[origin:] = pert.iloc[origin:] * 5.0
        a = ForecastingEngine.walkforward_inference_scaling(
            base.iloc[:origin], engine.LSTM_FEATURE_COLS, engine.LSTM_LOOKBACK)
        b = ForecastingEngine.walkforward_inference_scaling(
            pert.iloc[:origin], engine.LSTM_FEATURE_COLS, engine.LSTM_LOOKBACK)
        np.testing.assert_array_equal(a[0], b[0])
        assert a[1:] == b[1:]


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
        monkeypatch.setattr(forecasting_engine, "TENSORFLOW_AVAILABLE", False)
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
