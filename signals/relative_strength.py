"""
InvestYo Quant Platform - Relative Strength Signal Module
=========================================================
Phase 4B: Scores relative strength/underperformance compared to the S&P 500.
"""

import numpy as np
import pandas as pd
from signals.base import SignalModule, SignalContext, SignalOutput
from signals.registry import global_registry


# Disclosed when relative strength was not reported: the 0.0 is an exclusion,
# not a measured reading (read by is_missing_input).
RS_NOT_REPORTED_EXPLANATION = "0pts: Relative strength vs S&P 500 not reported"


class RelativeStrengthSignal(SignalModule):
    name = "relative_strength"
    required_features = []

    def is_missing_input(self, ticker: str, output: SignalOutput) -> bool:
        """Relative strength not reported: the 0.0 is a placeholder (``SignalModule.is_missing_input``)."""
        return str(getattr(output, "explanation", "")) == RS_NOT_REPORTED_EXPLANATION

    def compute_vectorized(self, df: pd.DataFrame, context: SignalContext) -> pd.DataFrame:
        # When the column is absent, fall back to NaN (never a fabricated 0.0)
        # so `valid = rs.notna()` correctly excludes every row -- matching the
        # scalar compute()'s neutral/no-score behavior for the same missing-
        # column case, instead of a fabricated full bearish (-1.0) reading.
        rs = df.get("relative_strength", pd.Series(np.nan, index=df.index))
        
        score = pd.Series(0.0, index=df.index)
        exps = pd.Series("", index=df.index)
        
        valid = rs.notna()
        exps[~valid] = RS_NOT_REPORTED_EXPLANATION

        up = valid & (rs > 0)
        score[up] = 10.0 / 10.0
        exps[up] = "+10pts: Outperforming S&P 500 (RS: " + rs[up].round(2).astype(str) + ")"
        
        down = valid & (rs <= 0)
        score[down] = -10.0 / 10.0
        exps[down] = "-10pts: Underperforming S&P 500 (RS: " + rs[down].round(2).astype(str) + ")"
        
        return pd.DataFrame({
            "score": score,
            "confidence": 1.0,
            "explanation": exps,
            "meta_label_proba": 1.0
        }, index=df.index)

    def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
        relative_strength = row.get("relative_strength")
        points = 0.0
        exps = []

        if relative_strength is None or pd.isna(relative_strength):
            exps.append(RS_NOT_REPORTED_EXPLANATION)
        else:
            if relative_strength > 0:
                exps.append(f"+10pts: Outperforming S&P 500 (RS: {relative_strength:.2f})")
                points += 10.0
            else:
                exps.append(f"-10pts: Underperforming S&P 500 (RS: {relative_strength:.2f})")
                points -= 10.0

        # Normalization (Max absolute adjustment is 10.0)
        weight = 10.0
        score = points / weight
        explanation = "\n".join(exps)
        
        return SignalOutput(score=score, confidence=1.0, explanation=explanation)


# Auto-register module
global_registry.register(RelativeStrengthSignal())
