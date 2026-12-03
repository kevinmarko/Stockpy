# CNN-LSTM model cache: walkthrough

`cnn_lstm_worker.py::load_predict_cnn_lstm(path, window, n_horizons, max_cached_models=320)` now serves
loaded models from `_MODEL_CACHE` (LRU, lock-guarded) when the file's `(mtime_ns, size)` is unchanged and
infers with `model(window, training=False)`. `max_cached_models <= 0`, or a path that cannot be stat'ed,
uses the original `load_model` + `predict`. `forecasting_engine.py` passes
`settings.CNN_LSTM_MODEL_CACHE_MAX_MODELS` as the fourth job argument. The pilots settings editor was
deliberately not extended (its index sizes are pinned). Verified against real TensorFlow 2.22 in a scratch
venv: 50/50 identical outputs vs the old path with float64 windows.
