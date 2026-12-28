"""
InvestYo Quant Platform - Meta-Labeling (Lopez de Prado AFML Ch. 3)
====================================================================
Meta-labeling adds a second-pass binary classifier on top of each primary
signal to estimate P(primary_signal_correct). The meta-label probability is
then used to scale position sizes: if the meta-model is not confident that the
primary signal is generating a true positive, the position is reduced or zeroed.

Key design decisions (from the book):
- The primary signal's own score is always a feature for the meta-model — the
  model conditions on "how confident is the primary signal?"
- Triple-barrier labels (ml/triple_barrier.py) define what "correct" means:
  +1 label → profit-take hit; the primary signal in the same direction was right.
- The meta-label binary target is: 1 if (primary_direction == barrier_label), else 0.
  Vertical timeout (label=0) is treated as a primary-signal failure (binary 0).
- Monthly retraining is the caller's responsibility (main_orchestrator.py or a
  scheduler). MetaLabeler.needs_retrain() returns True after retrain_freq_days.
- Model is persisted to ml/models/meta_<signal_id>_<YYYYMMDD>.pkl.

Integration with SignalAggregator
----------------------------------
``global_meta_registry`` is the singleton MetaLabelerRegistry. The aggregator
(signals/aggregator.py) calls:
    proba = global_meta_registry.get_proba(signal_id, feature_row)
If proba < settings.META_LABEL_MIN_CONFIDENCE (default 0.4), the aggregator sets
meta_label_composite = 0.0, which when multiplied by Kelly Target zeroes the
position for that cycle.
"""

from __future__ import annotations

import logging
import pickle
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from ml.models.base import Model, latest_dated_pickle
from reporting.atomic_write import atomic_write_bytes
from settings import settings

logger = logging.getLogger("ML.MetaLabeling")

_MODELS_DIR = settings.LOCAL_DATA_ROOT / "ml_models"
_MODELS_DIR.mkdir(parents=True, exist_ok=True)

_DEFAULT_META_PARAMS: dict = {
    "objective": "binary",
    "metric": "binary_logloss",
    "num_leaves": 15,
    "learning_rate": 0.05,
    "n_estimators": 500,
    "lambda_l1": 0.1,
    "lambda_l2": 0.1,
    "feature_fraction": 0.8,
    "bagging_fraction": 0.8,
    "bagging_freq": 1,
    "verbose": -1,
    "class_weight": "balanced",  # P(wrong) and P(right) are rarely 50/50
}


def build_meta_label_target(
    y_primary: pd.Series,
    y_barrier: pd.Series,
) -> pd.Series:
    """Construct binary meta-label target from primary signal and barrier labels.

    Meta-label = 1 when the primary signal direction matches the barrier outcome:
      primary=+1 and barrier=+1  → meta-label = 1  (long signal, profit-take hit)
      primary=-1 and barrier=-1  → meta-label = 1  (short signal, lower barrier hit)
      vertical barrier (0)       → meta-label = 0  (primary signal inconclusive/wrong)
      primary and barrier differ → meta-label = 0  (primary signal wrong direction)

    ``y_barrier`` is a price direction. For the label to mean "the trade won",
    the barriers must be placed for the trade's side (a short's profit target
    below the entry), as ``scripts/train_meta_labelers.py`` does.

    Rows where primary signal = 0 (no signal) are excluded by the caller before
    fitting; this function merely computes the target for all provided rows.

    Parameters
    ----------
    y_primary : pd.Series
        Primary signal direction per event (+1, -1, or 0).
    y_barrier : pd.Series
        Triple-barrier label per event (+1, -1, or 0).

    Returns
    -------
    pd.Series
        Binary meta-label (1 = primary correct, 0 = primary incorrect).
    """
    aligned = y_primary.index.intersection(y_barrier.index)
    yp = y_primary.loc[aligned]
    yb = y_barrier.loc[aligned]
    # Correct iff directions match AND neither is 0 (vertical timeout counts as wrong)
    correct = ((yp == 1) & (yb == 1)) | ((yp == -1) & (yb == -1))
    return correct.astype(int)


