from __future__ import annotations
import sys
import types
from unittest.mock import MagicMock, patch
import numpy as np
import pytest

import importlib.machinery

mock_tf = types.ModuleType('tensorflow')
mock_models = types.ModuleType('tensorflow.keras.models')
mock_layers = types.ModuleType('tensorflow.keras.layers')
mock_callbacks = types.ModuleType('tensorflow.keras.callbacks')

mock_tf.keras = types.ModuleType('keras')
for _m in (mock_tf, mock_tf.keras, mock_models, mock_layers, mock_callbacks):
    _m.__spec__ = importlib.machinery.ModuleSpec(_m.__name__, None)
mock_tf.keras.models = mock_models
mock_tf.keras.layers = mock_layers
mock_tf.keras.callbacks = mock_callbacks

mock_sequential = MagicMock()
mock_model = MagicMock()
mock_models.Sequential = mock_sequential
mock_models.Model = mock_model
mock_models.load_model = MagicMock()

mock_layers.Conv1D = MagicMock()
mock_layers.LSTM = MagicMock()
mock_layers.Dense = MagicMock()
mock_layers.MaxPooling1D = MagicMock()

mha_instance = MagicMock()
mha_instance.return_value = (MagicMock(), MagicMock())
mock_layers.MultiHeadAttention = MagicMock(return_value=mha_instance)

mock_layers.GlobalAveragePooling1D = MagicMock()
mock_layers.LayerNormalization = MagicMock()
mock_layers.Input = MagicMock()

mock_callbacks.EarlyStopping = MagicMock()
mock_tf.random = MagicMock()

_TF_STUBS = {
    'tensorflow': mock_tf,
    'tensorflow.keras': mock_tf.keras,
    'tensorflow.keras.models': mock_models,
    'tensorflow.keras.layers': mock_layers,
    'tensorflow.keras.callbacks': mock_callbacks,
}

# Imported as-is (no stub yet), so its import-time state is the real
# environment's; the fixture below swaps this file's mocks in for its own tests.
import cnn_lstm_worker

from tests._tensorflow_stub import scoped_tensorflow_stub

# cnn_lstm_worker binds these names from its own top-level `from tensorflow...`
# imports, once, at its first import, so they are bound directly. This file's
# MultiHeadAttention differs from tests/test_cnn_lstm_worker.py's bare
# MagicMock: it returns a real 2-tuple via mha_instance.
_WORKER_BINDINGS = {
    "TENSORFLOW_AVAILABLE": True,
    "tf": mock_tf,
    "Sequential": mock_models.Sequential,
    "Model": mock_models.Model,
    "load_model": mock_models.load_model,
    "Conv1D": mock_layers.Conv1D,
    "LSTM": mock_layers.LSTM,
    "Dense": mock_layers.Dense,
    "MaxPooling1D": mock_layers.MaxPooling1D,
    "MultiHeadAttention": mock_layers.MultiHeadAttention,
    "GlobalAveragePooling1D": mock_layers.GlobalAveragePooling1D,
    "Input": mock_layers.Input,
    "LayerNormalization": mock_layers.LayerNormalization,
    "EarlyStopping": mock_callbacks.EarlyStopping,
}


@pytest.fixture(scope="module", autouse=True)
def _tensorflow_stub_for_this_module():
    """The fake TensorFlow, for this module's tests only
    (docs/known_issues/tensorflow_test_stub_leak_2026_11.md). Module-level
    writes leaked it into every later module, and the two cnn_lstm_worker test
    files raced for the shared module's names: whichever collected last won
    for both. Each now applies its own mocks for its own tests."""
    with scoped_tensorflow_stub(_TF_STUBS, cnn_lstm_worker, _WORKER_BINDINGS):
        yield


