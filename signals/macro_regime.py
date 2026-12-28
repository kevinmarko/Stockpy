"""
InvestYo Quant Platform - Macro Regime Signal Module
===================================================
Phase 1 & 2: Handles top-down systemic risk regimes and defensive/leveraged sector rot.
"""

import pandas as pd
from signals.base import SignalModule, SignalContext, SignalOutput
from signals.registry import global_registry


_UNKNOWN_SECTOR_LABELS = frozenset({"", "UNKNOWN", "N/A", "NA", "NONE", "NAN"})

# Both spellings: FMP and Yahoo send "Consumer Defensive", GICS says "Consumer Staples".
_DEFENSIVE_SECTOR_LABELS = ("Consumer Defensive", "Consumer Staples", "Healthcare")


def _sector_unknown(sector) -> bool:
    """True when the sector was not reported (None/NaN/""/"Unknown"/"N/A")."""
    if not isinstance(sector, str):
        return True
    return sector.strip().upper() in _UNKNOWN_SECTOR_LABELS


class MacroRegimeSignal(SignalModule):
    name = "macro_regime"
    required_features = ["sector"]
    sleeve_note = (
        "macro_regime is a market-level regime overlay: every name gets the same "
        "regime score, and its sector rotation (RECESSION / CREDIT EVENT only) "
        "only shades that penalty, so it has no stock ranking to paper-test"
    )

    def is_missing_input(self, ticker: str, output: SignalOutput) -> bool:
        """confidence 0.0 is emitted only by the no-macro branch below: a placeholder,
        not a score (``SignalModule.is_missing_input``)."""
        try:
            return float(output.confidence) == 0.0
        except (TypeError, ValueError):
            return False

    def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
        if context.macro is None:
            return SignalOutput(score=0.0, confidence=0.0, explanation="")
            
        regime = context.macro.market_regime
        points = 0.0
        exps = []
        
        # Phase 1: Macro overrides
        if regime == "RECESSION":
            exps.append("-15pts: Recession Regime Active (Inverted Yield Curve)")
            exps.append("WARNING: Systemic recession warning.")
            points -= 15.0
        elif regime == "CREDIT EVENT":
            exps.append("-25pts: Hostile Credit Event (HY OAS Spreads Elevated)")
            exps.append("WARNING: High debt distress window.")
            points -= 25.0
        elif regime == "RISK ON":
            exps.append("+10pts: Favorable Macro Regime")
            points += 10.0

        # Systemic killSwitch check (triggers if Sahm >= 0.5 or VIX > 30)
        if hasattr(context.macro, "killSwitch") and context.macro.killSwitch:
            exps.append("-5pts: Systemic Risk Overlay Active (Sahm/VIX Breach) — localized penalty applied")
            exps.append("WARNING: SYSTEMIC KILLSWITCH ACTIVE: Fresh equity allocations halted.")
            points -= 5.0

        # Phase 2: Sector rotation
        sector = row.get("sector")
        if regime in ["RECESSION", "CREDIT EVENT"]:
            if _sector_unknown(sector):
                # Unknown sector (fundamentals unavailable: the pipeline's
                # fallback DTO says "Unknown", the DTO default is "N/A"): the
                # sector adjustment is NOT applied in either direction -- the
                # -15 leveraged-sector penalty is a sector-specific overlay on
                # top of the regime penalty above (which every name already
                # gets), so applying it to a name that is not known to be a
                # financial/REIT would fabricate a sector. Disclosed instead of
                # silently skipped (docs/signals/macro_regime.md).
                exps.append("0pts: Sector unknown -- sector rotation adjustment not applicable")
            elif "Financial" in sector or "Real Estate" in sector:
                exps.append("-15pts: Macro headwind penalty on highly leveraged asset")
                points -= 15.0
            elif any(label in sector for label in _DEFENSIVE_SECTOR_LABELS):
                exps.append("+10pts: Defensive sector premium")
                points += 10.0
                
        # Normalization (Max absolute adjustment is 45.0)
        weight = 45.0
        score = points / weight
        explanation = "\n".join(exps)
        
        return SignalOutput(score=score, confidence=1.0, explanation=explanation)


# Auto-register module
global_registry.register(MacroRegimeSignal())
