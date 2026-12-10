"""Standalone CNN-LSTM fit/predict worker -- runs as its own ``__main__``
process (see cnn_lstm_process_pool.py), never imported as a library module by
the isolated code path.

Import order is the original reason this module exists -- see
docs/known_issues/cnn_lstm_tf_deadlock.md's Rounds 1-7. TensorFlow and
pyarrow each ship an independently-compiled copy of the same Abseil sync
primitive; whichever library's Python-level init runs first in a given
PROCESS wins that symbol, and if pandas/pyarrow initialize first, the first
real multi-threaded TF eager op (a Conv1D/LSTM ``.fit()``, not a trivial op)
deadlocks forever. ``forecasting_engine.py``'s own import reorder
(tensorflow before pandas) only protects a process where that module is the
first thing to touch pandas -- true in an isolated test script, false in
this codebase's real entry points (main_orchestrator.py /
pipeline/production_steps.py both import pandas well before
forecasting_engine is ever reached).

Round 8 (2026-08, see docs/known_issues/cnn_lstm_tf_deadlock.md) found a
SECOND, distinct deadlock that survives even genuine process isolation:
merely running this module's TF-touching code from inside a
``multiprocessing`` (``ProcessPoolExecutor`` OR a bare ``Process``) worker
process -- whether via a separate ``initializer=`` callback, implicit
unpickling of a function reference, or an explicit lazy ``import`` inside a
task -- reliably deadlocks the next real TF op that process runs, even with
pandas/pyarrow never imported in that process at all (ruling out the
Abseil ODR collision as the cause of THIS deadlock). The one pattern that
worked reliably across every repeated trial, including the real training
shape (epochs=50, hidden_dim=32): TensorFlow imported as top-level code of
the process's own ``__main__`` script -- i.e. a genuine, separate OS process
launched via ``subprocess.Popen`` running THIS FILE directly, not
``multiprocessing``'s spawn+pickle machinery. That is why
cnn_lstm_process_pool.py launches this module with
``subprocess.Popen([sys.executable, __file__])`` and this file's own
``if __name__ == "__main__":`` block (bottom of file) is the actual
long-lived worker entry point, communicating over its own stdin/stdout via a
small pickle-framed job protocol -- not ``multiprocessing`` at all.

To keep the (still load-bearing, Round 1-7) import-order guarantee:

* This is the module's OWN first import, before anything else (including
  stdlib modules that are safe on their own merits, kept this way anyway so
  nobody has to re-derive which stdlib imports are "safe" later).
* NEVER import pandas, forecasting_engine, or the ``forecasting`` package
  here -- ``forecasting/__init__.py`` eagerly imports
  ``forecasting.forecast_tracker``, which imports pandas, so importing
  anything under that package would silently reintroduce the exact ordering
  bug this module exists to avoid. This is why this file lives at the repo
  root (flat module convention) rather than inside forecasting/.
* All inputs/outputs are plain numpy arrays and JSON-safe primitives -- no
  DataFrame ever crosses the process boundary, so unpickling an argument can
  never trigger a pandas import either.
"""

try:
    import tensorflow as tf
    from tensorflow.keras.models import Sequential, Model, load_model
    from tensorflow.keras.layers import Conv1D, LSTM, Dense, MaxPooling1D, MultiHeadAttention, GlobalAveragePooling1D, Input, LayerNormalization
    from tensorflow.keras.callbacks import EarlyStopping
    TENSORFLOW_AVAILABLE = True
except ImportError:
    TENSORFLOW_AVAILABLE = False

import logging
import os
import threading
from collections import OrderedDict

import numpy as np
from typing import Any, Dict, Optional, Tuple

_logger = logging.getLogger("CNNLSTMWorker")


