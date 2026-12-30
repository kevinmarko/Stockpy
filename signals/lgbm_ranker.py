"""
InvestYo Quant Platform - LightGBM Cross-Sectional Ranker SignalModule
=======================================================================
Thin wrapper around ml/lgbm_ranker.LGBMCrossSectionalRanker that plugs into
the two-phase hook pattern used by all cross-sectional signals.

Two-phase:
  pre_compute(universe_df, context)  — scores today's cross-section and stores
                                       per-ticker rank in context.lgbm_scores.
  compute(row, context)              — maps stored rank to [-1, +1] signal score.

Weight is defined solely by settings.SIGNAL_WEIGHTS["lgbm_ranker"] (SignalAggregator
never reads a per-module default) — kept at 0.0 while the persisted model remains
non-deployable per ml/registry.yaml (cpcv_dsr far below the 0.95 gate). This module
NEVER overrides the rules-based signal stack; it is one input among many to
SignalAggregator.aggregate().

Monthly retraining is the *caller's* responsibility (main_orchestrator.py or a
scheduled job); this module just loads the latest persisted model.  If no model
has been trained yet (or it is not deployable, or the feature build / predict
fails), ``context.lgbm_scores`` stays EMPTY -- it only ever holds ranks a real
model predicted -- and ``compute()`` scores every ticker a neutral 0.0.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd

from signals.base import SignalContext, SignalModule, SignalOutput
from signals.registry import global_registry

logger = logging.getLogger("Signals.LGBMRanker")

_NAME = "lgbm_ranker"

# Log the "not deployable" neutral fallback once per process, not once per cycle.
_NON_DEPLOYABLE_LOGGED = False


def _registry_deployable() -> bool:
    """True only when ml/registry.yaml marks ``lgbm_ranker`` ``deployable: true``.

    Reuses the meta-labeler bootstrap's reader (``ml.meta_bootstrap._is_deployable``)
    and fails CLOSED: an unreadable registry, a missing row, a non-bool flag, no
    saved pickle, or a newest pickle that is not the row's ``artifact_file`` all
    resolve to False.
    """
    try:
        from ml.lgbm_ranker import _MODELS_DIR
        from ml.meta_bootstrap import _is_deployable
        from ml.models.base import latest_dated_pickle
        from ml.registry_io import load_registry

        # The row's verdict covers only the pickle it was measured on, so
        # name the pickle load_latest() will pick. Without it _is_deployable
        # compared the row's artifact_file with None and a passing model
        # could never contribute.
        path = latest_dated_pickle(_MODELS_DIR, "lgbm")
        if path is None:
            return False
        return bool(_is_deployable(_NAME, load_registry(), path.name)[0])
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.info("LGBMRankerSignal: registry unreadable (%s); treating as non-deployable.", exc)
        return False


def _finite_rank(value: Any) -> bool:
    """A predicted rank counts as measured only when it is a finite number."""
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


class LGBMRankerSignal(SignalModule):
    """Cross-sectional LightGBM ranker signal module (weight from settings.SIGNAL_WEIGHTS)."""

    name = _NAME

    # Tickers a deployable model actually predicted (a finite rank) in the
    # last pre_compute. Every other ticker's compute() is the neutral 0.5
    # fallback (0.0 score), a placeholder: is_missing_input reads this.
    # Reset at the top of every pre_compute, so a stale cycle never leaks.
    _measured_tickers: frozenset = frozenset()
    # Why the last pre_compute measured nothing (None: it measured, or it has
    # not run). Disclosed by unscored_reason() to the module paper sleeves.
    _unscored_reason: Optional[str] = None

    def unscored_reason(self) -> Optional[str]:
        """Why the last pre_compute predicted no ticker, or None
        (``SignalModule.unscored_reason``)."""
        return self._unscored_reason

    def is_missing_input(self, ticker: str, output: SignalOutput) -> bool:
        """True unless a real model predicted ``ticker`` this cycle
        (``SignalModule.is_missing_input``): not deployable, no model, a
        failed feature build or predict, a missing ticker and a NaN rank all
        fall back to rank 0.5, which is not a score."""
        return str(ticker) not in self._measured_tickers

    def pre_compute(self, universe_df: pd.DataFrame, context: SignalContext) -> None:
        """Score the full cross-section using the latest persisted LGBMRanker.

        Stores results in context.lgbm_scores: {ticker -> rank_pct ∈ [0,1]},
        holding only finite ranks a deployable model actually predicted. When
        nothing was measured (not deployable, no model, a failed feature build
        or predict) the dict stays EMPTY: it used to be filled with a
        placeholder 0.5 for every ticker, which read as model output
        (CONSTRAINT #4; signals sweep P7). compute() still scores a missing
        ticker as rank 0.5 -> 0.0, so per-ticker output is unchanged.
        """
        global _NON_DEPLOYABLE_LOGGED

        context.lgbm_scores = {}
        self._measured_tickers = frozenset()
        self._unscored_reason = None

        if universe_df.empty:
            self._unscored_reason = "empty universe"
            return

        # Key the cross-section by ticker. Both production callers pass a
        # RangeIndex frame with a ``Symbol`` column (the pipeline's
        # dashboard_df, advisory_inputs' pd.DataFrame(rows)), while compute()
        # looks a ticker up by its Symbol and build_pit_feature_matrix expects
        # a ticker index. Keyed by row number, every lookup missed and the
        # module scored a neutral 0.5 rank for every ticker
        # (docs/known_issues/lgbm_ranker_signal_range_index_keys_2026_11.md).
        if "Symbol" in universe_df.columns:
            universe_df = universe_df.set_index(
                universe_df["Symbol"].astype(str).to_numpy(), drop=False
            )

        # A non-deployable model must not move scores (CONSTRAINT #6, fail closed):
        # skip the feature build and predict entirely and stay neutral.
        if not _registry_deployable():
            self._unscored_reason = (
                "lgbm_ranker model is not deployable per ml/registry.yaml "
                "(deployability gate not met): no predictions"
            )
            if not _NON_DEPLOYABLE_LOGGED:
                _NON_DEPLOYABLE_LOGGED = True
                logger.info(
                    "LGBMRankerSignal.pre_compute: lgbm_ranker is not deployable per "
                    "ml/registry.yaml; contributing neutral scores (no feature build, no predict)."
                )
            return

        from ml.lgbm_ranker import LGBMCrossSectionalRanker
        from ml.feature_engineering import build_pit_feature_matrix

        try:
            ranker = LGBMCrossSectionalRanker.load_latest()
        except Exception as exc:
            # Shipping without a trained LGBM model is the documented default
            # state (ml/registry.yaml: deployable=false) — INFO, not WARNING,
            # so this never spams the per-cycle logs on a vanilla deployment.
            logger.info(
                "LGBMRankerSignal.pre_compute: no persisted model available "
                "(%s); contributing neutral scores this cycle.", exc,
            )
            ranker = None

        # No model → neutral for the whole cross-section; skip the (wasted)
        # feature build entirely.
        if ranker is None:
            self._unscored_reason = "no persisted lgbm_ranker model could be loaded"
            return

        vix = getattr(getattr(context, "macro", None), "vix", None)

        try:
            feat_df = build_pit_feature_matrix(
                universe_df,
                as_of_date=getattr(context, "as_of_date", None),
                macro_vix=vix,
            )
        except Exception as exc:
            logger.warning("LGBMRankerSignal.pre_compute: feature build failed: %s. Neutral.", exc)
            self._unscored_reason = f"feature build failed ({type(exc).__name__})"
            return

        try:
            scores = ranker.predict_score(feat_df)
            # Only finite ranks are measurements: a NaN/inf rank is dropped,
            # so the dict's keys are exactly _measured_tickers.
            measured = {t: v for t, v in scores.to_dict().items() if _finite_rank(v)}
        except Exception as exc:
            logger.warning("LGBMRankerSignal.pre_compute: predict_score failed: %s. Neutral.", exc)
            self._unscored_reason = f"predict failed ({type(exc).__name__})"
            return
        context.lgbm_scores = measured
        self._measured_tickers = frozenset(str(t) for t in measured)
        if not measured:
            self._unscored_reason = "the model predicted no finite rank this cycle"

    def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
        """Map pre-computed rank percentile to [-1, +1] signal score."""
        ticker = str(row.get("Symbol", row.name if hasattr(row, "name") else ""))
        lgbm_scores: dict = getattr(context, "lgbm_scores", {})
        rank = lgbm_scores.get(ticker, 0.5)

        if rank != rank:  # NaN guard
            rank = 0.5

        # Linear map: rank 1.0 -> +1.0, rank 0.0 -> -1.0
        score = 2.0 * (float(rank) - 0.5)
        score = float(np.clip(score, -1.0, 1.0))

        return SignalOutput(
            score=score,
            confidence=1.0,
            explanation=f"LGBM cross-sectional rank={rank:.3f}",
        )


# Auto-register module (one input among many to SignalAggregator.aggregate();
# contributes nothing to final_score while settings.SIGNAL_WEIGHTS["lgbm_ranker"]
# is 0.0 — see the module docstring for the deployability gate that governs it).
global_registry.register(LGBMRankerSignal())