class TestFitPredictLstmAttention:
    @pytest.fixture(autouse=True)
    def reset_mocks(self):
        mock_model.reset_mock()
        mock_model.return_value.fit.reset_mock()
        mock_model.return_value.predict.reset_mock()
        mock_model.return_value.get_weights.reset_mock()
        mock_layers.Input.reset_mock()
        mock_layers.LSTM.reset_mock()
        mock_layers.MultiHeadAttention.reset_mock()
        mock_layers.GlobalAveragePooling1D.reset_mock()
        mock_layers.Dense.reset_mock()
        
    def _seq(self, n_samples=40, seq_len=10, n_features=15):
        X_seq = np.random.rand(n_samples, seq_len, n_features)
        Y_seq = np.random.rand(n_samples)
        predict_X_seq = np.random.rand(5, seq_len, n_features)
        return X_seq, Y_seq, predict_X_seq

    def test_fit_mode_trains_and_returns_weights(self):
        X_seq, Y_seq, predict_X_seq = self._seq()
        mock_model.return_value.predict.return_value = (np.array([[0.1], [0.2], [0.3], [0.4], [0.5]]), np.ones((5, 2, 10, 10)))
        mock_model.return_value.get_weights.return_value = [np.array([1.0]), np.array([2.0])]

        result = cnn_lstm_worker.fit_predict_lstm_attention(X_seq, Y_seq, predict_X_seq, hidden_dim=8, num_heads=2)

        assert result["predictions"] == pytest.approx([0.1, 0.2, 0.3, 0.4, 0.5])
        assert result["weights"] == [[1.0], [2.0]]
        assert "attention_weights" in result
        mock_model.return_value.fit.assert_called_once()
        mock_model.return_value.set_weights.assert_not_called()

    def test_fit_mode_requires_y_seq(self):
        X_seq, _, predict_X_seq = self._seq()
        with pytest.raises(ValueError, match="Y_seq"):
            cnn_lstm_worker.fit_predict_lstm_attention(X_seq, None, predict_X_seq, hidden_dim=8, num_heads=2)

    def test_inference_only_mode_skips_training(self):
        _, _, predict_X_seq = self._seq()
        stored_weights = [[1.0], [2.0]]
        mock_model.return_value.predict.return_value = (np.zeros((5, 1)), np.ones((5, 2, 10, 10)))
        mock_model.return_value.get_weights.return_value = [np.array([1.0]), np.array([2.0])]

        result = cnn_lstm_worker.fit_predict_lstm_attention(
            np.empty((0,10,15)), None, predict_X_seq, hidden_dim=8, num_heads=2, weights=stored_weights
        )

        mock_model.return_value.fit.assert_not_called()
        mock_model.return_value.set_weights.assert_called_once()
        set_call_args = mock_model.return_value.set_weights.call_args[0][0]
        assert [w.tolist() for w in set_call_args] == stored_weights
        assert result["weights"] == stored_weights

    def test_architecture_matches_shape(self):
        X_seq, Y_seq, predict_X_seq = self._seq(seq_len=15, n_features=15)
        # Set explicitly: reset_mock() keeps return_value, so without this the
        # test only passed when an earlier test had set predict's 2-tuple.
        mock_model.return_value.predict.return_value = (np.zeros((5, 1)), np.ones((5, 4, 15, 15)))
        mock_model.return_value.get_weights.return_value = []
        cnn_lstm_worker.fit_predict_lstm_attention(X_seq, Y_seq, predict_X_seq, hidden_dim=12, num_heads=4)

        input_call = mock_layers.Input.call_args
        assert input_call.kwargs["shape"] == (15, 15)
        lstm_call = mock_layers.LSTM.call_args
        assert lstm_call.kwargs["units"] == 12
        assert lstm_call.kwargs["return_sequences"] is True
        attention_call = mock_layers.MultiHeadAttention.call_args
        assert attention_call.kwargs["num_heads"] == 4
        assert attention_call.kwargs["key_dim"] == 12
        dense_call = mock_layers.Dense.call_args
        assert dense_call.kwargs["units"] == 1

class TestLoadPredictLstmAttention:
    @pytest.fixture(autouse=True)
    def reset_mocks(self):
        # The mocks themselves are bound by the module-scoped
        # _tensorflow_stub_for_this_module; this only clears call state.
        mock_models.load_model.reset_mock()

    def test_returns_pred_scaled_from_loaded_model(self):
        fake_model = MagicMock()
        # A real multi-output Functional model (predictions + attention_scores,
        # predictions at output index 0) reports `.output_shape` as a LIST of
        # per-output shape tuples, not a single tuple -- this must be a list
        # of two tuples to actually exercise the real failure mode this test
        # covers (see cnn_lstm_worker.load_predict_lstm_attention).
        fake_model.output_shape = [(None, 1), (None, 2, 10, 10)]
        fake_model.predict.return_value = np.array([[1.0, 2.0, 3.0, 4.0]])
        mock_models.load_model.return_value = fake_model

        last_window = np.random.rand(1, 10, 15)
        result = cnn_lstm_worker.load_predict_lstm_attention("some/path.keras", last_window, num_horizons=1)

        assert result["pred_scaled"] == pytest.approx([1.0, 2.0, 3.0, 4.0])
        mock_models.load_model.assert_called_once_with("some/path.keras")

    def test_raises_on_horizon_count_mismatch(self):
        fake_model = MagicMock()
        fake_model.output_shape = [(None, 1), (None, 2, 10, 10)]
        mock_models.load_model.return_value = fake_model

        last_window = np.random.rand(1, 10, 15)
        with pytest.raises(ValueError, match="horizon count mismatch"):
            cnn_lstm_worker.load_predict_lstm_attention("some/path.keras", last_window, num_horizons=4)
