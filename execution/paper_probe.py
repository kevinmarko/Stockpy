"""The paper probe weight for one BUY row (``settings.PAPER_PIPELINE_PROBE_WEIGHT``).

Moved here from ``main_orchestrator._probe_weight_for_row`` (study automation
D2 / S6, ``.claude/study_automation_d2_s6_implementation_plan.md`` section
2.2) so the rule-study shadow ledger (``execution/rule_shadow.py``, S6's arm
B) can apply the probe exactly as the live paper path does without importing
the orchestrator. ``main_orchestrator._probe_weight_for_row`` delegates here
with its own ``settings`` (pinned identical by
``tests/test_paper_probe.py``). Dependency-light: stdlib only at import.
"""
from __future__ import annotations

import math
from typing import Any, Optional, Tuple

__all__ = ["probe_weight_for_row"]


def probe_weight_for_row(row: Any, base_weight: float, settings_obj: Optional[Any] = None) -> Tuple[float, Optional[str]]:
    """Paper probe weight for one zero-Kelly BUY row, or 0.0 + a reason.

    The probe stands in for a Kelly Target that is zero because Kelly has not
    scaled in yet (cold start) or, as the paper floor
    (PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY), because measured Kelly came out
    zero. It must never override a zero the risk logic set on purpose, so it
    is withheld when:
      * Dual Momentum picked the safe asset and this is one of its risky assets
        (pipeline/production_steps.py zeroes their Kelly Target);
      * the HMM regime multiplier or the meta-label composite is <= 0, or is
        missing/NaN (fail closed: an unknown risk opinion is not a yes);
      * the row's GARCH vol is unmeasured (missing, NaN or <= 0): the zero
        Kelly Target then means "sizing could not run" (``cold_start_no_vol``),
        not "Kelly has not scaled in yet", the only zero the probe stands in
        for (``vol_unmeasured``). New entries only: exits never read Kelly.
    It is scaled by the regime multiplier, like a real Kelly weight would be.
    That holds with PAPER_PIPELINE_SKIP_REGIME_GATES on too (operator,
    2026-11-23: "#1325 size-down governs"): the skip removes the regime
    *vetoes* from the paper risk gate, while the row's ``Regime_Multiplier``
    (``signals/regime_multiplier.py::bear_sizing_multiplier``, floored at
    HMM_BEAR_MIN_SIZE_MULTIPLIER in ``size_down`` mode) still sizes the probe.

    ``settings_obj`` supplies ``DUAL_MOMENTUM_SAFE_ASSET`` /
    ``DUAL_MOMENTUM_RISKY_ASSETS`` (default: the live ``settings`` singleton).
    Returns ``(weight, reason)``; reason is None when the probe applies.
    """
    if settings_obj is None:
        from settings import settings as settings_obj  # noqa: PLC0415

    def _num(key: str) -> float:
        try:
            v = float(row.get(key))
        except (TypeError, ValueError):
            return float("nan")
        return v

    dm_signal = str(row.get("DualMomentum_Signal", "") or "")
    safe_asset = str(getattr(settings_obj, "DUAL_MOMENTUM_SAFE_ASSET", "") or "")
    risky = {str(s).upper() for s in (getattr(settings_obj, "DUAL_MOMENTUM_RISKY_ASSETS", None) or [])}
    if safe_asset and dm_signal == safe_asset and str(row.get("Symbol", "")).upper() in risky:
        return 0.0, "dual_momentum_safe_asset"
    regime = _num("Regime_Multiplier")
    if not (regime > 0):  # False for NaN too
        return 0.0, "regime_multiplier_not_positive"
    meta = _num("Meta_Label_Composite")
    if not (meta > 0):
        return 0.0, "meta_label_not_positive"
    vol = _num("GARCH_Vol")
    if not (math.isfinite(vol) and vol > 0):
        return 0.0, "vol_unmeasured"
    return base_weight * min(regime, 1.0), None
