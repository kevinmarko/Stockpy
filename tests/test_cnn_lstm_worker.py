"""
tests/test_cnn_lstm_worker.py
==============================
Unit tests for cnn_lstm_worker.py -- the standalone module isolated CNN-LSTM
fit/predict runs in when settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED is
True (see docs/known_issues/cnn_lstm_tf_deadlock.md, issue #381).

Mocks TensorFlow the same way tests/test_forecasting_lookahead.py does
(inject fake modules into sys.modules before import) since real TensorFlow
is an optional heavy dependency. These tests verify the plumbing (model
construction call shape, save/no-save branching, output extraction, error
propagation) -- NOT the real native deadlock fix, which by construction
cannot be exercised without real TensorFlow on the original macOS arm64
environment (see the module's own docstring and the known-issues doc).
"""

from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

# ---------------------------------------------------------------------------
# Mock TensorFlow before importing cnn_lstm_worker, mirroring
# tests/test_forecasting_lookahead.py's established pattern.
# ---------------------------------------------------------------------------
import importlib.machinery

mock_tf = types.ModuleType('tensorflow')
mock_keras = types.ModuleType('tensorflow.keras')
mock_models = types.ModuleType('tensorflow.keras.models')
mock_layers = types.ModuleType('tensorflow.keras.layers')
mock_callbacks = types.ModuleType('tensorflow.keras.callbacks')
for _m in (mock_tf, mock_keras, mock_models, mock_layers, mock_callbacks):
    _m.__spec__ = importlib.machinery.ModuleSpec(_m.__name__, None)

mock_tf.keras = mock_keras
mock_keras.models = mock_models
mock_keras.layers = mock_layers
mock_keras.callbacks = mock_callbacks
mock_tf.random = MagicMock()  # tf.random.set_seed(...) -- CNN-LSTM reproducibility seed

mock_sequential = MagicMock()
mock_sequential.return_value.predict.return_value = np.ones((1, 4)) * 0.5
mock_models.Sequential = mock_sequential
mock_models.load_model = MagicMock()

mock_layers.Conv1D = MagicMock()
mock_layers.LSTM = MagicMock()
mock_layers.Dense = MagicMock()
mock_layers.MaxPooling1D = MagicMock()
# LSTM-Attention (google-trends-lstm-attention feature) needs these four in
# addition to the plain CNN-LSTM path's four above -- cnn_lstm_worker.py's
# own top-level `from tensorflow.keras.layers import Conv1D, LSTM, Dense,
# MaxPooling1D, MultiHeadAttention, GlobalAveragePooling1D, Input,
# LayerNormalization` is ONE statement; a mock module missing any of these
# four makes that whole import raise ImportError partway through (after the
# first four bind, before these four do), which the module's own
# `except ImportError: TENSORFLOW_AVAILABLE = False` swallows silently --
# and this file's own cnn_lstm_worker.TENSORFLOW_AVAILABLE = True override a
# few lines below then forces the guard past that, leaving Input/
# MultiHeadAttention/GlobalAveragePooling1D/LayerNormalization permanently
# unbound in cnn_lstm_worker's namespace for the rest of this worker
# process -- reproduced directly: any OTHER test module (e.g.
# tests/test_lstm_attention_worker.py) that runs afterward in the same
# process hits `NameError: name 'Input' is not defined` the moment it calls
# fit_predict_lstm_attention, even though its own mocking is unrelated and
# correct on its own.
mock_layers.MultiHeadAttention = MagicMock()
mock_layers.GlobalAveragePooling1D = MagicMock()
mock_layers.Input = MagicMock()
mock_layers.LayerNormalization = MagicMock()
mock_callbacks.EarlyStopping = MagicMock()

sys.modules['tensorflow'] = mock_tf
sys.modules['tensorflow.keras'] = mock_keras
sys.modules['tensorflow.keras.models'] = mock_models
sys.modules['tensorflow.keras.layers'] = mock_layers
sys.modules['tensorflow.keras.callbacks'] = mock_callbacks

import cnn_lstm_worker  # noqa: E402


