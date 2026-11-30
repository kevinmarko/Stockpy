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

BEAR-REGIME SIZE-DOWN FLOOR (operator, 2026-11-23)
---------------------------------------------------
With settings.HMM_REGIME_GATE_MODE == "size_down" (the default) a finite
multiplier is floored at settings.HMM_BEAR_MIN_SIZE_MULTIPLIER (0.25), so a
BUY that clears every other gate in a bear regime trades at a reduced size
instead of a size rounded to nothing (risk-on 0.015 used to mean x0.015).
bear_sizing_multiplier() below is the ONE formula; engine/advisory.py calls it
too. NaN stays NaN in both modes (fail closed: no HMM reading, no new entry).
"block" mode keeps the raw probability.
"""

from __future__ import annotations

import logging
import math

import pandas as pd

from signals.base import SignalModule, SignalContext, SignalOutput
from signals.registry import global_registry

logger = logging.getLogger(__name__)


def bear_sizing_multiplier(p, cfg=None) -> float:
    """The regime sizing multiplier for HMM risk-on probability ``p``.

    ``size_down`` mode: ``max(HMM_BEAR_MIN_SIZE_MULTIPLIER, p)`` for a finite
    ``p``. ``block`` mode: ``p`` unchanged. A missing or non-finite ``p``
    returns NaN in both modes (callers size a new entry at 0 on NaN).
    The result is clamped to [0, 1] after the finiteness check (a NaN never
    reaches a clamp). ``cfg`` defaults to the live ``settings`` singleton.
    """
    try:
        value = float(p) if p is not None else float("nan")
    except (TypeError, ValueError):
        value = float("nan")
    if not math.isfinite(value):
        return float("nan")
    value = min(1.0, max(0.0, value))
    if cfg is None:
        from settings import settings as cfg  # lazy: keep import light
    if getattr(cfg, "HMM_REGIME_GATE_MODE", "block") != "size_down":
        return value
    try:
        floor = float(getattr(cfg, "HMM_BEAR_MIN_SIZE_MULTIPLIER", 0.0))
    except (TypeError, ValueError):
        floor = 0.0
    if not math.isfinite(floor):
        floor = 0.0
    floor = min(1.0, max(0.0, floor))
    return max(floor, value)


class RegimeMultiplierSignal(SignalModule):
    """Carries the HMM risk_on_probability second opinion through the signal
    pipeline as a position-sizing multiplier, not a score contribution."""

    name = "regime_multiplier"
    required_features: list[str] = []
    sleeve_note = (
        "regime_multiplier is a sizing overlay: its score is always 0.0 by design "
        "(it carries the HMM multiplier in confidence), so it never ranks names"
    )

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

        sized = bear_sizing_multiplier(multiplier)
        if sized > multiplier:
            explanation = (
                f"DETAIL: regime_multiplier: HMM risk_on_probability={multiplier:.3f} -> "
                f"sizing multiplier={sized:.3f} (bear-regime size-down floor)."
            )
        else:
            explanation = (
                f"DETAIL: regime_multiplier: HMM risk_on_probability={multiplier:.3f} -> "
                f"sizing multiplier={sized:.3f}."
            )
        return SignalOutput(score=0.0, confidence=sized, explanation=explanation)


# Auto-register
global_registry.register(RegimeMultiplierSignal())
