"""tests/test_cnn_lstm_model_cache.py
====================================
The CNN-LSTM worker keeps loaded inference models between calls
(docs/known_issues/cnn_lstm_inference_model_cache_2026_12.md): ``load_model``
runs once per unchanged file, a changed file reloads, the LRU bound evicts,
the horizon-mismatch error contract is kept, and ``max_cached_models=0``
restores load-then-predict.

TensorFlow is faked (scoped by tests/_tensorflow_stub.py), as in
tests/test_cnn_lstm_worker.py.
"""
from __future__ import annotations

import os

import numpy as np
import pytest

import cnn_lstm_worker
from tests._tensorflow_stub import scoped_tensorflow_stub


class _FakeModel:
    """Stands in for a Keras model; counts which inference entry ran."""

    def __init__(self, weights, n_horizons=4):
        self.weights = np.asarray(weights, dtype=np.float32)
        self.output_shape = (None, n_horizons)
        self.predict_calls = 0
        self.call_calls = 0

    def predict(self, x, verbose=0):
        self.predict_calls += 1
        return self.weights[np.newaxis, :]

    def __call__(self, x, training=False):
        assert training is False
        self.call_calls += 1
        return self.weights[np.newaxis, :]


class _Loader:
    def __init__(self):
        self.calls = []
        self.models = {}

    def __call__(self, path):
        self.calls.append(path)
        if not os.path.exists(path):
            raise FileNotFoundError(path)
        model = _FakeModel([float(len(self.calls)), 2.0, 3.0, 4.0])
        self.models[path] = model
        return model


@pytest.fixture
def loader():
    ld = _Loader()
    with scoped_tensorflow_stub({}, cnn_lstm_worker, {"TENSORFLOW_AVAILABLE": True, "load_model": ld}):
        cnn_lstm_worker.clear_model_cache()
        yield ld
        cnn_lstm_worker.clear_model_cache()


def _file(tmp_path, name="a.keras", body=b"x"):
    p = tmp_path / name
    p.write_bytes(body)
    return str(p)


WINDOW = np.zeros((1, 5, 3))


def test_load_model_called_once_per_unchanged_path(loader, tmp_path):
    p = _file(tmp_path)
    first = cnn_lstm_worker.load_predict_cnn_lstm(p, WINDOW, 4)
    for _ in range(5):
        assert cnn_lstm_worker.load_predict_cnn_lstm(p, WINDOW, 4) == first
    assert loader.calls == [p]
    assert loader.models[p].call_calls == 6


def test_changed_mtime_reloads(loader, tmp_path):
    p = _file(tmp_path)
    first = cnn_lstm_worker.load_predict_cnn_lstm(p, WINDOW, 4)
    st = os.stat(p)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    second = cnn_lstm_worker.load_predict_cnn_lstm(p, WINDOW, 4)
    assert len(loader.calls) == 2
    assert second != first  # the reloaded model's weights are served


def test_changed_size_reloads(loader, tmp_path):
    p = _file(tmp_path)
    cnn_lstm_worker.load_predict_cnn_lstm(p, WINDOW, 4)
    st = os.stat(p)
    with open(p, "wb") as f:
        f.write(b"longer body")
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))  # same mtime, new size
    cnn_lstm_worker.load_predict_cnn_lstm(p, WINDOW, 4)
    assert len(loader.calls) == 2


def test_pred_scaled_identical_to_predict_path(loader, tmp_path):
    p = _file(tmp_path)
    cached = cnn_lstm_worker.load_predict_cnn_lstm(p, WINDOW, 4)
    assert cached["pred_scaled"] == [1.0, 2.0, 3.0, 4.0]
    model = loader.models[p]
    assert cached["pred_scaled"] == [float(v) for v in model.predict(WINDOW)[0]]


def test_horizon_mismatch_still_raises_cached_and_fresh(loader, tmp_path):
    p = _file(tmp_path)
    with pytest.raises(ValueError, match="horizon count mismatch"):
        cnn_lstm_worker.load_predict_cnn_lstm(p, WINDOW, 3)
    assert cnn_lstm_worker.load_predict_cnn_lstm(p, WINDOW, 4)["pred_scaled"]
    with pytest.raises(ValueError, match="horizon count mismatch"):
        cnn_lstm_worker.load_predict_cnn_lstm(p, WINDOW, 3)


def test_missing_file_raises_and_is_not_cached(loader, tmp_path):
    p = str(tmp_path / "gone.keras")
    with pytest.raises(FileNotFoundError):
        cnn_lstm_worker.load_predict_cnn_lstm(p, WINDOW, 4)
    assert p not in cnn_lstm_worker._MODEL_CACHE


def test_lru_bound_evicts_least_recently_used(loader, tmp_path):
    a, b, c = (_file(tmp_path, n) for n in ("a.keras", "b.keras", "c.keras"))

    def run(p):
        return cnn_lstm_worker.load_predict_cnn_lstm(p, WINDOW, 4, 2)

    run(a)
    run(b)
    run(a)  # a is now most recent
    run(c)  # evicts b
    assert list(cnn_lstm_worker._MODEL_CACHE) == [a, c]
    n = len(loader.calls)
    run(a)
    assert len(loader.calls) == n  # still cached
    run(b)
    assert len(loader.calls) == n + 1  # was evicted, reloaded


def test_zero_bound_disables_cache(loader, tmp_path):
    p = _file(tmp_path)
    for _ in range(3):
        cnn_lstm_worker.load_predict_cnn_lstm(p, WINDOW, 4, 0)
    assert len(loader.calls) == 3
    assert not cnn_lstm_worker._MODEL_CACHE
    assert all(m.call_calls == 0 for m in loader.models.values())


def test_engine_reads_cache_bound_from_settings(monkeypatch):
    import settings as settings_mod
    from forecasting_engine import ForecastingEngine

    assert settings_mod.settings.CNN_LSTM_MODEL_CACHE_MAX_MODELS == 320
    assert ForecastingEngine._cnn_lstm_model_cache_max() == 320
    monkeypatch.setattr(settings_mod.settings, "CNN_LSTM_MODEL_CACHE_MAX_MODELS", 0)
    assert ForecastingEngine._cnn_lstm_model_cache_max() == 0