def _rebind_mocks_onto_cnn_lstm_worker() -> None:
    """Bind this file's mocks directly onto the cnn_lstm_worker module,
    mirroring test_forecasting_lookahead.py's rationale: if some other test
    module already imported cnn_lstm_worker first, module-level names are
    whatever that first import saw, regardless of what
    sys.modules['tensorflow'] is reassigned to afterwards.

    This is called BOTH at module-collection time (below) AND from this
    file's own autouse fixture, immediately before every test -- a single
    collection-time call is not enough, because pytest collects every test
    FILE's module-level code before running any test, and
    tests/test_lstm_attention_worker.py does this identical direct-rebind
    (by necessity, for the same reason) for its own, differently-configured
    mocks. Whichever file's module-level code runs LAST at collection time
    wins the shared cnn_lstm_worker module's state for every test that
    follows -- reproduced directly: without this fixture-time re-assertion,
    each file's own tests only pass when that file happens to collect after
    the other one. Re-applying in the fixture makes both files' tests pass
    regardless of collection order.
    """
    cnn_lstm_worker.TENSORFLOW_AVAILABLE = True
    cnn_lstm_worker.tf = mock_tf
    cnn_lstm_worker.Sequential = mock_models.Sequential
    cnn_lstm_worker.load_model = mock_models.load_model
    cnn_lstm_worker.Conv1D = mock_layers.Conv1D
    cnn_lstm_worker.LSTM = mock_layers.LSTM
    cnn_lstm_worker.Dense = mock_layers.Dense
    cnn_lstm_worker.MaxPooling1D = mock_layers.MaxPooling1D
    cnn_lstm_worker.MultiHeadAttention = mock_layers.MultiHeadAttention
    cnn_lstm_worker.GlobalAveragePooling1D = mock_layers.GlobalAveragePooling1D
    cnn_lstm_worker.Input = mock_layers.Input
    cnn_lstm_worker.LayerNormalization = mock_layers.LayerNormalization
    cnn_lstm_worker.EarlyStopping = mock_callbacks.EarlyStopping


_rebind_mocks_onto_cnn_lstm_worker()


@pytest.fixture(autouse=True)
def _reset_mock_call_state():
    _rebind_mocks_onto_cnn_lstm_worker()
    mock_sequential.reset_mock()
    mock_sequential.return_value.predict.return_value = np.ones((1, 4)) * 0.5
    mock_models.load_model.reset_mock()
    yield


def _windows(n_samples=40, lookback=60, n_features=10, n_horizons=4):
    X_seq = np.random.rand(n_samples, lookback, n_features)
    Y_seq = np.random.rand(n_samples, n_horizons)
    last_window = np.random.rand(1, lookback, n_features)
    return X_seq, Y_seq, last_window


