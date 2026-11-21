"""
InvestYo Quant Platform - Abstract Model Interface (qlib-style, no qlib dep)
=============================================================================
Mirrors Microsoft qlib's three-layer pattern (Data → Model → Strategy) WITHOUT
taking qlib as a dependency. All ML models in this platform implement Model so
the strategy layer can consume them through a uniform interface.

Reference: https://qlib.readthedocs.io/en/latest/component/model.html

Concrete implementations:
  - ml.lgbm_ranker.LGBMCrossSectionalRanker  (cross-sectional LambdaRank)
  - ml.meta_labeling.MetaLabeler              (binary meta-label classifier)
"""

from __future__ import annotations

import logging
import pickle
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


def latest_dated_pickle(
    directory: Path,
    stem_prefix: str,
    *,
    allow_horizon_tag: bool = False,
) -> Optional[Path]:
    """Newest ``<stem_prefix>_<YYYYMMDD>[_<HHMMSS>].pkl`` in ``directory``, or None.

    Only files whose suffix after ``stem_prefix + "_"`` is a real date stamp
    qualify (``allow_horizon_tag`` additionally tolerates the backfill bridge's
    ``<N>d_`` infix). Per-horizon diagnostic pickles such as
    ``meta_<id>_90d.pkl``, ``<prefix>_<other_id>_<date>.pkl`` and
    ``lgbm_latest.pkl`` never match, so lexical glob order can no longer pick a
    non-model file. Newest is chosen by the parsed (date, time), not by name
    order. Fails closed: a missing/unreadable directory or no match is None and
    this never raises for a stray file name.
    """
    horizon = r"(?:\d+d_)?" if allow_horizon_tag else ""
    pattern = re.compile(
        re.escape(f"{stem_prefix}_") + horizon + r"(\d{8})(?:_(\d{6}))?\.pkl"
    )
    best_key = None
    best_path: Optional[Path] = None
    try:
        entries = list(Path(directory).iterdir())
    except OSError as exc:
        logger.warning("latest_dated_pickle: cannot list %s (%s)", directory, exc)
        return None
    for entry in entries:
        m = pattern.fullmatch(entry.name)
        if m is None:
            continue
        key = (m.group(1), m.group(2) or "000000", entry.name)
        if best_key is None or key > best_key:
            best_key, best_path = key, entry
    return best_path


class Model(ABC):
    """Uniform interface for all ML models in the InvestYo platform.

    Three obligatory methods mirror qlib's model contract:
      fit(X, y, t1)   — train (t1 = event end times for CPCV purging)
      predict(X)      — return point predictions as an ndarray
      save(path)      — persist to disk
      load(path)      — class-method that reconstructs from disk

    Concrete models may add domain-specific methods (e.g.,
    ``predict_score``, ``predict_proba_scalar``) alongside these.
    """

    @abstractmethod
    def fit(
        self,
        X: pd.DataFrame,
        y: pd.Series,
        t1: Optional[pd.Series] = None,
    ) -> "Model":
        """Train the model.

        Parameters
        ----------
        X :
            Feature matrix. Index = date or (date, ticker) MultiIndex.
        y :
            Target vector, aligned with X.
        t1 :
            Event end times (for Purged-CV embargo logic). Optional.

        Returns
        -------
        self
        """

    @abstractmethod
    def predict(self, X: pd.DataFrame) -> np.ndarray:
        """Generate predictions on new data.

        Parameters
        ----------
        X :
            Feature matrix (same columns as training X).

        Returns
        -------
        np.ndarray, shape (n_samples,).
        """

    def save(self, path: Path) -> None:
        """Pickle self to ``path``."""
        with open(path, "wb") as f:
            pickle.dump(self, f)

    @classmethod
    def load(cls, path: Path) -> "Model":
        """Reconstruct a Model from a pickle file.

        Raises TypeError if the loaded object is not the expected class.
        """
        with open(path, "rb") as f:
            # Bandit B301: loads a model artifact this same training pipeline
            # wrote to local disk (LOCAL_DATA_ROOT), not externally-supplied
            # data -- same convention as ml/lgbm_ranker.py, ml/meta_labeling.py,
            # and ml/options_meta_labeler.py's own model-persistence loaders.
            obj = pickle.load(f)  # nosec B301
        if not isinstance(obj, cls):
            raise TypeError(f"Expected {cls.__name__}, got {type(obj).__name__}")
        return obj
