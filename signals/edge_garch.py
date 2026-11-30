"""
InvestYo Quant Platform - Edge GARCH Signal Module
==================================================
Phase 4D: Scores mathematical edge ratio and GARCH tail-risk volatility.
"""

import numpy as np
import pandas as pd
from signals.base import SignalModule, SignalContext, SignalOutput
from signals.registry import global_registry


# Disclosed when neither a usable edge ratio (finite and > 0, the module's own
# test) nor a GARCH volatility was reported: the 0.0 is an exclusion, not a
# measured profile (read by is_missing_input). One input usable is a real
# (partial) reading and stays silent.
EDGE_GARCH_NOT_REPORTED_EXPLANATION = "0pts: Edge ratio and GARCH volatility not reported"


class EdgeGarchSignal(SignalModule):
    name = "edge_garch"
    required_features = []
    sleeve_note = (
        "edge_garch is mostly a risk penalty: it scores positive only for an edge "
        "ratio >= 1.2 without extreme GARCH volatility, so its sleeve trades only "
        "on such names"
    )

    def is_missing_input(self, ticker: str, output: SignalOutput) -> bool:
        """Neither input usable: the 0.0 is a placeholder (``SignalModule.is_missing_input``)."""
        return str(getattr(output, "explanation", "")) == EDGE_GARCH_NOT_REPORTED_EXPLANATION

    def compute_vectorized(self, df: pd.DataFrame, context: SignalContext) -> pd.DataFrame:
        # An absent column is "not measured" (NaN), never a fabricated 0.0
        # (CONSTRAINT #4). Decision-identical to the old 0.0 default: edge
        # scores only notna() & > 0.0 (0.0 fails "> 0.0", NaN fails notna()),
        # and garch scores only notna() & > 0.40 (0.0 fails "> 0.40", NaN
        # fails notna()) -- both defaults land in the "no points, no text"
        # branch. Pinned by tests/test_scoring_signals.py
        # (TestEdgeGarchAbsentColumns).
        edge_ratio = df.get("edge_ratio", pd.Series(np.nan, index=df.index, dtype=float))
        garch_vol = df.get("garch_vol", pd.Series(np.nan, index=df.index, dtype=float))
        
        score = pd.Series(0.0, index=df.index)
        exps = pd.Series("", index=df.index)
        
        valid_edge = edge_ratio.notna() & (edge_ratio > 0.0)
        strong = valid_edge & (edge_ratio >= 1.2)
        score[strong] += 15.0
        exps[strong] = "+15pts: Strong Mathematical Edge (" + edge_ratio[strong].round(2).astype(str) + ")"
        
        weak = valid_edge & (edge_ratio < 0.8)
        score[weak] -= 15.0
        exps[weak] = "-15pts: Negative Mathematical Edge (" + edge_ratio[weak].round(2).astype(str) + ")"
        
        valid_garch = garch_vol.notna()
        high_vol = valid_garch & (garch_vol > 0.40)
        score[high_vol] -= 20.0
        
        garch_msg = "-20pts: Extreme GARCH Volatility (" + (garch_vol[high_vol] * 100).round(1).astype(str) + "%) - High Tail Risk"
        has_exp = exps != ""
        exps[high_vol & has_exp] += "\n" + garch_msg
        exps[high_vol & ~has_exp] = garch_msg
        
        exps[~valid_edge & ~valid_garch] = EDGE_GARCH_NOT_REPORTED_EXPLANATION

        score /= 35.0
        
        return pd.DataFrame({
            "score": score,
            "confidence": 1.0,
            "explanation": exps,
            "meta_label_proba": 1.0
        }, index=df.index)

    def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
        edge_ratio = row.get("edge_ratio")
        garch_vol = row.get("garch_vol")
        points = 0.0
        exps = []

        if edge_ratio is not None and not pd.isna(edge_ratio) and edge_ratio > 0.0:
            if edge_ratio >= 1.2:
                exps.append(f"+15pts: Strong Mathematical Edge ({edge_ratio:.2f})")
                points += 15.0
            elif edge_ratio < 0.8:
                exps.append(f"-15pts: Negative Mathematical Edge ({edge_ratio:.2f})")
                points -= 15.0

        if garch_vol is not None and not pd.isna(garch_vol):
            if garch_vol > 0.40:
                exps.append(f"-20pts: Extreme GARCH Volatility ({garch_vol*100:.1f}%) - High Tail Risk")
                points -= 20.0

        edge_usable = edge_ratio is not None and not pd.isna(edge_ratio) and edge_ratio > 0.0
        garch_usable = garch_vol is not None and not pd.isna(garch_vol)
        if not edge_usable and not garch_usable:
            exps.append(EDGE_GARCH_NOT_REPORTED_EXPLANATION)

        # Normalization (Max absolute adjustment is 35.0)
        weight = 35.0
        score = points / weight
        explanation = "\n".join(exps)
        
        return SignalOutput(score=score, confidence=1.0, explanation=explanation)


# Auto-register module
global_registry.register(EdgeGarchSignal())