class TestFitPredictCnnLstm:
    def test_returns_pred_scaled_from_model_predict(self):
        X_seq, Y_seq, last_window = _windows()
        mock_sequential.return_value.predict.return_value = np.array([[0.1, 0.2, 0.3, 0.4]])

        result = cnn_lstm_worker.fit_predict_cnn_lstm(X_seq, Y_seq, last_window, num_horizons=4, max_h=30)

        assert result["pred_scaled"] == pytest.approx([0.1, 0.2, 0.3, 0.4])
        assert result["saved"] is False
        mock_sequential.return_value.fit.assert_called_once()
        mock_sequential.return_value.predict.assert_called_once()

    def test_saves_model_when_keras_save_path_given(self, tmp_path):
        X_seq, Y_seq, last_window = _windows()
        save_path = str(tmp_path / "model.keras")

        result = cnn_lstm_worker.fit_predict_cnn_lstm(
            X_seq, Y_seq, last_window, num_horizons=4, max_h=30, keras_save_path=save_path
        )

        assert result["saved"] is True
        mock_sequential.return_value.save.assert_called_once_with(save_path)

    def test_does_not_save_when_no_path_given(self):
        X_seq, Y_seq, last_window = _windows()
        result = cnn_lstm_worker.fit_predict_cnn_lstm(X_seq, Y_seq, last_window, num_horizons=4, max_h=30)
        assert result["saved"] is False
        mock_sequential.return_value.save.assert_not_called()

    def test_raises_when_tensorflow_unavailable(self, monkeypatch):
        monkeypatch.setattr(cnn_lstm_worker, "TENSORFLOW_AVAILABLE", False)
        X_seq, Y_seq, last_window = _windows()
        with pytest.raises(RuntimeError, match="tensorflow"):
            cnn_lstm_worker.fit_predict_cnn_lstm(X_seq, Y_seq, last_window, num_horizons=4, max_h=30)

    def test_fit_uses_purged_validation_data_not_validation_split(self):
        """The subprocess worker must mirror forecasting_engine.py's purged
        internal train/val split (ForecastingEngine.purged_train_val_split) --
        never Keras's own unpurged validation_split kwarg, which would leave
        the last lookback-1 overlapping training windows contaminating the
        first validation windows."""
        # 200 windows, lookback 10, max_h 30: embargo 39 leaves a real train side.
        X_seq, Y_seq, last_window = _windows(n_samples=200, lookback=10)
        result = cnn_lstm_worker.fit_predict_cnn_lstm(X_seq, Y_seq, last_window, num_horizons=4, max_h=30)

        _, fit_kwargs = mock_sequential.return_value.fit.call_args
        assert "validation_data" in fit_kwargs
        assert "validation_split" not in fit_kwargs
        X_val, Y_val = fit_kwargs["validation_data"]
        assert len(X_val) > 0 and len(Y_val) > 0
        assert fit_kwargs["epochs"] == cnn_lstm_worker.CNN_LSTM_EPOCHS
        assert mock_callbacks.EarlyStopping.call_args.kwargs["monitor"] == "val_loss"
        assert result["validated"] is True

    def test_impossible_purge_fits_without_validation_and_keeps_stdout_clean(self, capsys):
        """Live size: 107 windows, lookback 60, max_h 90 (embargo 149). The
        worker must train on every window with NO validation_data (never the
        old leaking fallback), report validated=False, and write nothing to
        stdout -- stdout is the pickle-framed reply channel, so the old
        print() there corrupted the response to the parent."""
        X_seq, Y_seq, last_window = _windows(n_samples=107, lookback=60)
        result = cnn_lstm_worker.fit_predict_cnn_lstm(X_seq, Y_seq, last_window, num_horizons=4, max_h=90)

        fit_args, fit_kwargs = mock_sequential.return_value.fit.call_args
        assert "validation_data" not in fit_kwargs
        assert "validation_split" not in fit_kwargs
        np.testing.assert_array_equal(fit_args[0], X_seq)
        np.testing.assert_array_equal(fit_args[1], Y_seq)
        assert fit_kwargs["epochs"] == cnn_lstm_worker.CNN_LSTM_NO_VAL_EPOCHS
        assert fit_kwargs["batch_size"] == cnn_lstm_worker.CNN_LSTM_BATCH_SIZE
        assert mock_callbacks.EarlyStopping.call_args.kwargs["monitor"] == "loss"
        assert result["validated"] is False
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize(
        "n_samples,lookback,max_h",
        [(5, 60, 90), (107, 60, 90), (186, 60, 90), (187, 60, 90), (400, 60, 90),
         (200, 10, 30), (40, 60, 1), (100, 5, 10)],
    )
    def test_split_is_identical_to_forecasting_engine(self, n_samples, lookback, max_h):
        """Exact output parity with ForecastingEngine.purged_train_val_split
        across possible and impossible purges -- the worker duplicates that
        logic (it must never import forecasting_engine), so drift would make
        the isolated path train differently from the in-process one."""
        from forecasting_engine import ForecastingEngine
        X_seq = np.arange(n_samples, dtype=float).reshape(-1, 1, 1).repeat(lookback, axis=1)
        Y_seq = np.arange(n_samples, dtype=float).reshape(-1, 1)
        worker_out = cnn_lstm_worker._purged_train_val_split(X_seq, Y_seq, lookback, max_h)
        engine_out = ForecastingEngine.purged_train_val_split(X_seq, Y_seq, lookback, max_h)
        for w, e in zip(worker_out, engine_out):
            assert w.shape == e.shape
            np.testing.assert_array_equal(w, e)

    def test_purged_train_val_split_matches_forecasting_engine(self):
        """Pure index-arithmetic parity check against
        ForecastingEngine.purged_train_val_split (forecasting_engine.py) --
        this module deliberately duplicates that logic rather than importing
        it (see module docstring), so a drift between the two would silently
        make the subprocess-isolated path less rigorous than the in-process
        path without either test file noticing."""
        lookback = 10
        n_samples = 200
        X_seq = np.arange(n_samples).reshape(-1, 1, 1).repeat(lookback, axis=1)
        Y_seq = np.arange(n_samples).reshape(-1, 1)

        X_tr, Y_tr, X_val, Y_val = cnn_lstm_worker._purged_train_val_split(
            X_seq, Y_seq, lookback, max_h=10
        )
        assert len(X_tr) > 0 and len(X_val) > 0
        last_train_end = (len(X_tr) - 1) + lookback
        first_val_start = n_samples - len(X_val)
        assert last_train_end <= first_val_start

    def test_seeds_numpy_and_tf_before_training(self):
        """Reproducible fits: np.random.seed/tf.random.set_seed must be
        applied with CNN_LSTM_RANDOM_SEED before the model is built, on
        every call -- not just once at import time."""
        X_seq, Y_seq, last_window = _windows()
        with patch("numpy.random.seed") as mock_np_seed:
            cnn_lstm_worker.fit_predict_cnn_lstm(X_seq, Y_seq, last_window, num_horizons=4, max_h=30)
        mock_np_seed.assert_called_once_with(cnn_lstm_worker.CNN_LSTM_RANDOM_SEED)
        cnn_lstm_worker.tf.random.set_seed.assert_called_with(cnn_lstm_worker.CNN_LSTM_RANDOM_SEED)

    def test_model_architecture_matches_shape(self):
        """Conv1D input_shape and Dense width must match (time_steps,
        num_features) from X_seq and num_horizons -- a drift here would
        silently produce a differently-shaped model than the in-process
        legacy path in forecasting_engine.py."""
        X_seq, Y_seq, last_window = _windows(lookback=60, n_features=10, n_horizons=4)
        cnn_lstm_worker.fit_predict_cnn_lstm(X_seq, Y_seq, last_window, num_horizons=4, max_h=30)

        layers_arg = mock_sequential.call_args[0][0]
        conv_call = cnn_lstm_worker.Conv1D.call_args
        assert conv_call.kwargs["input_shape"] == (60, 10)
        dense_call = cnn_lstm_worker.Dense.call_args
        assert dense_call.kwargs["units"] == 4
        assert len(layers_arg) == 4


