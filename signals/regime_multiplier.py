"""
InvestYo Quant Platform - HMM Regime Position-Sizing Multiplier
===================================================================
This module deliberately does NOT add directional alpha to the 0-100
scoring kernel -- its compute() always returns score=0.0, so it contributes
nothing to SignalAggregator's weighted-sum final_score regardless of its
configured weight. Its only job is to carry context.macro.hmm_risk_on_probability
(regime/hmm_regime.py's second opinion) through the existing
SignalModule/SignalAggregator plumbing so StrategyEngine can read it back out
of aggregator.aggregate()'s `outputs` dict (already returned for
introspection -- see signals/aggregator.py) and use it to MULTIPLY the final
Kelly Target, not add to score.

WHY NOT JUST A NEW STRATEGYENGINE PARAMETER?
-----------------------------------------------
Routing this through the signal registry (rather than threading
hmm_risk_on_probability as a separate ad-hoc argument) keeps a single,
auditable path by which macro/regime information reaches StrategyEngine,
consistent with how RSI(2) mean reversion's regime gate
(signals/rsi2_mean_reversion.py) and every other macro-aware behavior in this
codebase is wired through SignalContext.macro rather than bespoke parameters.

CONTRACT
---------
compute() returns SignalOutput(score=0.0, confidence=multiplier, ...) where
multiplier = hmm_risk_on_probability when it is a finite number, else NaN
(unmeasured). StrategyEngine reads outputs['regime_multiplier'].confidence and
passes it to sizing.position_sizer.size_position, which multiplies the Kelly
Target by it and sizes a NEW entry at 0 when it is NaN (operator decision,
2026-11: a missing HMM opinion is not a "yes"). Until 2026-11 a missing HMM
read as 1.0, i.e. full size. Exits, holds and RISK REDUCE do not use this
weight, so they are unaffected.
"""

from __future__ import annotations

import logging
import math

import pandas as pd

from signals.base import SignalModule, SignalContext, SignalOutput
from signals.registry import global_registry

logger = logging.getLogger(__name__)


class RegimeMultiplierSignal(SignalModule):
    """Carries the HMM risk_on_probability second opinion through the signal
    pipeline as a position-sizing multiplier, not a score contribution."""

    name = "regime_multiplier"
    required_features: list[str] = []

    def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
        hmm_p = getattr(context.macro, "hmm_risk_on_probability", None)
        try:
            multiplier = float(hmm_p) if hmm_p is not None else float("nan")
        except (TypeError, ValueError):
            multiplier = float("nan")

        if not math.isfinite(multiplier):
            return SignalOutput(
                score=0.0,
                confidence=float("nan"),
                explanation=(
                    "DETAIL: regime_multiplier: HMM unavailable this cycle; sizing multiplier "
                    "unmeasured (new entries sized at 0)."
                ),
            )

        return SignalOutput(
            score=0.0,
            confidence=multiplier,
            explanation=f"DETAIL: regime_multiplier: HMM risk_on_probability={multiplier:.3f} -> sizing multiplier={multiplier:.3f}.",
        )


# Auto-register
global_registry.register(RegimeMultiplierSignal())