#: Which feature formulas a pre-fitted model was trained on. Column names alone
#: cannot tell (``ml.meta_bootstrap.check_feature_compatibility``), so change
#: this whenever a trained feature's formula changes: older backfill models are
#: then refused until retrained. "live_wilder_rsi": RSI_14 / RSI_2 are the live
#: Wilder RSI, and no feature is an EWMA GARCH_Vol, a price level or Vol_Ratio.
FEATURE_DEFINITIONS = "live_wilder_rsi"


def _measured_rows(X: pd.DataFrame) -> np.ndarray:
    """Boolean mask of the rows whose every feature is a finite number."""
    return np.isfinite(X.to_numpy(dtype=float)).all(axis=1)


class MetaLabeler(Model):
    """Binary LightGBM classifier predicting P(primary_signal_correct).

    Conforms to ``ml.models.base.Model`` ABC (fit/predict/save/load).

    Usage
    -----
    >>> labeler = MetaLabeler(signal_id="timeseries_momentum")
    >>> labeler.fit(X_train, y_primary, y_barrier)
    >>> proba = labeler.predict_proba_scalar(X_today)   # single float in [0,1]
    """

    def __init__(
        self,
        signal_id: str,
        lgbm_params: Optional[dict] = None,
        retrain_freq_days: int = 30,
    ):
        """
        Parameters
        ----------
        signal_id :
            String key matching the ``SignalModule.name`` (e.g., "timeseries_momentum").
        lgbm_params :
            Override any of the default LightGBM parameters.
        retrain_freq_days :
            Number of days after which ``needs_retrain()`` returns True.
        """
        self.signal_id = signal_id
        self.lgbm_params = {**_DEFAULT_META_PARAMS, **(lgbm_params or {})}
        self.retrain_freq_days = retrain_freq_days
        self._model = None
        self._feature_names: list[str] = []
        self._last_trained: Optional[datetime] = None
        self._n_train_samples: int = 0
        self._feature_definitions: Optional[str] = None

    # ── Model ABC implementation ──────────────────────────────────────────────

    def fit(
        self,
        X: pd.DataFrame,
        y: pd.Series,
        t1: Optional[pd.Series] = None,
    ) -> "MetaLabeler":
        """Train from a pre-built meta-label target.

        If ``y`` is already the binary meta-label (output of
        ``build_meta_label_target()``), call ``fit(X, meta_y)`` directly.
        If ``y`` is the primary signal series and you also have ``y_barrier``,
        use ``fit_from_primary(X, y_primary, y_barrier)`` instead.

        Parameters
        ----------
        X :
            Feature matrix (n_samples × n_features). Rows with any missing
            feature are dropped, never filled: ``predict_proba`` does not
            score such a row either.
        y :
            Binary meta-label (0 or 1).  Must be aligned with ``X``.
        t1 :
            Unused; present for Model ABC conformance.

        Returns
        -------
        self
        """
        try:
            import lightgbm as lgb
        except ImportError as exc:
            raise ImportError("lightgbm is required: pip install lightgbm") from exc

        common = X.index.intersection(y.index)
        X = X.loc[common].copy()
        y = y.loc[common].copy()

        # Drop rows with a NaN target or a missing feature
        valid = y.notna() & _measured_rows(X)
        X = X.loc[valid].astype(float)
        y = y.loc[valid]

        if len(X) < 30:
            logger.warning(
                "MetaLabeler[%s].fit: only %d samples (need ≥ 30). Skipping.",
                self.signal_id, len(X),
            )
            return self

        self._feature_names = list(X.columns)
        clf = lgb.LGBMClassifier(**self.lgbm_params)
        clf.fit(X, y.values.astype(int))
        self._model = clf
        self._last_trained = datetime.now()
        self._n_train_samples = len(X)
        logger.info(
            "MetaLabeler[%s] trained on %d samples. Features: %s",
            self.signal_id, len(X), self._feature_names,
        )
        return self

    def fit_from_primary(
        self,
        X: pd.DataFrame,
        y_primary: pd.Series,
        y_barrier: pd.Series,
    ) -> "MetaLabeler":
        """Convenience wrapper: builds meta-label target then calls fit().

        Filters out events where the primary signal was 0 (no opinion) before
        training, since the meta-model cannot learn from non-events.
        """
        meta_y = build_meta_label_target(y_primary, y_barrier)
        # Only train on events where the primary signal had a directional opinion
        active = y_primary.loc[y_primary != 0].index
        active = active.intersection(meta_y.index).intersection(X.index)
        return self.fit(X.loc[active], meta_y.loc[active])

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        """Return predicted class labels (0 or 1) for each row in X.

        Part of the Model ABC; prefer ``predict_proba_scalar`` for aggregator
        use (returns a single float rather than a full array).

        Returns
        -------
        np.ndarray of ints (0 or 1), shape (n_samples,).
        Ones if model has never been trained (neutral: assume correct).

        Raises ValueError if any row is missing a trained feature: a class
        label cannot say "unmeasured" (``predict_proba`` returns NaN).
        """
        if self._model is None:
            return np.ones(len(X), dtype=int)
        X = self._prepare_X(X)
        if not _measured_rows(X).all():
            raise ValueError(f"MetaLabeler[{self.signal_id}].predict: missing feature values.")
        return self._model.predict(X)

    def predict_proba(self, X: pd.DataFrame) -> np.ndarray:
        """Return P(primary_signal_correct) for each row in X.

        Returns
        -------
        np.ndarray of floats in [0, 1], shape (n_samples,). NaN (unmeasured)
        for a row missing any trained feature: the aggregator then leaves the
        meta-label composite unmeasured and a new entry is sized at 0. Such a
        gap was filled with 0.0 until 2026-12.
        All-ones array if model has not been trained.
        """
        if self._model is None:
            return np.ones(len(X), dtype=float)
        X = self._prepare_X(X)
        measured = _measured_rows(X)
        probas = np.full(len(X), np.nan)
        if measured.any():
            probas[measured] = self._model.predict_proba(X[measured])[:, 1]
        return probas

    def predict_proba_scalar(self, X: pd.DataFrame) -> float:
        """Mean P(primary_signal_correct) across rows of X (typically one row).

        This is the method called by MetaLabelerRegistry.get_proba().

        Returns 1.0 (neutral, no-op) if the model has not been trained, so
        position sizing is unchanged until a real model is available.
        NaN if a row is missing a trained feature.
        """
        if self._model is None:
            logger.debug(
                "MetaLabeler[%s].predict_proba_scalar: no model, returning 1.0.",
                self.signal_id,
            )
            return 1.0
        probas = self.predict_proba(X)
        return float(np.mean(probas)) if len(probas) > 0 else 1.0

    def _prepare_X(self, X: pd.DataFrame) -> pd.DataFrame:
        """The trained feature columns, in order, as floats. A missing column
        or value is NaN, never a fill."""
        if self._feature_names:
            X = X.reindex(columns=self._feature_names)
        return X.apply(pd.to_numeric, errors="coerce").astype(float)

    # ── Lifecycle helpers ─────────────────────────────────────────────────────

    def needs_retrain(self) -> bool:
        """True if the model has never been trained or is past its retrain window."""
        if self._last_trained is None:
            return True
        return (datetime.now() - self._last_trained).days >= self.retrain_freq_days

    @classmethod
    def from_fitted(
        cls,
        signal_id: str,
        model,
        feature_names: list[str],
        n_train_samples: int,
        *,
        lgbm_params: Optional[dict] = None,
        retrain_freq_days: int = 30,
        trained_at: Optional[datetime] = None,
    ) -> "MetaLabeler":
        """Wrap a pre-fitted sklearn/lightgbm classifier directly, stamped with
        the current ``FEATURE_DEFINITIONS``."""
        obj = cls(
            signal_id=signal_id,
            lgbm_params=lgbm_params,
            retrain_freq_days=retrain_freq_days,
        )
        obj._model = model
        obj._feature_names = feature_names
        obj._n_train_samples = n_train_samples
        obj._feature_definitions = FEATURE_DEFINITIONS
        obj._last_trained = trained_at or datetime.now()
        return obj

    # ── Persistence (overrides Model.save/load with signal_id stamping) ───────

    def save(self, path: Optional[Path] = None) -> Path:
        """Persist to ml/models/meta_<signal_id>_<YYYYMMDD>.pkl."""
        if path is None:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
            path = _MODELS_DIR / f"meta_{self.signal_id}_{stamp}.pkl"
        # Atomic: a crash mid-write must not leave a cut-off newest pickle.
        atomic_write_bytes(path, pickle.dumps(self))
        logger.info("MetaLabeler[%s] saved to %s", self.signal_id, path)
        return path

    @classmethod
    def load(cls, path: Path) -> "MetaLabeler":
        with open(path, "rb") as f:
            # Bandit B301: local model artifact this pipeline itself trained
            # and wrote, not externally-supplied data -- see ml/models/base.py.
            obj = pickle.load(f)  # nosec B301
        if not isinstance(obj, cls):
            raise TypeError(f"Loaded object is not MetaLabeler: {type(obj)}")
        # The pickle this object came from, so ml/meta_bootstrap.py can check
        # it is the artifact the registry row's deployable verdict was
        # measured on (sw074, 2026-11). Set on every load, never trusted
        # from the pickled state.
        obj._loaded_artifact_file = Path(path).name
        return obj

    @classmethod
    def load_latest(cls, signal_id: str, prefix: str = "meta") -> Optional["MetaLabeler"]:
        """Load the most recently saved model for ``signal_id``, or None.

        Only date-stamped ``<prefix>_<signal_id>_<YYYYMMDD>[_<HHMMSS>].pkl``
        files (plus the backfill bridge's ``<N>d_`` infix) are candidates, and
        the newest is chosen by the parsed date. The models dir also holds
        per-horizon ``meta_<signal_id>_<N>d.pkl`` pickles that unpickle to a bare
        sklearn classifier; those sort after any date lexically and previously
        made this raise "Loaded object is not MetaLabeler" every cycle.
        """
        path = latest_dated_pickle(
            _MODELS_DIR, f"{prefix}_{signal_id}", allow_horizon_tag=True
        )
        if path is None:
            return None
        return cls.load(path)


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