class TestLoadPredictCnnLstm:
    def test_returns_pred_scaled_from_loaded_model(self):
        fake_model = MagicMock()
        fake_model.output_shape = (None, 4)
        fake_model.predict.return_value = np.array([[1.0, 2.0, 3.0, 4.0]])
        mock_models.load_model.return_value = fake_model

        _, _, last_window = _windows()
        result = cnn_lstm_worker.load_predict_cnn_lstm("some/path.keras", last_window, num_horizons=4)

        assert result["pred_scaled"] == pytest.approx([1.0, 2.0, 3.0, 4.0])
        mock_models.load_model.assert_called_once_with("some/path.keras")

    def test_raises_on_horizon_count_mismatch(self):
        fake_model = MagicMock()
        fake_model.output_shape = (None, 3)  # trained for 3 horizons
        mock_models.load_model.return_value = fake_model

        _, _, last_window = _windows()
        with pytest.raises(ValueError, match="horizon count mismatch"):
            cnn_lstm_worker.load_predict_cnn_lstm("some/path.keras", last_window, num_horizons=4)

    def test_raises_when_tensorflow_unavailable(self, monkeypatch):
        monkeypatch.setattr(cnn_lstm_worker, "TENSORFLOW_AVAILABLE", False)
        _, _, last_window = _windows()
        with pytest.raises(RuntimeError, match="tensorflow"):
            cnn_lstm_worker.load_predict_cnn_lstm("some/path.keras", last_window, num_horizons=4)