def _purged_train_val_split(
    X_seq: np.ndarray,
    Y_seq: np.ndarray,
    lookback: int,
    max_h: int,
    val_fraction: float = 0.2,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Mirrors ForecastingEngine.purged_train_val_split (forecasting_engine.py)
    exactly -- pure numpy, duplicated rather than imported because this module
    must never import forecasting_engine (see module docstring). Purges the
    ``lookback - 1 + max_h`` training windows whose input or target rows reach
    into the validation span, instead of Keras's own unpurged
    validation_split=0.2.

    When the embargo leaves no training window (e.g. the live ~107-window
    refit with lookback=60, max_h=90 -> embargo 149), the purged split is
    impossible: this returns every window as training data and an EMPTY
    validation set, so the caller trains without validation (see
    ``_fit_with_purged_split``). It never falls back to an unpurged split --
    that would put windows overlapping the training targets into val_loss and
    bias EarlyStopping's epoch choice.
    """
    n_total = len(X_seq)
    n_val = max(1, int(round(n_total * val_fraction)))
    val_start = max(0, n_total - n_val)
    embargo = max(0, lookback - 1 + max_h)
    train_end = val_start - embargo
    if train_end <= 0:
        # Never print here: stdout is this worker's pickle-framed response
        # channel (see _run_worker_loop) -- a stray line corrupts the reply.
        _logger.info(
            "Purged train/val split impossible (%d windows, embargo %d); "
            "training on all windows without validation data.",
            n_total, embargo,
        )
        return X_seq, Y_seq, X_seq[:0], Y_seq[:0]
    return X_seq[:train_end], Y_seq[:train_end], X_seq[val_start:], Y_seq[val_start:]


def _fit_with_purged_split(
    model: Any,
    X_seq: np.ndarray,
    Y_seq: np.ndarray,
    lookback: int,
    max_h: int,
) -> bool:
    """Fit ``model`` on a purged train/val split; returns True when a
    validation set was used.

    With validation data: up to CNN_LSTM_EPOCHS epochs, EarlyStopping on
    val_loss (patience CNN_LSTM_PATIENCE, best weights restored) -- unchanged.
    Without (purge impossible): a fixed CNN_LSTM_NO_VAL_EPOCHS cap plus
    EarlyStopping on the TRAINING loss (stops once the fit plateaus, no
    weight restore -- restoring the lowest-training-loss epoch would only
    pick the most overfit one). Mirrored line for line by
    ForecastingEngine.run_cnn_lstm_forecast's in-process branch.
    """
    X_tr, Y_tr, X_val, Y_val = _purged_train_val_split(X_seq, Y_seq, lookback, max_h)
    if len(X_val) > 0:
        early_stop = EarlyStopping(
            monitor='val_loss', patience=CNN_LSTM_PATIENCE, restore_best_weights=True
        )
        model.fit(
            X_tr, Y_tr,
            validation_data=(X_val, Y_val),
            epochs=CNN_LSTM_EPOCHS, batch_size=CNN_LSTM_BATCH_SIZE, verbose=0,
            callbacks=[early_stop],
        )
        return True
    early_stop = EarlyStopping(
        monitor='loss', patience=CNN_LSTM_PATIENCE, restore_best_weights=False
    )
    model.fit(
        X_tr, Y_tr,
        epochs=CNN_LSTM_NO_VAL_EPOCHS, batch_size=CNN_LSTM_BATCH_SIZE, verbose=0,
        callbacks=[early_stop],
    )
    return False

# Fixed seed for reproducible CNN-LSTM weight init / dropout / validation-split
# shuffling. Re-applied at the top of every fit call (not just once at import
# time) so reproducibility holds per-ticker, per-call -- not just for whichever
# ticker happens to train first in a given worker process.
CNN_LSTM_RANDOM_SEED = 42

# Training schedule shared by this worker and ForecastingEngine's in-process
# branch (which imports these constants) so the two paths cannot drift.
CNN_LSTM_EPOCHS = 50
CNN_LSTM_BATCH_SIZE = 16
CNN_LSTM_PATIENCE = 5
# Epoch cap when no purged validation set exists. Lower than CNN_LSTM_EPOCHS
# because nothing out-of-sample guards against overfitting ~100 stride-1
# windows that share most of their rows; 20 is the training floor the
# run_cnn_lstm_forecast docstring has always promised.
CNN_LSTM_NO_VAL_EPOCHS = 20


def fit_predict_cnn_lstm(
    X_seq: np.ndarray,
    Y_seq: np.ndarray,
    last_window: np.ndarray,
    num_horizons: int,
    max_h: int,
    keras_save_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Build, compile, fit, and predict the direct multi-step CNN-LSTM model.

    Mirrors ForecastingEngine.run_cnn_lstm_forecast's architecture exactly
    (Conv1D -> MaxPooling1D -> LSTM -> Dense, Adam/MSE, trained by
    _fit_with_purged_split: 50 epochs with EarlyStopping(patience=5) on a
    purged internal train/val split, or a fixed 20-epoch cap with no
    validation data when the purge is impossible) so isolating this into a
    subprocess is
    behavior-preserving, not a second implementation to keep in sync by hand
    -- only WHERE it runs changes.

    Returns ``pred_scaled``, ``saved`` and ``validated`` (False when the fit
    ran without a validation set, so the parent can log it -- this process's
    own logging is unconfigured). Pure numpy in, JSON-safe dict out -- safe
    to submit to a
    ProcessPoolExecutor and pickle across the process boundary. Raises on
    failure; the caller (ForecastingEngine.run_cnn_lstm_forecast) already
    wraps this in a try/except that degrades to the zero-result sentinel
    (CONSTRAINT #6) -- this function does not need its own fallback.
    """
    if not TENSORFLOW_AVAILABLE:
        raise RuntimeError("tensorflow is not importable in this worker process")

    np.random.seed(CNN_LSTM_RANDOM_SEED)
    tf.random.set_seed(CNN_LSTM_RANDOM_SEED)

    _, time_steps, num_features = X_seq.shape
    model = Sequential([
        Conv1D(filters=32, kernel_size=3, activation='relu',
               input_shape=(time_steps, num_features)),
        MaxPooling1D(pool_size=2),
        LSTM(units=30, activation='tanh', return_sequences=False),
        Dense(units=num_horizons),
    ])
    model.compile(optimizer='adam', loss='mse')
    validated = _fit_with_purged_split(model, X_seq, Y_seq, time_steps, max_h)
    pred_scaled = model.predict(last_window, verbose=0)[0]

    saved = False
    if keras_save_path is not None:
        model.save(keras_save_path)
        saved = True

    return {
        "pred_scaled": [float(x) for x in pred_scaled],
        "saved": saved,
        "validated": validated,
    }


# In-worker cache of loaded inference models (docs/known_issues/
# cnn_lstm_inference_model_cache_2026_12.md). The worker process is persistent
# (cnn_lstm_process_pool.py), and a daemon cycle calls load_predict_cnn_lstm
# once per tracked symbol on the same ~135 KB file every cycle until the
# retrain window refits it, so reloading each time (~40 ms) plus the
# ``predict`` call's own per-call overhead (~40 ms) dominated the forecasting
# step. Keyed by path and validated against the file's (mtime_ns, size), so a
# refit that rewrites the file reloads it. LRU-bounded: a cyclic scan over N
# symbols misses every time once N exceeds the bound, so the default sits
# above the tracked universe (~260). Measured ~1.2 MB resident per cached model.
DEFAULT_MODEL_CACHE_MAX = 320
_MODEL_CACHE: "OrderedDict[str, Tuple[int, int, Any]]" = OrderedDict()
_MODEL_CACHE_LOCK = threading.Lock()


def _file_signature(path: str) -> Optional[Tuple[int, int]]:
    """(mtime_ns, size) of ``path``, or None when it cannot be stat'ed (the
    caller then takes the uncached load path, which raises as before)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _cached_model(keras_path: str, max_models: int) -> Tuple[Any, bool]:
    """(model, cached). Returns a cached model when the file is unchanged,
    else loads it (and caches it when the bound and the file allow)."""
    sig = _file_signature(keras_path) if max_models > 0 else None
    if sig is None:
        with _MODEL_CACHE_LOCK:
            _MODEL_CACHE.pop(keras_path, None)
        return load_model(keras_path), False
    with _MODEL_CACHE_LOCK:
        entry = _MODEL_CACHE.get(keras_path)
        if entry is not None and entry[0] == sig[0] and entry[1] == sig[1]:
            _MODEL_CACHE.move_to_end(keras_path)
            return entry[2], True
        _MODEL_CACHE.pop(keras_path, None)
    model = load_model(keras_path)
    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE[keras_path] = (sig[0], sig[1], model)
        while len(_MODEL_CACHE) > max_models:
            _MODEL_CACHE.popitem(last=False)
    return model, True


def clear_model_cache() -> None:
    """Drop every cached model (tests / explicit reset)."""
    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE.clear()


def load_predict_cnn_lstm(
    keras_path: str,
    last_window: np.ndarray,
    num_horizons: int,
    max_cached_models: int = DEFAULT_MODEL_CACHE_MAX,
) -> Dict[str, Any]:
    """Load a persisted .keras model and predict on ``last_window``.

    Mirrors the cached-model inference branch of
    ForecastingEngine.run_cnn_lstm_forecast. Raises (horizon-count mismatch,
    corrupt artifact, missing file) rather than degrading internally -- the
    caller already treats any exception here as "refit from scratch"
    (CONSTRAINT #6), matching the pre-isolation behavior exactly.

    With ``max_cached_models > 0`` the loaded model is kept in the worker
    (LRU, invalidated when the file's mtime or size changes) and called
    directly (``model(x, training=False)``), which returns the same float32
    values as ``predict`` bit for bit without its per-call dataset/function
    setup. ``max_cached_models <= 0`` restores load-then-predict every call.
    """
    if not TENSORFLOW_AVAILABLE:
        raise RuntimeError("tensorflow is not importable in this worker process")

    model, cached = _cached_model(keras_path, int(max_cached_models))
    if model.output_shape[-1] != num_horizons:
        raise ValueError("cached model horizon count mismatch")
    if cached:
        pred_scaled = np.asarray(model(last_window, training=False))[0]
    else:
        pred_scaled = model.predict(last_window, verbose=0)[0]
    return {"pred_scaled": [float(x) for x in pred_scaled]}


def fit_predict_or_infer_lstm(
    X_seq: np.ndarray,
    Y_seq: Optional[np.ndarray],
    predict_X_seq: np.ndarray,
    hidden_dim: int,
    weights: Optional[list] = None,
) -> Dict[str, Any]:
    """Single-layer many-to-one LSTM regressor: ``LSTM(hidden_dim) -> Dense(1)``.

    Genuine backbone for ml.models.sf_garch_lstm.SFGarchLSTMModel -- reuses
    this module's existing TF-import-order isolation (see module docstring)
    rather than adding a second TF entry point, since the deadlock this
    module exists to avoid is a process-wide constraint, not specific to the
    CNN-LSTM forecaster.

    Two modes, one function (kept as one so the architecture-construction
    code can never drift out of sync between the two call sites):
      - ``weights is None`` (fit): trains from scratch on ``X_seq``/``Y_seq``
        via the same purged train/val split + EarlyStopping convention as
        fit_predict_cnn_lstm, then predicts on ``predict_X_seq`` and returns
        the trained weights (nested lists -- JSON/pickle safe) so the caller
        can persist them without ever holding a live Keras model in the
        parent process.
      - ``weights is not None`` (inference-only): skips training entirely,
        loads the given weights into a freshly-built identical architecture,
        and predicts on ``predict_X_seq``. Deterministic given fixed weights
        (no dropout/training-mode randomness), which is what makes a
        save-then-reload predict() round-trip reproduce exactly.

    ``X_seq``/``predict_X_seq`` shape: (n, sequence_length, n_features).
    ``Y_seq`` shape: (n,). Returns ``predictions`` (list[float], one per row
    of ``predict_X_seq``) and ``weights`` (the model's current weights,
    trained or passed-through, so a caller can always re-persist the latest
    state uniformly).
    """
    if not TENSORFLOW_AVAILABLE:
        raise RuntimeError("tensorflow is not importable in this worker process")

    np.random.seed(CNN_LSTM_RANDOM_SEED)
    tf.random.set_seed(CNN_LSTM_RANDOM_SEED)

    _, time_steps, num_features = X_seq.shape if weights is None else predict_X_seq.shape
    model = Sequential([
        LSTM(units=hidden_dim, activation='tanh', return_sequences=False,
             input_shape=(time_steps, num_features)),
        Dense(units=1),
    ])
    model.compile(optimizer='adam', loss='mse')

    if weights is None:
        if Y_seq is None:
            raise ValueError("Y_seq is required when weights is None (fit mode)")
        _fit_with_purged_split(model, X_seq, Y_seq, time_steps, max_h=1)
    else:
        model.set_weights([np.asarray(w) for w in weights])

    preds = model.predict(predict_X_seq, verbose=0).reshape(-1)
    return {
        "predictions": [float(x) for x in preds],
        "weights": [w.tolist() for w in model.get_weights()],
    }


def fit_predict_lstm_attention(
    X_seq: np.ndarray,
    Y_seq: Optional[np.ndarray],
    predict_X_seq: np.ndarray,
    hidden_dim: int,
    num_heads: int,
    weights: Optional[list] = None,
) -> Dict[str, Any]:
    """Single-layer LSTM + MultiHeadAttention regressor for ASVI.
    
    Architecture: Input -> LayerNormalization -> LSTM(return_sequences=True) -> MultiHeadAttention -> GlobalAveragePooling1D -> Dense(1)
    Returns: {"predictions": [...], "weights": [...], "attention_weights": [...]}
    """
    if not TENSORFLOW_AVAILABLE:
        raise RuntimeError("tensorflow is not importable in this worker process")

    np.random.seed(CNN_LSTM_RANDOM_SEED)
    tf.random.set_seed(CNN_LSTM_RANDOM_SEED)

    _, time_steps, num_features = X_seq.shape if weights is None else predict_X_seq.shape
    
    inputs = Input(shape=(time_steps, num_features))
    norm_inputs = LayerNormalization()(inputs)
    lstm_out = LSTM(units=hidden_dim, activation='tanh', return_sequences=True)(norm_inputs)
    attention_out, attention_scores = MultiHeadAttention(num_heads=num_heads, key_dim=hidden_dim)(lstm_out, lstm_out, return_attention_scores=True)
    pooled_out = GlobalAveragePooling1D()(attention_out)
    outputs = Dense(units=1)(pooled_out)
    
    # We output both the prediction and the attention_scores
    model = Model(inputs=inputs, outputs=[outputs, attention_scores])
    # The second output (attention) does not contribute to the loss. Keras allows passing None for loss.
    model.compile(optimizer='adam', loss=['mse', None])

    if weights is None:
        if Y_seq is None:
            raise ValueError("Y_seq is required when weights is None (fit mode)")
        # Single-horizon regressor (Dense(units=1) output below), so
        # max_h=1 -- same rationale/precedent as fit_predict_or_infer_lstm's
        # identical call above.
        _fit_with_purged_split(model, X_seq, Y_seq, time_steps, max_h=1)
    else:
        model.set_weights([np.asarray(w) for w in weights])

    preds, attn = model.predict(predict_X_seq, verbose=0)
    preds = preds.reshape(-1)
    
    # Extract the last timestep's attention weight matrix. Shape of attn is (batch_size, num_heads, query_seq_len, value_seq_len)
    # We extract the last element of the batch.
    attn_last = attn[-1] if len(attn) > 0 else np.array([])
    
    return {
        "predictions": [float(x) for x in preds],
        "weights": [w.tolist() for w in model.get_weights()],
        "attention_weights": attn_last.tolist()
    }
def load_predict_lstm_attention(
    keras_path: str,
    last_window: np.ndarray,
    num_horizons: int,
) -> Dict[str, Any]:
    """Load a persisted .keras model and predict on ``last_window``.

    The LSTM-Attention model built by ``fit_predict_lstm_attention`` is a
    multi-output ``Model(inputs, outputs=[predictions, attention_scores])``
    (predictions is output index 0). A genuine multi-output Functional
    model's ``.output_shape`` is a LIST of per-output shape tuples, not a
    single tuple -- so the horizon-count check must index into the
    predictions output specifically (``output_shape[0][-1]``), not the bare
    ``output_shape[-1]`` the single-output CNN-LSTM path uses.
    """
    if not TENSORFLOW_AVAILABLE:
        raise RuntimeError("tensorflow is not importable in this worker process")

    model = load_model(keras_path)
    if model.output_shape[0][-1] != num_horizons:
        raise ValueError("cached model horizon count mismatch")
    pred_scaled = model.predict(last_window, verbose=0)[0]
    return {"pred_scaled": [float(x) for x in pred_scaled]}
def _test_add(a: float, b: float) -> float:
    """TensorFlow-free helper dispatchable by name, for exercising the real
    subprocess/pipe mechanics in tests/test_cnn_lstm_process_pool.py without
    needing TensorFlow installed. Lives here (not in the test file) because
    the worker only ever resolves dispatchable functions from its own
    ``__main__`` namespace -- see this module's docstring (Round 8) for why
    a cross-module import inside the worker is unsafe for TF-touching code;
    it is unnecessary for this trivial one, but keeping every dispatchable
    name in one place avoids a second, inconsistent resolution path."""
    return a + b


def _test_sleep_and_return(seconds: float, value: Any) -> Any:
    """See ``_test_add``. Used to exercise ``_PopenWorker.call``'s timeout."""
    import time
    time.sleep(seconds)
    return value


def _test_raise_value_error(message: str) -> None:
    """See ``_test_add``. Used to exercise exception propagation from a
    still-healthy worker (as opposed to a broken/killed one)."""
    raise ValueError(message)


_DISPATCHABLE = {
    "fit_predict_cnn_lstm": fit_predict_cnn_lstm,
    "load_predict_cnn_lstm": load_predict_cnn_lstm,
    "fit_predict_or_infer_lstm": fit_predict_or_infer_lstm,
    "fit_predict_lstm_attention": fit_predict_lstm_attention,
    "load_predict_lstm_attention": load_predict_lstm_attention,
    "_test_add": _test_add,
    "_test_sleep_and_return": _test_sleep_and_return,
    "_test_raise_value_error": _test_raise_value_error,
}


def _run_worker_loop() -> None:
    """Persistent job loop for this module's ``subprocess.Popen``-launched
    worker process (see cnn_lstm_process_pool.py and this module's own
    docstring for why -- Round 8's real-op-in-``__main__`` requirement).

    Protocol: one ``(func_name, args)`` job in via stdin, one
    ``(ok, result_or_exception)`` response out via stdout, both pickle-framed
    (``pickle.dump``/``pickle.load`` on a shared stream naturally delimit a
    sequence of objects -- no extra length-prefixing needed). Loops until
    stdin hits EOF (the parent closed its write end -- pool shutdown) or a
    malformed job is received (also treated as EOF: a pickle stream can't be
    resynchronized after a framing error, so continuing risks silently
    misattributing a later response to the wrong job -- better to exit and
    let the parent detect the dead worker and spawn a fresh one).

    Never writes anything else to stdout -- that would corrupt the pickle
    framing. TensorFlow's own native/absl logging goes to stderr by default
    and is left untouched.
    """
    import pickle
    import sys

    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        try:
            # Bandit B301: this reads from the PARENT process's own stdin pipe
            # -- the counterpart to cnn_lstm_process_pool.py's read of this
            # worker's stdout, same local same-trust-boundary IPC channel.
            job = pickle.load(stdin)  # nosec B301
        except EOFError:
            break
        except Exception:  # noqa: BLE001 -- unrecoverable framing error, stop
            break

        func_name, args = job
        func = _DISPATCHABLE.get(func_name)
        try:
            if func is None:
                raise ValueError(f"unknown function {func_name!r} requested of cnn_lstm_worker")
            result = func(*args)
            response = (True, result)
        except Exception as exc:  # noqa: BLE001 -- report the failure back, never crash the loop
            response = (False, exc)

        try:
            pickle.dump(response, stdout)
        except Exception:  # noqa: BLE001 -- response itself failed to pickle (rare, exotic
            # exception state); fall back to a definitely-picklable substitute so the
            # parent still gets a timely answer instead of a silent timeout.
            import traceback
            ok, payload = response
            fallback_exc = RuntimeError(
                f"{type(payload).__name__ if not ok else 'result'} failed to pickle: "
                f"{traceback.format_exc()}"
            )
            pickle.dump((False, fallback_exc), stdout)
        stdout.flush()


if __name__ == "__main__":
    _run_worker_loop()