class MetaLabelerRegistry:
    """Maps ``signal_id -> MetaLabeler``, used by ``signals/aggregator.py``.

    The global singleton ``global_meta_registry`` is imported by the aggregator.
    Callers register trained MetaLabelers via ``register()``; the aggregator
    queries probabilities via ``get_proba()``.

    By default the registry is empty and ``get_proba()`` returns 1.0 (no-op),
    so the platform behaves identically to the pre-meta-label state until a real
    MetaLabeler is registered.
    """

    def __init__(self) -> None:
        self._labelers: dict[str, MetaLabeler] = {}

    def register(self, labeler: MetaLabeler) -> None:
        """Add or replace the MetaLabeler for a given signal_id."""
        self._labelers[labeler.signal_id] = labeler
        logger.info("MetaLabelerRegistry: registered '%s'.", labeler.signal_id)

    def unregister(self, signal_id: str) -> None:
        self._labelers.pop(signal_id, None)

    def has(self, signal_id: str) -> bool:
        return signal_id in self._labelers

    def get_proba(self, signal_id: str, features: pd.DataFrame) -> float:
        """Return P(primary_signal_correct) from the registered MetaLabeler.

        Parameters
        ----------
        signal_id :
            The ``SignalModule.name`` (e.g., "timeseries_momentum").
        features :
            A single-row DataFrame with at least the features the MetaLabeler
            was trained on; any extra columns are silently ignored.

        Returns
        -------
        float in [0, 1].  Returns 1.0 if no labeler registered for signal_id.
        NaN if a trained feature is missing or inference raised: an unmeasured
        probability, which the aggregator turns into an unmeasured (NaN)
        meta-label composite so a new entry is sized at 0 (operator decision,
        2026-11). It used to return 1.0, which bypassed the hard gate.
        """
        labeler = self._labelers.get(signal_id)
        if labeler is None:
            return 1.0
        try:
            return labeler.predict_proba_scalar(features)
        except Exception as exc:
            logger.warning(
                "MetaLabelerRegistry.get_proba[%s] raised %s — returning NaN (unmeasured).",
                signal_id, exc,
            )
            return float("nan")

    def __repr__(self) -> str:
        return f"MetaLabelerRegistry({list(self._labelers.keys())})"


# Module-level singleton imported by signals/aggregator.py
global_meta_registry = MetaLabelerRegistry()