class TestFitPredictOrInferLstm:
    """Backbone for ml.models.sf_garch_lstm.SFGarchLSTMModel -- a genuine
    single-layer many-to-one LSTM(hidden_dim) -> Dense(1) regressor, reusing
    this module's TF-import-order isolation instead of a second TF entry
    point (see fit_predict_or_infer_lstm's own docstring)."""

    def _seq(self, n_samples=40, seq_len=10, n_features=2):
        X_seq = np.random.rand(n_samples, seq_len, n_features)
        Y_seq = np.random.rand(n_samples)
        predict_X_seq = np.random.rand(5, seq_len, n_features)
        return X_seq, Y_seq, predict_X_seq

    def test_fit_mode_trains_and_returns_weights(self):
        X_seq, Y_seq, predict_X_seq = self._seq()
        mock_sequential.return_value.predict.return_value = np.array([[0.1], [0.2], [0.3], [0.4], [0.5]])
        mock_sequential.return_value.get_weights.return_value = [np.array([1.0, 2.0]), np.array([3.0])]

        result = cnn_lstm_worker.fit_predict_or_infer_lstm(X_seq, Y_seq, predict_X_seq, hidden_dim=8)

        assert result["predictions"] == pytest.approx([0.1, 0.2, 0.3, 0.4, 0.5])
        assert result["weights"] == [[1.0, 2.0], [3.0]]
        mock_sequential.return_value.fit.assert_called_once()
        mock_sequential.return_value.set_weights.assert_not_called()

    def test_fit_mode_requires_y_seq(self):
        X_seq, _, predict_X_seq = self._seq()
        with pytest.raises(ValueError, match="Y_seq"):
            cnn_lstm_worker.fit_predict_or_infer_lstm(X_seq, None, predict_X_seq, hidden_dim=8)

    def test_inference_only_mode_skips_training(self):
        _, _, predict_X_seq = self._seq()
        stored_weights = [[1.0, 2.0], [3.0]]
        mock_sequential.return_value.predict.return_value = np.zeros((5, 1))
        mock_sequential.return_value.get_weights.return_value = [np.array([1.0, 2.0]), np.array([3.0])]

        result = cnn_lstm_worker.fit_predict_or_infer_lstm(
            None, None, predict_X_seq, hidden_dim=8, weights=stored_weights
        )

        mock_sequential.return_value.fit.assert_not_called()
        mock_sequential.return_value.set_weights.assert_called_once()
        set_call_args = mock_sequential.return_value.set_weights.call_args[0][0]
        assert [w.tolist() for w in set_call_args] == stored_weights
        assert result["weights"] == [[1.0, 2.0], [3.0]]

    def test_architecture_matches_shape(self):
        X_seq, Y_seq, predict_X_seq = self._seq(seq_len=15, n_features=3)
        mock_sequential.return_value.get_weights.return_value = []
        cnn_lstm_worker.fit_predict_or_infer_lstm(X_seq, Y_seq, predict_X_seq, hidden_dim=12)

        lstm_call = cnn_lstm_worker.LSTM.call_args
        assert lstm_call.kwargs["units"] == 12
        assert lstm_call.kwargs["input_shape"] == (15, 3)
        dense_call = cnn_lstm_worker.Dense.call_args
        assert dense_call.kwargs["units"] == 1

    def test_raises_when_tensorflow_unavailable(self, monkeypatch):
        monkeypatch.setattr(cnn_lstm_worker, "TENSORFLOW_AVAILABLE", False)
        X_seq, Y_seq, predict_X_seq = self._seq()
        with pytest.raises(RuntimeError, match="tensorflow"):
            cnn_lstm_worker.fit_predict_or_infer_lstm(X_seq, Y_seq, predict_X_seq, hidden_dim=8)

    def test_seeds_numpy_and_tf_before_training(self):
        X_seq, Y_seq, predict_X_seq = self._seq()
        mock_sequential.return_value.get_weights.return_value = []
        with patch("numpy.random.seed") as mock_np_seed:
            cnn_lstm_worker.fit_predict_or_infer_lstm(X_seq, Y_seq, predict_X_seq, hidden_dim=8)
        mock_np_seed.assert_called_once_with(cnn_lstm_worker.CNN_LSTM_RANDOM_SEED)
        cnn_lstm_worker.tf.random.set_seed.assert_called_with(cnn_lstm_worker.CNN_LSTM_RANDOM_SEED)
