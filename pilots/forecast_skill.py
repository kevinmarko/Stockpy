"""pilots/forecast_skill.py — per-symbol forecast reliability for the PWA.
=========================================================================

Surfaces the forecast-skill tracker (``forecasting/forecast_tracker.py``, backed
by the ``forecast_errors`` table in ``quant_platform.db``) for the mobile
SymbolDetail screen (``GET /symbols/{ticker}/forecast``): a reliability curve
(realized percent-error by bin, per model) plus the live inverse-RMSE skill
weights and pending/completed counts, and (2026-11) ``matched_skill``: every
model's median |log error| vs naive on ONE matched set of (symbol, day) rows
(``ForecastTracker.matched_skill_vs_naive``), the only fair way to rank models
against each other. Rows whose price at forecast origin was below $1
(the tracker's ``MIN_SCORABLE_ORIGIN_PRICE``) are unscorable and excluded
from the reporting numbers here, but NOT from ``skill_weights``: those are
the live blend weights, which the rule leaves unchanged.

Design invariants (identical to the rest of the Pilots read layer):

* **Light-module read** — it imports ``forecasting.forecast_tracker`` (a light
  ``sqlite3`` + ``pandas`` reader). NOTE: ``forecasting`` (the package) is NOT the
  AST-forbidden ``forecasting_engine`` module, so this is safe on the
  ``api/pilots_api.py`` import path. It reads persisted DB state only — no
  network, no engine, no login.
* **Honesty (CONSTRAINT #4)** — a bin with too few samples has ``mean_pct_error``
  ``null`` (the tracker already NaN-shapes it); empty history returns empty
  collections, never fabricated skill.
* **Never raises (CONSTRAINT #6)** — any DB/import failure degrades to the empty
  view.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

__all__ = ["forecast_skill_view"]

_DEFAULT_HORIZON = 30


from numeric_utils import safe_float as _finite_or_none  # shared finite-number helper (one implementation; 2026-11-19)


def _empty_view(symbol: str, horizon_days: int) -> Dict[str, Any]:
    return {
        "symbol": str(symbol or "").upper(),
        "horizon_days": int(horizon_days),
        "reliability_curve": [],
        "skill_weights": {},
        "error_by_model": [],
        "pending": 0,
        "completed": 0,
        "matched_skill": _empty_matched(),
        "reason": "No forecast history yet — run the pipeline to accumulate it.",
    }


def _empty_matched(reason: str = "no forecast history") -> Dict[str, Any]:
    return {"n_common_days": 0, "models": [], "excluded_models": {}, "reason": reason}


def _matched_view(raw: Any) -> Dict[str, Any]:
    """JSON-safe ``matched_skill`` block from
    ``ForecastTracker.matched_skill_vs_naive``: one row per compared model,
    best (lowest median |log error|) first."""
    if not isinstance(raw, dict):
        return _empty_matched("error")
    rows: List[Dict[str, Any]] = []
    for name, st in (raw.get("models") or {}).items():
        if not isinstance(st, dict):
            continue
        rows.append({
            "model_name": str(name),
            "n": int(st.get("n") or 0),
            "median_abs_log_error": _finite_or_none(st.get("median_abs_log_error")),
            "naive_median_abs_log_error": _finite_or_none(st.get("naive_median_abs_log_error")),
            "pct_beating_naive": _finite_or_none(st.get("pct_beating_naive")),
            "sign_test_p": _finite_or_none(st.get("sign_test_p")),
        })
    rows.sort(key=lambda r: (r["median_abs_log_error"] is None, r["median_abs_log_error"] or 0.0))
    return {
        "n_common_days": int(raw.get("n_common_days") or 0),
        "models": rows,
        "excluded_models": {str(k): str(v) for k, v in (raw.get("excluded_models") or {}).items()},
        "reason": raw.get("reason"),
    }


def forecast_skill_view(symbol: str, horizon_days: int = _DEFAULT_HORIZON) -> Dict[str, Any]:
    """Return per-symbol forecast reliability + skill weights + counts.

    Shape::

        {symbol, horizon_days, reliability_curve: [{model_name, horizon_days,
         bin_center, mean_pct_error, count}], skill_weights: {model: weight},
         error_by_model: [{model_name, n, rmse, mae, n_price_return,
         rmse_price_return, mae_price_return}], pending, completed,
         matched_skill: {n_common_days, models: [{model_name, n,
         median_abs_log_error, naive_median_abs_log_error, pct_beating_naive,
         sign_test_p}], excluded_models: {model: why}, reason}, reason}

    ``reason`` is ``None`` on a normal hit, else an honest "no history" string.
    Never raises (CONSTRAINT #6).
    """
    sym = str(symbol or "").upper().strip()
    horizon = int(horizon_days)
    if not sym:
        return _empty_view(sym, horizon)

    try:
        from forecasting.forecast_tracker import ForecastTracker

        # A GET endpoint never writes; read-only also means a fresh install
        # doesn't silently create the table as a side effect of a read.
        tracker = ForecastTracker(readonly=True)
    except Exception as exc:  # noqa: BLE001 — dead-letter
        logger.debug("ForecastTracker unavailable: %s", exc)
        return _empty_view(sym, horizon)

    # The same widened window the live blend uses, so long horizons are not
    # read through a window too short to hold their outcomes. None on a failure
    # here: each block below then dead-letters on its own.
    try:
        from forecasting.forecast_tracker import effective_lookback_days
        from settings import settings as _settings

        window = effective_lookback_days(
            int(_settings.FORECAST_SKILL_WINDOW_DAYS), horizon, int(_settings.FORECAST_SKILL_MIN_OBS)
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("skill window failed for %s: %s", sym, exc)
        window = None

    try:
        curve_df = tracker.get_forecast_reliability_curve(symbol=sym, horizon_days=horizon)
        reliability: List[Dict[str, Any]] = []
        if curve_df is not None and not curve_df.empty:
            for row in curve_df.to_dict(orient="records"):
                reliability.append(
                    {
                        "model_name": str(row.get("model_name") or ""),
                        "horizon_days": int(row.get("horizon_days"))
                        if row.get("horizon_days") is not None
                        else horizon,
                        "bin_center": _finite_or_none(row.get("bin_center")),
                        "mean_pct_error": _finite_or_none(row.get("mean_pct_error")),
                        "count": int(row.get("count") or 0),
                    }
                )
    except Exception as exc:  # noqa: BLE001
        logger.debug("reliability curve failed for %s: %s", sym, exc)
        reliability = []

    try:
        # Same window/threshold the live blend uses (ForecastingEngine.
        # generate_forecast reads these two settings), so the screen shows
        # the weights actually applied. Before forecasting rebuild F1 this
        # call used get_skill_weights' own defaults (60 days / 30 obs) while
        # the live blend used FORECAST_SKILL_WINDOW_DAYS (365 on the
        # operator's install), so the UI showed different weights.
        from settings import settings as _settings

        raw_weights = tracker.get_skill_weights(
            sym,
            horizon,
            window_days=int(_settings.FORECAST_SKILL_WINDOW_DAYS),
            min_obs=int(_settings.FORECAST_SKILL_MIN_OBS),
        ) or {}
        skill_weights = {
            str(k): w
            for k, v in raw_weights.items()
            if (w := _finite_or_none(v)) is not None
        }
    except Exception as exc:  # noqa: BLE001
        logger.debug("skill weights failed for %s: %s", sym, exc)
        skill_weights = {}

    try:
        raw_errors = tracker.get_error_by_model(sym, horizon, window_days=int(window)) or []
        error_by_model: List[Dict[str, Any]] = [
            {
                "model_name": str(row.get("model_name") or ""),
                "n": int(row.get("n") or 0),
                "rmse": _finite_or_none(row.get("rmse")),
                "mae": _finite_or_none(row.get("mae")),
                # Same errors on the plain share price (2026-11-25); None,
                # never the total-return figure, when no row carries it.
                "n_price_return": int(row.get("n_price_return") or 0),
                "rmse_price_return": _finite_or_none(row.get("rmse_price_return")),
                "mae_price_return": _finite_or_none(row.get("mae_price_return")),
            }
            for row in raw_errors
        ]
    except Exception as exc:  # noqa: BLE001
        logger.debug("error_by_model failed for %s: %s", sym, exc)
        error_by_model = []

    try:
        matched = _matched_view(tracker.matched_skill_vs_naive(horizon, int(window), symbol=sym))
    except Exception as exc:  # noqa: BLE001
        logger.debug("matched skill failed for %s: %s", sym, exc)
        matched = _empty_matched("error")

    try:
        pending = int(tracker.pending_count(sym, horizon))
    except Exception:  # noqa: BLE001
        pending = 0
    try:
        completed = int(tracker.completed_count(sym, horizon, window_days=int(window)))
    except Exception:  # noqa: BLE001
        completed = 0

    has_data = bool(reliability or skill_weights or error_by_model or pending or completed)
    return {
        "symbol": sym,
        "horizon_days": horizon,
        "reliability_curve": reliability,
        "skill_weights": skill_weights,
        "error_by_model": error_by_model,
        "pending": pending,
        "completed": completed,
        "matched_skill": matched,
        "reason": None if has_data else _empty_view(sym, horizon)["reason"],
    }
