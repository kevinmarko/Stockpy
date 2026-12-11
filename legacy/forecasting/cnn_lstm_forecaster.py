"""CNN-LSTM forecaster, archived 2026-12 (CNN-LSTM archive PR B).

Moved verbatim out of ``forecasting_engine.py`` (``ForecastingEngine``'s
"HYBRID CNN-LSTM MODEL PIPELINE" section and the TensorFlow import guard above
it). Nothing active imports this module: ``ForecastingEngine.generate_forecast``
stopped calling ``run_cnn_lstm_forecast`` in PR A (``lstm_multi`` is the
``{h: 0.0}`` "no forecast" value), and the forecast ledger keeps its historical
``cnn_lstm`` rows (``forecasting.forecast_tracker.RETIRED_MODEL_NAMES``).
Why it was archived: ``docs/known_issues/cnn_lstm_unvalidated_in_published_blend_2026_11.md``.

The five settings it read (``FORECAST_CNN_LSTM_WALKFORWARD_SCALING``,
``CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED``, ``CNN_LSTM_PROCESS_POOL_WORKERS``,
``CNN_LSTM_MODEL_CACHE_MAX_MODELS``, ``CNN_LSTM_SUBPROCESS_TIMEOUT_SECONDS``)
no longer exist. Their shipped defaults were walk-forward scaling False,
subprocess isolation True, 1 pool worker, 320 cached models and a 300 s
timeout. The ``getattr`` fallbacks below are the old read-failure fallbacks (for
example isolation off), not those defaults, so a restored copy must re-add the
settings first. To restore, see ``legacy/README.md`` ("CNN-LSTM forecaster
archive").

``CnnLstmForecaster`` holds the methods exactly as they were on
``ForecastingEngine`` (same names, so ``ForecastingEngine`` could mix it back in).
"""

import importlib.util
import logging
import threading
from typing import Any, Dict, Optional, Tuple, Union, TYPE_CHECKING

# TensorFlow MUST be imported before pandas/pyarrow/prophet/statsmodels -- see
# docs/known_issues/cnn_lstm_tf_deadlock.md ("Round 3" findings). In this macOS
# arm64 + Framework-Python + TF 2.21.0 + pyarrow 24.0.0 environment, whichever
# library's own copy of the colliding Abseil sync primitive
# (`AbslInternalPerThreadSemWait_lts_20250814`, independently compiled into both
# libtensorflow_framework.2.dylib and pyarrow's libarrow.2400.dylib) performs the
# first *Python-level* module initialization "wins" ownership of that symbol for
# the rest of the process. `pandas` (imported by this module directly, and
# transitively by `statsmodels`/`prophet`) eagerly imports pyarrow at import time
# (`pandas.compat.pyarrow`'s version-gate probe) purely to check its version --
# with ZERO Arrow-backed dtypes ever used anywhere in this codebase. If that
# pandas-triggered pyarrow import happens before TensorFlow's own import, the
# first real multi-threaded TF eager op (e.g. a Conv1D/LSTM `.fit()` -- NOT a
# trivial op like `tf.constant(1) + tf.constant(1)`) deadlocks the main thread
# inside `TFE_Execute -> absl::Notification::WaitForNotification` forever (0% CPU,
# confirmed via native stack trace, verified reproducible 5/5 in isolation and
# 1/1 through this real module). Importing TensorFlow FIRST avoids the collision
# (verified 3/3 clean runs with real, non-zero forecasts). This ordering has no
# effect when TensorFlow is absent (ImportError -> TENSORFLOW_AVAILABLE=False,
# exactly as before) and no behavioral effect on any other forecaster.
#
# 2026-11-22: the eager import now runs only when
# settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED is False at import time. With
# isolation on (the default) every TF op runs in the cnn_lstm_worker.py
# subprocess and this process never touches TF, so importing it here only cost
# ~4.6 s of daemon startup and its memory. TENSORFLOW_AVAILABLE then comes from
# importlib.util.find_spec (installed or not) without importing it. `settings`
# imports no pandas/pyarrow, so reading it first keeps TF-before-pandas intact.
# If isolation is flipped off at runtime after an isolated import, TF is NOT
# imported late (that is the deadlock order): see _resolve_cnn_lstm_isolation.
tf = None
Sequential = Conv1D = LSTM = Dense = MaxPooling1D = None
try:
    from settings import settings as _tf_guard_settings
    _CNN_LSTM_ISOLATED_AT_IMPORT = bool(
        _tf_guard_settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED
    )
except Exception:  # noqa: BLE001 - unreadable setting: keep the old eager import
    _CNN_LSTM_ISOLATED_AT_IMPORT = False

if _CNN_LSTM_ISOLATED_AT_IMPORT:
    try:
        TENSORFLOW_AVAILABLE = importlib.util.find_spec("tensorflow") is not None
    except (ImportError, ValueError):
        TENSORFLOW_AVAILABLE = False
else:
    try:
        import tensorflow as tf
        from tensorflow.keras.models import Sequential
        from tensorflow.keras.layers import Conv1D, LSTM, Dense, MaxPooling1D
        TENSORFLOW_AVAILABLE = True
    except ImportError:
        tf = None
        TENSORFLOW_AVAILABLE = False

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from sklearn.preprocessing import MinMaxScaler

logger = logging.getLogger("ForecastingEngine")

if not TENSORFLOW_AVAILABLE:
    logger.debug("tensorflow library not available. Hybrid CNN-LSTM will fall back.")

_LATE_TF_WARNING_LOCK = threading.Lock()
_LATE_TF_WARNING_LOGGED = False


