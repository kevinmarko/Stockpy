"""
InvestYo Quant Platform - Dividend Quality Signal Module
======================================================
Phase 3: Handles dividend yield checks and sustainability warning gates.

Missing data is not evidence (CONSTRAINT #4). Inputs and their states:

* ``dividend_yield`` -- NaN/None = not reported: the module excludes itself
  (0, "dividend yield not reported"). A MEASURED 0.0 is a non-payer and
  scores 0 silently, exactly as before.
* ``is_dividend_sustainable`` (``FundamentalDataDTO.is_dividend_sustainable``)
  is tri-state: True -> +10, False -> -25 yield-trap warning, None/NaN
  (payout ratio not reported) -> 0, "sustainability unknown".

A negative payout ratio (a payer with negative earnings: ARR, DX, MFA, RWT,
KRO in 2026-11) is False -> -25; before 2026-11 it read as "Sustainable +10"
because ``payout < 0.75`` holds for any negative number. See
docs/signals/dividend_quality.md.
"""

import math

import numpy as np
import pandas as pd
from signals.base import SignalModule, SignalContext, SignalOutput
from signals.registry import global_registry

SUSTAINABLE_EXPLANATION = "+10pts: Sustainable Dividend"
TRAP_EXPLANATION = (
    "-25pts: Yield Trap Warning (payout ratio over the sustainable limit, or negative earnings)\n"
    "WARNING: Dividend Sustainability Failure"
)
UNKNOWN_SUSTAINABILITY_EXPLANATION = (
    "0pts: Dividend sustainability unknown (payout ratio not reported)"
)
YIELD_NOT_REPORTED_EXPLANATION = "0pts: Dividend yield not reported"


from numeric_utils import finite_or_nan as _finite_or_nan  # shared finite-number helper (one implementation; 2026-11-19)


def _sustainability_flag(value) -> float:
    """Tri-state -> 1.0 (sustainable) / 0.0 (not) / NaN (unknown)."""
    if value is None:
        return float("nan")
    if isinstance(value, (bool, np.bool_)):
        return 1.0 if value else 0.0
    f = _finite_or_nan(value)
    if math.isnan(f):
        return float("nan")
    return 1.0 if f != 0 else 0.0


class DividendQualitySignal(SignalModule):
    name = "dividend_quality"
    required_features = []

    def is_missing_input(self, ticker: str, output: SignalOutput) -> bool:
        """Yield not reported, or a payer whose payout ratio was not reported
        (``SignalModule.is_missing_input``). A measured 0% yield stays a real 0."""
        return str(getattr(output, "explanation", "")) in (
            YIELD_NOT_REPORTED_EXPLANATION, UNKNOWN_SUSTAINABILITY_EXPLANATION,
        )

    def compute_vectorized(self, df: pd.DataFrame, context: SignalContext) -> pd.DataFrame:
        # Absent columns mean "not reported" (NaN), never 0.0 / False: a
        # False default used to score -25 "yield trap" for every payer.
        div_yield = pd.to_numeric(
            df.get("dividend_yield", pd.Series(np.nan, index=df.index)), errors="coerce"
        ).astype(float)
        div_yield = div_yield.where(np.isfinite(div_yield))
        # True/False/1/0 -> 1.0/0.0; None/NaN -> NaN (unknown).
        sust = pd.to_numeric(
            df.get("is_dividend_sustainable", pd.Series(np.nan, index=df.index)).astype(object),
            errors="coerce",
        ).astype(float)
        sust = sust.where(sust.isna(), (sust != 0).astype(float))
        
        score = pd.Series(0.0, index=df.index)
        exps = pd.Series("", index=df.index)
        
        has_div = div_yield > 0
        
        # Sustainable
        sustainable = has_div & (sust == 1.0)
        score[sustainable] = 10.0 / 25.0
        exps[sustainable] = SUSTAINABLE_EXPLANATION
        
        # Yield Trap
        trap = has_div & (sust == 0.0)
        score[trap] = -25.0 / 25.0
        exps[trap] = TRAP_EXPLANATION

        # Payer whose payout ratio was not reported: excluded, disclosed.
        exps[has_div & sust.isna()] = UNKNOWN_SUSTAINABILITY_EXPLANATION
        # Yield not reported: excluded, disclosed (a measured 0.0 stays silent).
        exps[div_yield.isna()] = YIELD_NOT_REPORTED_EXPLANATION
        
        return pd.DataFrame({
            "score": score,
            "confidence": 1.0,
            "explanation": exps,
            "meta_label_proba": 1.0
        }, index=df.index)

    def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
        fundamentals = context.fundamentals
        points = 0.0
        exps = []

        if fundamentals is not None:
            div_yield = _finite_or_nan(fundamentals.dividend_yield)
            if math.isnan(div_yield):
                exps.append(YIELD_NOT_REPORTED_EXPLANATION)
            elif div_yield > 0:
                flag = _sustainability_flag(fundamentals.is_dividend_sustainable)
                if math.isnan(flag):
                    exps.append(UNKNOWN_SUSTAINABILITY_EXPLANATION)
                elif flag == 1.0:
                    exps.append(SUSTAINABLE_EXPLANATION)
                    points += 10.0
                else:
                    exps.append(TRAP_EXPLANATION)
                    points -= 25.0

        # Normalization (Max absolute adjustment is 25.0)
        weight = 25.0
        score = points / weight
        explanation = "\n".join(exps)
        
        return SignalOutput(score=score, confidence=1.0, explanation=explanation)


# Auto-register module
global_registry.register(DividendQualitySignal())
