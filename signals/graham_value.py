"""
InvestYo Quant Platform - Graham Value Signal Module
===================================================
Phase 3: Graham Intrinsic Value relative valuation scoring.

Missing data is not negative evidence (CONSTRAINT #4). The Graham number
(``FundamentalDataDTO.graham_number``) has three distinct states and this
module scores each differently:

* positive -> +15 undervalued (Graham > price) or -10 overvalued;
* ``0.0`` -> a MEASURED non-positive EPS or book value: -5 "No Intrinsic
  Graham Value possible" (a real loss-maker earns no valuation credit);
* NaN / missing -> EPS or book value was not reported (fetch failure, ETF,
  fund): 0 "unavailable" -- the module excludes itself (the aggregator does
  not renormalize, so 0 is exactly "no contribution").

Before 2026-11 a missing Graham number was coerced to 0.0 upstream and scored
-5 like a real negative-EPS name (13 of 23 paper entry snapshots, 7 of them
names with positive EPS and book value on record: MS, AMAT, AM, MPC, AMD,
SITM, PACH). See docs/signals/graham_value.md.
"""

import math

import numpy as np
import pandas as pd
from signals.base import SignalModule, SignalContext, SignalOutput
from signals.registry import global_registry

UNAVAILABLE_EXPLANATION = "0pts: Graham value unavailable (EPS or book value not reported)"
# A positive Graham number with no current price to compare it to: the 0.0 is
# an exclusion, not a measured valuation (read by is_missing_input).
PRICE_UNAVAILABLE_EXPLANATION = "0pts: Graham value not compared (current price not reported)"


from numeric_utils import finite_or_nan as _graham_or_nan  # shared finite-number helper (one implementation; 2026-11-19)


class GrahamValueSignal(SignalModule):
    name = "graham_value"
    required_features = ["current_price"]

    def is_missing_input(self, ticker: str, output: SignalOutput) -> bool:
        """The not-reported branches (``SignalModule.is_missing_input``): no
        Graham number, or no current price to compare a positive one to. The
        0.0 is an exclusion, not a measured valuation."""
        return str(getattr(output, "explanation", "")) in (
            UNAVAILABLE_EXPLANATION, PRICE_UNAVAILABLE_EXPLANATION,
        )

    def compute_vectorized(self, df: pd.DataFrame, context: SignalContext) -> pd.DataFrame:
        current_price = df["current_price"]
        # Column absent -> every row "unavailable" (NaN), never 0.0 (which
        # would score -5 "no Graham value" for the whole universe).
        graham_val = pd.to_numeric(
            df.get("graham_number", pd.Series(np.nan, index=df.index)), errors="coerce"
        ).astype(float)
        graham_val = graham_val.where(np.isfinite(graham_val))
        
        score = pd.Series(0.0, index=df.index)
        exps = pd.Series("", index=df.index)
        
        measured = graham_val.notna()
        valid_graham = measured & (graham_val > 0)
        
        # Undervalued
        undervalued = valid_graham & (graham_val > current_price)
        score[undervalued] = 15.0 / 15.0
        exps[undervalued] = "+15pts: Undervalued vs Graham ($" + graham_val[undervalued].round(2).astype(str) + ")\nDETAIL: Value Anchor Met"
        
        # Overvalued
        overvalued = valid_graham & (graham_val <= current_price)
        score[overvalued] = -10.0 / 15.0
        exps[overvalued] = "-10pts: Overvalued vs Graham ($" + graham_val[overvalued].round(2).astype(str) + ")"
        
        # No Graham: a MEASURED non-positive EPS/book value (graham 0.0).
        no_graham = measured & ~valid_graham
        score[no_graham] = -5.0 / 15.0
        exps[no_graham] = "-5pts: No Intrinsic Graham Value possible"

        # Not reported: excluded (score 0), disclosed.
        exps[~measured] = UNAVAILABLE_EXPLANATION
        # A positive Graham number but no price: neither comparison fired
        # (NaN compares False), so score 0 -- disclosed, not silent.
        exps[valid_graham & current_price.isna()] = PRICE_UNAVAILABLE_EXPLANATION
        
        return pd.DataFrame({
            "score": score,
            "confidence": 1.0,
            "explanation": exps,
            "meta_label_proba": 1.0
        }, index=df.index)

    def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
        current_price = row["current_price"]
        fundamentals = context.fundamentals
        graham_val = _graham_or_nan(
            fundamentals.graham_number if fundamentals is not None else None
        )
        points = 0.0
        exps = []
        if math.isnan(graham_val):
            exps.append(UNAVAILABLE_EXPLANATION)
        elif graham_val > 0:
            if pd.isna(current_price):
                exps.append(PRICE_UNAVAILABLE_EXPLANATION)
            elif graham_val > current_price:
                exps.append(f"+15pts: Undervalued vs Graham (${graham_val:.2f})")
                exps.append("DETAIL: Value Anchor Met")
                points += 15.0
            else:
                exps.append(f"-10pts: Overvalued vs Graham (${graham_val:.2f})")
                points -= 10.0
        else:
            exps.append("-5pts: No Intrinsic Graham Value possible")
            points -= 5.0

        # Normalization (Max absolute adjustment is 15.0)
        weight = 15.0
        score = points / weight
        explanation = "\n".join(exps)
        
        return SignalOutput(score=score, confidence=1.0, explanation=explanation)


# Auto-register module
global_registry.register(GrahamValueSignal())
