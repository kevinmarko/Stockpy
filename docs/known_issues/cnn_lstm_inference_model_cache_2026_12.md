# CNN-LSTM cached-model inference reloaded every model every cycle (2026-12-03)

> **Archived context (2026-12).** The CNN-LSTM forecaster this write-up is about was archived: `generate_forecast` stopped calling it (PR A) and its code moved to `legacy/` (PR B: `legacy/forecasting/cnn_lstm_forecaster.py`, `legacy/cnn_lstm_worker.py`, `legacy/cnn_lstm_process_pool.py`). The settings, files and tests named below that no longer exist are listed in `legacy/README.md` ("CNN-LSTM forecaster archive"). Kept for the history of why it was archived and how the TensorFlow problems were handled.


**Status: fixed on branch `cnn-lstm-model-cache`.**

## Symptom
Operator log, 2026-12-03: the forecasting step took ~123-190 s per hourly cycle and the phase
telemetry attributed ~620 of 676 worker-seconds (~75-80 s wall) to CNN-LSTM, with
`FORECAST_MODEL_PERSISTENCE_ENABLED=true`, `FORECAST_MODEL_RETRAIN_DAYS=10`,
`CNN_LSTM_PROCESS_POOL_WORKERS=1` and ~260 symbols.

## Root cause
`cnn_lstm_worker.py::load_predict_cnn_lstm` ran `load_model(path)` then `model.predict(...)` on a
~135 KB file for each symbol every cycle, though the file only changes at a refit (every 10 days).
The worker process is persistent (`cnn_lstm_process_pool.py`: `subprocess.Popen`, module-level pool,
no recycling; replaced only after `BrokenWorkerPool`/`TimeoutError`), so nothing was reused.

## Measurements (container, Linux x86, TensorFlow 2.22, Conv1D32-MaxPool-LSTM30-Dense; the Mac is arm64, so absolute times are indicative)
| Operation | Time |
|---|---|
| `load_model` | ~41 ms |
| `model.predict(x, verbose=0)` | ~39 ms |
| `model(x, training=False)` | ~21 ms |
| reused `tf.function` | ~0.9 ms |
| load + predict (old per-call cost) | ~170-183 ms |
| cached model + `model(x)` (new) | ~21 ms |

Bit-exactness: `model(x, training=False)` equalled `predict` with `np.array_equal` for 250/250 trials (50
models, float32), and the worker function matched 50/50 with float64 input (as production passes).
The `tf.function` was also exact but is not used.

Memory (RSS delta over 50 models, extrapolated to 260): loaded models ~296 MB; loaded and called
~306 MB; with a per-model `tf.function` ~739 MB (rejected, over the 400 MB budget).

## Fix
In-worker LRU of loaded models, `CNN_LSTM_MODEL_CACHE_MAX_MODELS` (default 320, ships on, 0 disables and
restores load-then-predict). Entries are keyed by path and valid only while the file's
`(mtime_ns, size)` is unchanged, so a refit reloads. Inference uses `model(x, training=False)`.
A file that cannot be stat'ed takes the uncached path and raises as before; a horizon mismatch raises on
every call, cached or not. The bound must exceed the tracked universe: a cyclic scan over more symbols
than the bound misses every time.

Expected saving: ~150-160 ms per symbol after each model's first load, ~40 s per cycle at 260 symbols on
this hardware, up to the whole ~75 s wall on the Mac if the ratio holds. Cost: ~1.2 MB worker RSS per
cached model (~380 MB at the cap of 320).

The cache is empty after a worker restart (timeout or crash) and refills during the next cycle.

## Tests
`tests/test_cnn_lstm_model_cache.py`.