def _resolve_cnn_lstm_isolation(isolation_enabled: bool) -> bool:
    """Whether this CNN-LSTM call must run in the subprocess worker.

    The in-process path needs the module-level ``tf`` (and the Keras names),
    which are bound only when isolation was off when this module was first
    imported. If isolation was on then and has since been turned off (the
    runtime-flags store can change it on a live daemon), TensorFlow is NOT
    imported now: pandas/pyarrow are already loaded, which is the exact
    import order that deadlocks the first TF op
    (docs/known_issues/cnn_lstm_tf_deadlock.md). The call stays on the
    subprocess path and one WARNING says a restart is needed.
    """
    global _LATE_TF_WARNING_LOGGED
    if isolation_enabled or tf is not None:
        return isolation_enabled
    with _LATE_TF_WARNING_LOCK:
        if not _LATE_TF_WARNING_LOGGED:
            _LATE_TF_WARNING_LOGGED = True
            logger.warning(
                "CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED is False, but it was True "
                "when forecasting_engine was imported, so TensorFlow was never "
                "loaded in this process and loading it now (after pandas) risks "
                "the TF/pyarrow deadlock. CNN-LSTM keeps running in the isolated "
                "subprocess; restart the process to use the in-process path."
            )
    return True


class _WorkerFunctionRef:
    """Names a ``cnn_lstm_worker`` function for ``run_in_subprocess``.

    ``run_in_subprocess`` sends only ``func.__name__`` to the worker, which
    looks it up in ``cnn_lstm_worker._DISPATCHABLE``. Importing
    ``cnn_lstm_worker`` here just to get that name would import TensorFlow
    into this process after pandas, which isolation exists to avoid.
    """

    __slots__ = ("__name__",)

    def __init__(self, name: str) -> None:
        self.__name__ = name

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(
            f"{self.__name__} runs only inside the cnn_lstm_worker subprocess"
        )

    def __repr__(self) -> str:
        return f"<cnn_lstm_worker.{self.__name__} (subprocess)>"


_FIT_PREDICT_CNN_LSTM = _WorkerFunctionRef("fit_predict_cnn_lstm")
_LOAD_PREDICT_CNN_LSTM = _WorkerFunctionRef("load_predict_cnn_lstm")

class _StaleCnnLstmCache(Exception):
    """A persisted CNN-LSTM cache that is readable but must not be reused
    (scaling-convention / walk-forward stamp mismatch, or the latest close far
    outside the cached scaler range). Logged at INFO, then refit."""



