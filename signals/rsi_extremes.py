"""
InvestYo Quant Platform - RSI Extremes Signal Module
====================================================
Phase 4B: Scores overbought (>70) and oversold (<30) RSI levels.
"""

import pandas as pd
from signals.base import SignalModule, SignalContext, SignalOutput
from signals.registry import global_registry


# Disclosed when RSI was not reported: the 0.0 is an exclusion, not a
# measured neutral RSI (read by is_missing_input).
RSI_NOT_REPORTED_EXPLANATION = "0pts: RSI not reported"


class RSIExtremesSignal(SignalModule):
    name = "rsi_extremes"
    required_features = []

    def is_missing_input(self, ticker: str, output: SignalOutput) -> bool:
        """RSI not reported: the 0.0 is a placeholder, not a score (``SignalModule.is_missing_input``)."""
        return str(getattr(output, "explanation", "")) == RSI_NOT_REPORTED_EXPLANATION

    def compute_vectorized(self, df: pd.DataFrame, context: SignalContext) -> pd.DataFrame:
        points = pd.Series(0.0, index=df.index)
        exps = pd.Series(RSI_NOT_REPORTED_EXPLANATION, index=df.index)

        if "rsi" in df.columns:
            rsi_val = df["rsi"]
            valid = rsi_val.notna()
            exps[valid] = ""

            cond_low = valid & (rsi_val < 30)
            cond_high = valid & (rsi_val > 70)
            
            points[cond_low] = 20.0
            exps[cond_low] = "+20pts: RSI < 30 (Mean Reversion)"
            
            points[cond_high] = -20.0
            exps[cond_high] = "-20pts: RSI > 70 (Overbought)"
            
        score = points / 20.0
        return pd.DataFrame({
            "score": score,
            "confidence": 1.0,
            "explanation": exps,
            "meta_label_proba": 1.0
        }, index=df.index)

    def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
        rsi = row.get("rsi")
        points = 0.0
        exps = []

        if rsi is None or pd.isna(rsi):
            exps.append(RSI_NOT_REPORTED_EXPLANATION)
        else:
            if rsi < 30:
                exps.append("+20pts: RSI < 30 (Mean Reversion)")
                points += 20.0
            elif rsi > 70:
                exps.append("-20pts: RSI > 70 (Overbought)")
                points -= 20.0

        # Normalization (Max absolute adjustment is 20.0)
        weight = 20.0
        score = points / weight
        explanation = "\n".join(exps)
        
        return SignalOutput(score=score, confidence=1.0, explanation=explanation)


# Auto-register module
global_registry.register(RSIExtremesSignal())
