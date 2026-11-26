"""
forecasting/forecast_skill_report.py
====================================
The report builder behind ``scripts/forecast_skill_report.py`` (forecast skill
vs the naive baseline, per horizon, with the honest-N block), moved here on
2026-11-26 so the Pilots API's diagnostics bench can call it without importing
a script. Behavior is unchanged: the script's ``build_report`` delegates here.

Read-only: it opens ``ForecastTracker(readonly=True)`` (or uses the tracker a
caller injects -- tests do, so they never reach the default ledger) and never
writes. See the script's docstring for what each table means.
"""
from __future__ import annotations

import math
from typing import Any, Dict, Optional, Sequence

DEFAULT_HORIZONS = (10, 30, 60, 90)


def json_safe(obj: Any) -> Any:
    """NaN/inf -> None, recursively, so the report is strict JSON."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    return obj


def honest_for_horizon(tracker: Any, h: int, window: int, matched: Dict[str, Any],
                       min_price: float) -> Dict[str, Any]:
    """``{"dedup", "honest"}`` for one horizon. Never raises (CONSTRAINT #6)."""
    from forecasting.forecast_skill_honest_n import honest_n_report

    loaded = tracker.completed_rows_frame(h, window)
    out: Dict[str, Any] = {
        "dedup": {"rows_read": loaded["raw_rows"], "rows_after_collapse": loaded["collapsed_rows"]},
    }
    try:
        out["honest"] = honest_n_report(
            loaded["frame"], h,
            matched_models=matched.get("models_compared") or None,
            min_price=min_price,
        )
    except Exception as exc:  # a report section never kills the report
        out["honest"] = {"reason": f"error: {type(exc).__name__}", "own": {}, "matched": {}}
    if loaded.get("reason") and not out["honest"].get("reason"):
        out["honest"]["reason"] = loaded["reason"]
    return out


def build_report(
    horizons: Sequence[int],
    window_days: Optional[int] = None,
    min_price: float = 1.0,
    db_path: Optional[str] = None,
    models: Optional[Sequence[str]] = None,
    honest: bool = True,
    *,
    tracker: Any = None,
) -> Dict[str, Any]:
    """Return ``{"window_days", "min_price", "db_path", "horizons": [...]}``,
    one ``ForecastTracker.skill_vs_naive`` result per horizon, each carrying
    a ``"matched"`` key: ``ForecastTracker.matched_skill_vs_naive`` for the
    same horizon/window (``models`` = the compared set, default automatic),
    and, when ``honest``, an ``"honest"`` key
    (``forecast_skill_honest_n.honest_n_report`` on the same rows) plus
    ``"dedup"`` (ledger rows read vs rows left after the per-day collapse).

    ``window_days`` defaults to ``settings.FORECAST_SKILL_WINDOW_DAYS`` -- the
    same window the live skill-weighted blend uses. ``tracker`` (keyword-only)
    replaces the read-only ``ForecastTracker(db_path=db_path)``.
    """
    from settings import settings

    window = int(window_days) if window_days is not None else int(settings.FORECAST_SKILL_WINDOW_DAYS)
    if tracker is None:
        from forecasting.forecast_tracker import ForecastTracker

        tracker = ForecastTracker(db_path=db_path, readonly=True)
    results = []
    for h in horizons:
        res = tracker.skill_vs_naive(int(h), window, min_price=min_price)
        res["matched"] = tracker.matched_skill_vs_naive(
            int(h), window, models=models, min_price=min_price,
        )
        if honest:
            res.update(honest_for_horizon(tracker, int(h), window, res["matched"], min_price))
        results.append(res)
    return {
        "window_days": window,
        "min_price": float(min_price),
        "db_path": getattr(tracker, "_db_path", None),  # report which ledger was read
        "horizons": results,
    }