class CnnLstmForecaster:
    """The archived CNN-LSTM pipeline, as methods (see the module docstring)."""

    # =========================================================================
    # HYBRID CNN-LSTM MODEL PIPELINE
    # =========================================================================
    
    @staticmethod
    def slice_sequences(X_data: np.ndarray, y_data: np.ndarray, lookback: int = 60) -> Tuple[np.ndarray, np.ndarray]:
        """
        Dedicated helper function to slice the time-series data into 60-day rolling
        lookback sequences (t-60 to t-1) so the data is reshaped into 3D tensors:
        (samples, time_steps, features)
        """
        X_seq, y_seq = [], []
        for i in range(lookback, len(X_data)):
            X_seq.append(X_data[i-lookback:i])
            y_seq.append(y_data[i])
        return np.array(X_seq), np.array(y_seq)

    # Canonical feature ordering for the CNN-LSTM. 'Close' MUST stay at index 0
    # (it is the prediction target column the y-scaler is fit on).
    LSTM_FEATURE_COLS = [
        'Close', 'Open', 'High', 'Low', 'Volume',
        'Aroon_Oscillator', 'Coppock_Curve',
        'Chandelier_Long', 'Chandelier_Short', 'Volatility_20_Annual'
    ]
    LSTM_LOOKBACK = 60
    # Minimum number of LABELED supervised windows (window end + max horizon
    # is a realized close) the CNN-LSTM refit needs before it trains. With
    # lookback=60 and max_h=90 this makes the row floor 60 + 90 - 1 + 60 = 209
    # feature rows, which the daemon's ~256-row BARS_BACKFILL_DAYS window
    # clears (the old 2*(lookback+max_h)+10 = 310 floor skipped every symbol).
    LSTM_MIN_TRAINING_WINDOWS = 60
    # Scaling-convention version stamped into the CNN-LSTM cache's metadata
    # sidecar (cnn_lstm_<T>_meta.json). Bump it whenever the way the scalers
    # or training windows are built changes, so a model/scaler pair saved
    # under an older convention is refit instead of reused until
    # FORECAST_MODEL_RETRAIN_DAYS staleness. 1 = the unstamped pre-2026-11-19
    # caches (scalers fit on train only, the newest lookback + max_h rows
    # withheld); 2 = scalers fit through the forecast origin, windows over the
    # full labeled history.
    LSTM_CACHE_SCALING_VERSION = 2
    # A cached model is refit when the latest close lies outside its cached
    # scaler_y fit range by more than this fraction of that range. A cache fit
    # through its own origin contains that close, so a drift this large
    # within the retrain window means the model would be reading inputs
    # (and emitting outputs) well outside the range it was trained on.
    LSTM_CACHE_SCALER_RANGE_TOLERANCE = 0.20

    def build_lstm_features(self, history_df: pd.DataFrame) -> pd.DataFrame:
        """Engineer the CNN-LSTM feature frame from raw OHLCV.

        Every feature is causal (rolling / backward-looking via pandas_ta), so a
        row at time t depends only on data with timestamp <= t. This is verified
        by tests/test_indicators_lookahead.py via the perturbation detector.
        Returns a frame containing at least ``LSTM_FEATURE_COLS`` with NaN rows
        (warm-up window) dropped.
        """
        import pandas_ta_classic  # noqa: F401 -- registers the DataFrame.ta accessor used below
        from volatility.garch import GarchVolatilityEstimator
        tech_engine = GarchVolatilityEstimator()
        df_features = tech_engine.sanitize_ohlcv(history_df).copy()

        # Aroon Oscillator (causal)
        aroon_df = df_features.ta.aroon(length=14)
        if aroon_df is not None and not aroon_df.empty:
            osc_col = [col for col in aroon_df.columns if "AROONOSC" in col]
            df_features['Aroon_Oscillator'] = aroon_df[osc_col[0]] if osc_col else 0.0
        else:
            df_features['Aroon_Oscillator'] = 0.0

        # Coppock Curve (causal)
        coppock_series = df_features.ta.coppock()
        df_features['Coppock_Curve'] = coppock_series if coppock_series is not None else 0.0

        # Chandelier Exit (22-day rolling extreme, 3.0 ATR multiplier — causal)
        atr_series = df_features.ta.atr(length=22)
        if atr_series is not None and not atr_series.empty:
            highest_high = df_features['High'].rolling(window=22).max()
            lowest_low = df_features['Low'].rolling(window=22).min()
            df_features['Chandelier_Long'] = highest_high - (3.0 * atr_series)
            df_features['Chandelier_Short'] = lowest_low + (3.0 * atr_series)
        else:
            df_features['Chandelier_Long'] = 0.0
            df_features['Chandelier_Short'] = 0.0

        # 20-day historical annualized volatility (causal rolling std)
        returns = df_features['Close'].pct_change()
        df_features['Volatility_20_Annual'] = returns.rolling(20).std() * np.sqrt(252)

        # Fill indicator warm-up gaps WITHOUT using future data:
        # forward-fill / zero only — never bfill price-derived bands (bfill leaks
        # a future value backward into earlier rows).
        df_features['Aroon_Oscillator'] = df_features['Aroon_Oscillator'].fillna(0.0)
        df_features['Coppock_Curve'] = df_features['Coppock_Curve'].fillna(0.0)
        df_features['Chandelier_Long'] = df_features['Chandelier_Long'].ffill()
        df_features['Chandelier_Short'] = df_features['Chandelier_Short'].ffill()
        df_features['Volatility_20_Annual'] = df_features['Volatility_20_Annual'].fillna(0.0)

        return df_features.dropna(subset=self.LSTM_FEATURE_COLS)

    @staticmethod
    def fit_scalers_on_train(
        df_features: pd.DataFrame,
        feature_cols: list,
        n_reserve: int,
    ) -> "Tuple[MinMaxScaler, MinMaxScaler, pd.DataFrame]":
        """Fit MinMax scalers on the TRAINING span only (everything except the
        last ``n_reserve`` rows = lookback + max_horizon).

        F-06 FIX (lookahead/leakage): the previous implementation called
        ``fit_transform`` on the entire history, so the scaler's min/max — and
        therefore every scaled input the model saw — were contaminated by the
        very rows we then forecast. Fitting on train only makes the transform a
        function of past data exclusively. The reserved tail is transformed with
        these train-derived parameters (``.transform``, never ``.fit``).

        Returns (scaler_X, scaler_y, train_df).

        Note: ``run_cnn_lstm_forecast`` no longer calls this. Withholding
        lookback + max_horizon rows was more than lookahead-freedom needs (only
        the last max_horizon rows lack a realized target), so it now fits on
        every row up to the forecast origin.
        """
        if n_reserve <= 0:
            raise ValueError(f"n_reserve must be positive, got {n_reserve}")
        if n_reserve >= len(df_features):
            raise ValueError(
                f"Not enough history ({len(df_features)} rows) to reserve "
                f"{n_reserve} inference rows and still fit a scaler on train."
            )
        from sklearn.preprocessing import MinMaxScaler  # lazy: keeps sklearn off the import path
        train_df = df_features.iloc[:-n_reserve]
        scaler_X = MinMaxScaler(feature_range=(0, 1)).fit(train_df[feature_cols].values)
        scaler_y = MinMaxScaler(feature_range=(0, 1)).fit(train_df[['Close']].values)
        return scaler_X, scaler_y, train_df

    @staticmethod
    def make_direct_multistep_windows(
        scaled_X: np.ndarray,
        scaled_close: np.ndarray,
        lookback: int,
        horizons: list,
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Build supervised windows for DIRECT multi-step forecasting.

        For each window ending at index ``end-1`` (rows ``end-lookback .. end-1``)
        the target is the vector ``[close[end-1+h] for h in horizons]`` — i.e. we
        predict every horizon directly from one model output head. This replaces
        the old recursive loop that froze 9/10 features at their last value while
        only feeding Close back in (a self-inconsistent trajectory); direct
        multi-step needs no feature recursion at all.

        Returns X of shape (samples, lookback, n_features) and Y of shape
        (samples, len(horizons)).
        """
        max_h = max(horizons)
        X_seq, Y_seq = [], []
        for end in range(lookback, len(scaled_X) - max_h + 1):
            last = end - 1
            X_seq.append(scaled_X[end - lookback:end])
            Y_seq.append([scaled_close[last + h, 0] for h in horizons])
        if not X_seq:
            return np.empty((0, lookback, scaled_X.shape[1])), np.empty((0, len(horizons)))
        return np.array(X_seq), np.array(Y_seq)

    @staticmethod
    def purged_train_val_split(
        X_seq: np.ndarray,
        Y_seq: np.ndarray,
        lookback: int,
        max_h: int,
        val_fraction: float = 0.2,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Purge overlapping windows at the internal train/validation boundary.

        make_direct_multistep_windows() builds windows with stride 1, so window
        k covers raw rows [k, k+lookback) and adjacent windows share
        lookback-1 raw rows. Keras's own ``validation_split`` kwarg takes the
        chronologically-last ``val_fraction`` of windows with no purge, so the
        training windows immediately before that boundary are near-duplicates
        of the first validation windows -- optimistically biasing the
        val_loss that drives EarlyStopping's epoch selection (a training-
        procedure leak, distinct from -- and in addition to -- the
        train/inference scaler leakage fit_scalers_on_train already fixed).
        This purges the ``lookback - 1`` training windows whose raw row span
        overlaps the first validation window's span, the same purge principle
        validation/purged_cv.py's CombinatorialPurgedCV applies to the
        cross-sectional LGBM ranker.

        The embargo is ``lookback - 1 + max_h`` windows: a training window's
        TARGET reaches max_h rows past its own last input row, so it must end
        that far before the first validation window starts.

        Returns (X_train, Y_train, X_val, Y_val). When the embargo leaves no
        training window (the live refit: ~107 windows at lookback=60,
        max_h=90 against an embargo of 149), a purged split is impossible and
        this returns EVERY window as training data with an EMPTY validation
        set -- the caller then trains without validation data (fixed epoch
        cap, no val_loss early stopping). It never falls back to an unpurged
        split: validation windows overlapping the training targets would bias
        EarlyStopping's epoch choice. Never raises.
        cnn_lstm_worker._purged_train_val_split mirrors this exactly.
        """
        n_total = len(X_seq)
        n_val = max(1, int(round(n_total * val_fraction)))
        val_start = max(0, n_total - n_val)
        embargo = max(0, lookback - 1 + max_h)
        train_end = val_start - embargo
        if train_end <= 0:
            logger.info(
                "CNN-LSTM: purged train/val split impossible (%d windows, "
                "embargo %d); training on all windows without validation data.",
                n_total, embargo,
            )
            return X_seq, Y_seq, X_seq[:0], Y_seq[:0]
        return X_seq[:train_end], Y_seq[:train_end], X_seq[val_start:], Y_seq[val_start:]

    @staticmethod
    def fit_scalers_walkforward_windows(
        df_features: pd.DataFrame,
        feature_cols: list,
        lookback: int,
        horizons: list,
        n_reserve: int,
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Opt-in, stricter alternative to ``fit_scalers_on_train`` +
        ``make_direct_multistep_windows``, enabled by
        ``settings.FORECAST_CNN_LSTM_WALKFORWARD_SCALING=True`` (Phase-1 audit
        item B1).

        ``fit_scalers_on_train`` fits ONE MinMaxScaler on the whole train span,
        so an early training window's scale reflects statistics pooled from
        LATER rows in train too. That is harmless for the live single-shot
        forecast (the emitted forecast never depends on data after inference
        time), but a stricter walk-forward backtest wants every window scaled
        using only data at/before that window's own end.

        For each supervised window ending at index ``end`` (rows
        ``end-lookback .. end-1``), this scales that window — and its horizon
        targets — using min/max computed EXCLUSIVELY from rows ``[0, end)``:
        an expanding window, vectorized via ``numpy`` cumulative min/max (no
        per-window ``sklearn`` refit, no per-row Python loop over the min/max
        computation itself — only the window-assembly loop remains, same
        shape as ``make_direct_multistep_windows``).

        Returns X of shape (samples, lookback, n_features) and Y of shape
        (samples, len(horizons)), values in the same (0, 1) MinMaxScaler
        convention (a constant column within the expanding window degrades to
        a 0.0-scaled value rather than dividing by zero, matching
        ``MinMaxScaler``'s own zero-range handling).
        """
        max_h = max(horizons)
        train_len = len(df_features) - n_reserve
        feature_values = df_features[feature_cols].values.astype(float)
        close_values = df_features['Close'].values.astype(float)

        # cum_min/cum_max[i] = min/max over rows [0, i] inclusive. A window
        # ending at `end` (last row index `end-1`) is scaled using
        # cum_min/cum_max[end-1] -- causal by construction: perturbing any
        # row at or after `end` cannot change an earlier window's scale.
        cum_min_X = np.minimum.accumulate(feature_values, axis=0)
        cum_max_X = np.maximum.accumulate(feature_values, axis=0)
        cum_min_y = np.minimum.accumulate(close_values)
        cum_max_y = np.maximum.accumulate(close_values)

        X_seq, Y_seq = [], []
        for end in range(lookback, train_len - max_h + 1):
            last = end - 1
            lo_X, hi_X = cum_min_X[last], cum_max_X[last]
            range_X = hi_X - lo_X
            denom_X = np.where(range_X == 0, 1.0, range_X)
            window_X = (feature_values[end - lookback:end] - lo_X) / denom_X

            lo_y, hi_y = cum_min_y[last], cum_max_y[last]
            range_y = hi_y - lo_y
            denom_y = 1.0 if range_y == 0 else range_y
            target_idx = [last + h for h in horizons]
            window_y = (close_values[target_idx] - lo_y) / denom_y

            X_seq.append(window_X)
            Y_seq.append(window_y)

        if not X_seq:
            return np.empty((0, lookback, len(feature_cols))), np.empty((0, len(horizons)))
        return np.array(X_seq), np.array(Y_seq)

    @staticmethod
    def walkforward_inference_scaling(
        df_features: pd.DataFrame,
        feature_cols: list,
        lookback: int,
    ) -> Tuple[np.ndarray, float, float]:
        """Scale the live inference window the SAME way
        ``fit_scalers_walkforward_windows`` scaled every training window: by
        the expanding min/max through the window's own last row (here the
        forecast origin, so nothing after "now" is used).

        Returns ``(window, lo_y, denom_y)`` where ``window`` has shape
        ``(1, lookback, n_features)`` and a scaled prediction ``p`` maps back to
        a price as ``lo_y + p * denom_y`` -- the exact inverse of how that
        convention scaled the training targets. A zero-range column scales to
        0.0 (denominator 1.0), matching the training-side handling.
        """
        feature_values = df_features[feature_cols].values.astype(float)
        close_values = df_features['Close'].values.astype(float)
        lo_X = feature_values.min(axis=0)
        hi_X = feature_values.max(axis=0)
        range_X = hi_X - lo_X
        denom_X = np.where(range_X == 0, 1.0, range_X)
        window = (feature_values[-lookback:] - lo_X) / denom_X
        lo_y = float(close_values.min())
        range_y = float(close_values.max()) - lo_y
        denom_y = 1.0 if range_y == 0 else range_y
        return window[np.newaxis, ...], lo_y, denom_y

    @staticmethod
    def _cnn_lstm_isolation_config() -> Tuple[bool, float, int]:
        """(enabled, timeout_seconds, max_workers) for the CNN-LSTM subprocess
        isolation fix (settings.CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED --
        see docs/known_issues/cnn_lstm_tf_deadlock.md, issue #381). Never lets
        a settings read block a forecast -- degrades to the isolation-disabled
        default on any error, matching the walkforward_scaling settings-read
        convention below."""
        try:
            from settings import settings as _settings
            return (
                bool(getattr(_settings, "CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED", False)),
                float(getattr(_settings, "CNN_LSTM_SUBPROCESS_TIMEOUT_SECONDS", 300)),
                int(getattr(_settings, "CNN_LSTM_PROCESS_POOL_WORKERS", 1)),
            )
        except Exception:  # noqa: BLE001
            return False, 300.0, 1

    @staticmethod
    def _cnn_lstm_model_cache_max() -> int:
        """``settings.CNN_LSTM_MODEL_CACHE_MAX_MODELS``: how many loaded
        cached-inference models the CNN-LSTM worker keeps (0 = reload every
        call). A settings-read failure uses the shipped default."""
        try:
            from settings import settings as _s
            return int(getattr(_s, "CNN_LSTM_MODEL_CACHE_MAX_MODELS", 320))
        except Exception:  # noqa: BLE001
            return 320

    @staticmethod
    def _cnn_lstm_walkforward_enabled() -> bool:
        """Read ``settings.FORECAST_CNN_LSTM_WALKFORWARD_SCALING`` (default
        False). A settings-read failure never blocks a forecast."""
        try:
            from settings import settings as _wf_settings
            return bool(
                getattr(_wf_settings, "FORECAST_CNN_LSTM_WALKFORWARD_SCALING", False)
            )
        except Exception:  # noqa: BLE001
            return False

    def _cnn_lstm_cache_stamp(
        self, walkforward_scaling: bool, horizons: Tuple[int, ...]
    ) -> Dict[str, Any]:
        """The metadata a reusable CNN-LSTM cache must carry: the scaling
        convention version, the walk-forward flag it was trained under, and
        the window shape (lookback, horizons, feature columns)."""
        return {
            "scaling_convention_version": int(self.LSTM_CACHE_SCALING_VERSION),
            "walkforward_scaling": bool(walkforward_scaling),
            "lookback": int(self.LSTM_LOOKBACK),
            "horizons": [int(h) for h in horizons],
            "feature_cols": list(self.LSTM_FEATURE_COLS),
        }

    @staticmethod
    def _cnn_lstm_cache_stamp_mismatch(
        stored: Optional[Dict[str, Any]], expected: Dict[str, Any]
    ) -> Optional[str]:
        """Why a stored cache stamp does not match ``expected`` (None when it
        matches). A missing stamp is a cache saved before stamping existed."""
        if stored is None:
            return "no scaling-convention stamp (saved before stamping)"
        for key, want in expected.items():
            got = stored.get(key)
            if got != want:
                return f"{key} {got!r} != {want!r}"
        return None

    @classmethod
    def _cnn_lstm_scaler_range_mismatch(
        cls, scaler_y: Any, last_close: float
    ) -> Optional[str]:
        """Why ``last_close`` is too far outside the cached scaler_y's fit
        range to reuse the cache (None when within tolerance)."""
        lo = float(np.asarray(scaler_y.data_min_).ravel()[0])
        hi = float(np.asarray(scaler_y.data_max_).ravel()[0])
        if not (np.isfinite(lo) and np.isfinite(hi) and np.isfinite(last_close)):
            return "non-finite cached scaler range or latest close"
        margin = cls.LSTM_CACHE_SCALER_RANGE_TOLERANCE * max(hi - lo, 0.0)
        if last_close < lo - margin or last_close > hi + margin:
            return (
                f"latest close {last_close:.4g} outside cached scaler_y range "
                f"[{lo:.4g}, {hi:.4g}] by more than "
                f"{cls.LSTM_CACHE_SCALER_RANGE_TOLERANCE:.0%} of its width"
            )
        return None

    def run_cnn_lstm_forecast(
        self,
        history_df: pd.DataFrame,
        horizons: Tuple[int, ...] = (10, 30, 60, 90),
        days_forward: Optional[int] = None,
        ticker: Optional[str] = None,
        *,
        persist: bool = True,
    ) -> Union[float, Dict[int, float]]:
        """Hybrid CNN-LSTM multi-horizon price forecaster.

        Architecture decisions:
        * Trained ONCE per ticker (not once per horizon): up to 50 epochs with
          EarlyStopping(patience=5) on a PURGED validation split when one is
          possible (see ``purged_train_val_split``); otherwise -- the live
          ~256-row window -- a fixed 20-epoch cap on every window with no
          validation data, never an unpurged (leaking) split.
        * DIRECT multi-step: a single Dense head of width ``len(horizons)`` emits
          all horizon prices at once. Chosen over recursive single-step rollout
          because recursion required freezing non-Close features at stale values,
          producing a Close path inconsistent with its own indicators.
        * Scalers are fit on the training span only (see ``fit_scalers_on_train``)
          to eliminate train/inference leakage.

        Returns a dict ``{horizon: predicted_price}``, or a float if days_forward
        is specified. When TensorFlow is absent the engine degrades gracefully
        to zeros (never fabricated values).

        Model persistence (2026-07, on by default since 2026-11-21 via ``settings.FORECAST_MODEL_PERSISTENCE_ENABLED``):
        when a ``ticker`` is supplied on the direct multi-step path (``days_forward is
        None``) and a fresh (within ``FORECAST_MODEL_RETRAIN_DAYS``) persisted
        model+scalers exist, skip the 50-epoch fit entirely and just run inference
        on the loaded model -- the single-horizon path (``days_forward`` set) is
        intentionally left out of scope for persistence. Any load/inference failure
        (corrupt artifact, horizon-count mismatch, insufficient rows) degrades to a
        fresh fit (never raises -- CONSTRAINT #6). A cache is also refit (logged
        at INFO) when its ``_meta.json`` stamp is missing or does not match the
        current ``LSTM_CACHE_SCALING_VERSION``, walk-forward flag, lookback,
        horizons or feature columns, or when the latest close lies outside the
        cached scaler_y range by more than ``LSTM_CACHE_SCALER_RANGE_TOLERANCE``
        of its width. ``persist=False`` (a
        synthetic-data cycle) keeps the load but skips every save, including
        the subprocess worker's ``.keras`` save.

        Future direction (Stage 4): move to a single cross-ticker model.
        Per-ticker retraining is acceptable for ~4 tickers but will not scale to
        a large universe — tracked as a deliberate design decision, not a defect.
        """
        if days_forward is not None:
            horizons = (int(days_forward),)
            zero_result: Union[float, Dict[int, float]] = float('nan')
        else:
            horizons = tuple(int(h) for h in horizons)
            zero_result = {h: float('nan') for h in horizons}

        if not TENSORFLOW_AVAILABLE:
            return zero_result
        if history_df is None or len(history_df) < 70:
            return zero_result

        persistence_enabled = False
        keras_path = scaler_x_path = scaler_y_path = meta_path = None
        retrain_days = 7
        if ticker and days_forward is None:
            try:
                from settings import settings as _settings
                persistence_enabled = bool(getattr(_settings, "FORECAST_MODEL_PERSISTENCE_ENABLED", False))
                retrain_days = int(getattr(_settings, "FORECAST_MODEL_RETRAIN_DAYS", 7))
            except Exception:  # noqa: BLE001
                persistence_enabled = False

        if persistence_enabled:
            from forecasting.model_persistence import artifact_path, is_fresh, read_metadata
            keras_path = artifact_path("cnn_lstm", ticker, ".keras")
            scaler_x_path = artifact_path("cnn_lstm", ticker, "_scaler_x.pkl")
            scaler_y_path = artifact_path("cnn_lstm", ticker, "_scaler_y.pkl")
            meta_path = artifact_path("cnn_lstm", ticker, "_meta.json")

            if (is_fresh(keras_path, retrain_days) and is_fresh(scaler_x_path, retrain_days)
                    and is_fresh(scaler_y_path, retrain_days)):
                try:
                    import pickle
                    # A cache saved under another scaling convention, or with
                    # the walk-forward flag set the other way, must not be
                    # reused: its model was trained on differently-scaled
                    # windows. A missing stamp is a pre-stamping cache.
                    cached_walkforward = self._cnn_lstm_walkforward_enabled()
                    stale_reason = self._cnn_lstm_cache_stamp_mismatch(
                        read_metadata(meta_path),
                        self._cnn_lstm_cache_stamp(cached_walkforward, horizons),
                    )
                    if stale_reason is not None:
                        raise _StaleCnnLstmCache(stale_reason)

                    # Bandit B301 (both loads below): same local model-cache
                    # convention as the Prophet cache load above -- written by
                    # this same pipeline's own prior cycle, not external data.
                    with open(scaler_x_path, "rb") as f:
                        cached_scaler_X = pickle.load(f)  # nosec B301
                    with open(scaler_y_path, "rb") as f:
                        cached_scaler_y = pickle.load(f)  # nosec B301

                    df_features = self.build_lstm_features(history_df)
                    feature_cols = self.LSTM_FEATURE_COLS
                    lookback = self.LSTM_LOOKBACK
                    if len(df_features) < lookback:
                        raise ValueError("insufficient rows for cached-model inference")

                    stale_reason = self._cnn_lstm_scaler_range_mismatch(
                        cached_scaler_y, float(df_features['Close'].iloc[-1])
                    )
                    if stale_reason is not None:
                        raise _StaleCnnLstmCache(stale_reason)

                    # Inference must use the scaling convention the model was
                    # trained on: walk-forward models saw windows scaled by
                    # their own expanding min/max, so scale the live window by
                    # the expanding min/max through the origin, not the pickle.
                    if cached_walkforward:
                        last_window, wf_lo_y, wf_denom_y = self.walkforward_inference_scaling(
                            df_features, feature_cols, lookback
                        )
                    else:
                        scaled_X_all = cached_scaler_X.transform(df_features[feature_cols].values)
                        last_window = scaled_X_all[-lookback:][np.newaxis, ...]

                    isolation_enabled, timeout_seconds, pool_workers = self._cnn_lstm_isolation_config()
                    isolation_enabled = _resolve_cnn_lstm_isolation(isolation_enabled)
                    if isolation_enabled:
                        from cnn_lstm_process_pool import run_in_subprocess
                        result = run_in_subprocess(
                            _LOAD_PREDICT_CNN_LSTM,
                            (keras_path, last_window, len(horizons),
                             self._cnn_lstm_model_cache_max()),
                            timeout_seconds=timeout_seconds,
                            max_workers=pool_workers,
                        )
                        pred_scaled = np.array(result["pred_scaled"])
                    else:
                        cached_model = tf.keras.models.load_model(keras_path)
                        if cached_model.output_shape[-1] != len(horizons):
                            raise ValueError("cached model horizon count mismatch")
                        pred_scaled = cached_model.predict(last_window, verbose=0)[0]

                    out: Dict[int, float] = {}
                    for i, h in enumerate(horizons):
                        if cached_walkforward:
                            inv = wf_lo_y + float(pred_scaled[i]) * wf_denom_y
                        else:
                            inv = cached_scaler_y.inverse_transform([[float(pred_scaled[i])]])[0][0]
                        out[h] = float(inv)
                    return out
                except _StaleCnnLstmCache as exc:
                    logger.info(
                        "CNN-LSTM cache for %s not reused (%s). Refitting.", ticker, exc,
                    )
                except Exception as exc:  # noqa: BLE001 - corrupt/stale cache -> refit below
                    logger.debug(
                        "CNN-LSTM cache load/inference failed for %s: %s. Refitting.",
                        ticker, exc,
                    )

        try:
            df_features = self.build_lstm_features(history_df)
            feature_cols = self.LSTM_FEATURE_COLS
            lookback = self.LSTM_LOOKBACK
            max_h = max(horizons)
            # Only the last max_h rows are unlabelable (their h-step target
            # close is still in the future). Every earlier row's targets are
            # realized past closes, so withholding lookback + max_h rows (the
            # old n_reserve) needlessly hid the newest prices from both the
            # scaler and the training targets -- e.g. a scaler_y topping out
            # well below the last close, so the model could not forecast
            # above an old range. Windows are built over the full history;
            # make_direct_multistep_windows' own range already stops at the
            # last window whose max_h target exists.
            #
            # Requirement: lookback rows for the first window's inputs, max_h
            # rows after the last window for its target, and enough labeled
            # windows in between for a fit plus a validation split.
            min_windows = self.LSTM_MIN_TRAINING_WINDOWS
            min_required = lookback + max_h - 1 + min_windows
            if len(df_features) < min_required:
                logger.info(
                    "CNN-LSTM: insufficient history for %s (%d feature rows, "
                    "need >= %d = lookback %d + max_horizon %d - 1 + %d labeled "
                    "windows). Skipping.",
                    ticker or "<unlabeled>", len(df_features), min_required,
                    lookback, max_h, min_windows,
                )
                return zero_result

            # 1. Fit the scalers on every row up to the forecast origin (the
            # last available close). All of it is past data relative to the
            # origin, so this is lookahead-free for the emitted forecast, and
            # the range covers the inference window's own (latest) values.
            from sklearn.preprocessing import MinMaxScaler  # lazy: keeps sklearn off the import path
            scaler_X = MinMaxScaler(feature_range=(0, 1)).fit(df_features[feature_cols].values)
            scaler_y = MinMaxScaler(feature_range=(0, 1)).fit(df_features[['Close']].values)
            scaled_X_all = scaler_X.transform(df_features[feature_cols].values)
            scaled_close_all = scaler_y.transform(df_features[['Close']].values)

            # 2. Direct multi-step supervised windows over every labeled
            # window. Opt-in (Phase-1 audit item B1): when
            # settings.FORECAST_CNN_LSTM_WALKFORWARD_SCALING is True, each
            # training window is scaled by its own expanding min/max instead,
            # and the inference window below is scaled the same way (see
            # walkforward_inference_scaling) so the model is never asked to
            # read a convention it was not trained on.
            walkforward_scaling = self._cnn_lstm_walkforward_enabled()

            if walkforward_scaling:
                X_seq, Y_seq = self.fit_scalers_walkforward_windows(
                    df_features, feature_cols, lookback, list(horizons), 0
                )
            else:
                X_seq, Y_seq = self.make_direct_multistep_windows(
                    scaled_X_all, scaled_close_all, lookback, list(horizons)
                )
            if len(X_seq) == 0:
                logger.warning(
                    "CNN-LSTM: pre-gate history check passed (%d rows) but "
                    "make_direct_multistep_windows() built zero supervised "
                    "windows for lookback=%d, max_horizon=%d. Returning zeros.",
                    len(df_features), lookback, max_h
                )
                return zero_result

            _, time_steps, num_features = X_seq.shape

            # 3-4. Build, train ONCE with early stopping on a validation split,
            # and forecast from the most recent lookback window (all real
            # data). When CNN_LSTM_SUBPROCESS_ISOLATION_ENABLED, this runs in
            # a fresh 'spawn' worker process (cnn_lstm_worker.py) instead of
            # in-process -- see docs/known_issues/cnn_lstm_tf_deadlock.md
            # (issue #381). Both paths use the identical model architecture
            # and hyperparameters; only WHERE the fit/predict runs differs.
            isolation_enabled, timeout_seconds, pool_workers = self._cnn_lstm_isolation_config()
            isolation_enabled = _resolve_cnn_lstm_isolation(isolation_enabled)
            if walkforward_scaling:
                last_window, wf_lo_y, wf_denom_y = self.walkforward_inference_scaling(
                    df_features, feature_cols, lookback
                )
            else:
                last_window = scaled_X_all[-lookback:][np.newaxis, ...]
            if persistence_enabled and persist and meta_path is not None:
                # Invalidate the stamp BEFORE anything is overwritten (the
                # subprocess worker saves the .keras itself): a save that
                # fails partway must leave a cache the next load rejects,
                # never a new model paired with old scalers under a valid
                # stamp. The stamp is rewritten only after every save below.
                from forecasting.model_persistence import write_metadata
                write_metadata(meta_path, {"status": "saving"})
            model_saved_in_subprocess = False
            if isolation_enabled:
                from cnn_lstm_process_pool import run_in_subprocess
                save_path = keras_path if (persistence_enabled and persist) else None
                result = run_in_subprocess(
                    _FIT_PREDICT_CNN_LSTM,
                    (X_seq, Y_seq, last_window, len(horizons), max(horizons), save_path),
                    timeout_seconds=timeout_seconds,
                    max_workers=pool_workers,
                )
                pred_scaled = np.array(result["pred_scaled"])
                model_saved_in_subprocess = bool(result.get("saved"))
                if result.get("validated") is False:
                    # The worker process's logging is unconfigured, so the
                    # parent records the no-validation fit for it.
                    logger.info(
                        "CNN-LSTM: purged train/val split impossible for %s "
                        "(%d windows); trained without validation data.",
                        ticker or "<unlabeled>", len(X_seq),
                    )
            else:
                from tensorflow.keras.callbacks import EarlyStopping
                from cnn_lstm_worker import (
                    CNN_LSTM_BATCH_SIZE,
                    CNN_LSTM_EPOCHS,
                    CNN_LSTM_NO_VAL_EPOCHS,
                    CNN_LSTM_PATIENCE,
                    CNN_LSTM_RANDOM_SEED,
                )
                np.random.seed(CNN_LSTM_RANDOM_SEED)
                tf.random.set_seed(CNN_LSTM_RANDOM_SEED)
                model = Sequential([
                    Conv1D(filters=32, kernel_size=3, activation='relu',
                           input_shape=(time_steps, num_features)),
                    MaxPooling1D(pool_size=2),
                    LSTM(units=30, activation='tanh', return_sequences=False),
                    Dense(units=len(horizons)),
                ])
                model.compile(optimizer='adam', loss='mse')
                # Purged internal train/val split (see purged_train_val_split's
                # docstring) instead of Keras's own validation_split=0.2, which
                # would leave the last lookback-1 training windows overlapping
                # the first validation windows almost entirely. Mirrors
                # cnn_lstm_worker._fit_with_purged_split line for line.
                X_tr, Y_tr, X_val, Y_val = self.purged_train_val_split(
                    X_seq, Y_seq, lookback, max(horizons)
                )
                if len(X_val) > 0:
                    early_stop = EarlyStopping(
                        monitor='val_loss', patience=CNN_LSTM_PATIENCE,
                        restore_best_weights=True,
                    )
                    model.fit(
                        X_tr, Y_tr,
                        validation_data=(X_val, Y_val),
                        epochs=CNN_LSTM_EPOCHS, batch_size=CNN_LSTM_BATCH_SIZE,
                        verbose=0, callbacks=[early_stop],
                    )
                else:
                    # No purged validation set possible: a fixed, modest epoch
                    # cap, stopping early only once the training loss plateaus.
                    early_stop = EarlyStopping(
                        monitor='loss', patience=CNN_LSTM_PATIENCE,
                        restore_best_weights=False,
                    )
                    model.fit(
                        X_tr, Y_tr,
                        epochs=CNN_LSTM_NO_VAL_EPOCHS,
                        batch_size=CNN_LSTM_BATCH_SIZE,
                        verbose=0, callbacks=[early_stop],
                    )
                pred_scaled = model.predict(last_window, verbose=0)[0]  # (n_horizons,)

            out: Dict[int, float] = {}
            for i, h in enumerate(horizons):
                if walkforward_scaling:
                    inv = wf_lo_y + float(pred_scaled[i]) * wf_denom_y
                else:
                    inv = scaler_y.inverse_transform([[float(pred_scaled[i])]])[0][0]
                out[h] = float(inv)

            if persistence_enabled and persist and keras_path is not None:
                try:
                    import pickle
                    from forecasting.model_persistence import touch, write_metadata
                    if not model_saved_in_subprocess:
                        model.save(keras_path)
                    with open(scaler_x_path, "wb") as f:
                        pickle.dump(scaler_X, f)
                    with open(scaler_y_path, "wb") as f:
                        pickle.dump(scaler_y, f)
                    touch(keras_path)
                    write_metadata(
                        meta_path, self._cnn_lstm_cache_stamp(walkforward_scaling, horizons)
                    )
                except Exception as exc:  # noqa: BLE001 - persistence is best-effort
                    logger.debug("CNN-LSTM cache save failed for %s: %s", ticker, exc)

            if days_forward is not None:
                return out.get(int(days_forward), 0.0)
            return out

        except Exception as e:
            logger.warning(f"Hybrid CNN-LSTM forecast execution failed: {e}.")
            return zero_result
