"""shared/live_weight_deployability.py -- which live-weighted signal modules are not deployable?

Observability only (feature freeze: measurement of existing behavior). The live
score is the weighted sum of the signal modules in ``settings.SIGNAL_WEIGHTS``
(minus ``settings.DISABLED_SIGNAL_MODULES``). Each module can be backtested
through ``validation/harness.py`` and judged by the deployability gate, but
nothing connected "this module has live weight" to "its latest validation
failed". This module lists every module with non-zero live weight whose latest
validation is ``deployable=False`` or unknown. It changes no weight, disables no
module and never touches scoring.

Mapping module -> validated strategy
------------------------------------
``SIGNAL_WEIGHTS`` keys, ``STRATEGY_REGISTRY`` keys and Pilot slugs are three
namespaces that do not line up (see ``pilots/catalog.py``'s D1 note). The one
reviewed join between them is the Pilot catalog: a Pilot whose ``weights`` has
exactly ONE module and a non-None ``validation_strategy_id`` is that module's
validated strategy. Nothing here guesses a mapping from names:

* ``failed``          -- mapped, summary readable, ``deployable`` is False.
* ``deployable``      -- mapped, summary readable, ``deployable`` is True.
* ``unknown``         -- mapped, but the summary is missing/unreadable or has no
  boolean ``deployable``. Never reported as deployable.
* ``never_validated`` -- no single-module Pilot gives the module a
  ``validation_strategy_id`` (including a module that only appears inside a
  multi-module blend Pilot). Distinct from ``failed``: it was never judged.

Flagged = everything except ``deployable``. Weights: the flat
``SIGNAL_WEIGHTS`` value; ``REGIME_SIGNAL_WEIGHTS`` overrides are not folded in
(empty by default) and are reported in ``notes`` when present.

Dependency-light and fail-soft (CONSTRAINT #6): imports only stdlib,
``settings`` and ``pilots.catalog``; ``live_weight_deployability`` never raises.
Missing numbers stay ``None`` (CONSTRAINT #4).
"""
from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional

from validation.pbo_basis import pbo_basis_of

logger = logging.getLogger(__name__)

__all__ = [
    "VERDICT_DEPLOYABLE",
    "VERDICT_FAILED",
    "VERDICT_UNKNOWN",
    "VERDICT_NEVER_VALIDATED",
    "module_strategy_map",
    "live_weight_deployability",
]

VERDICT_DEPLOYABLE = "deployable"
VERDICT_FAILED = "failed"
VERDICT_UNKNOWN = "unknown"
VERDICT_NEVER_VALIDATED = "never_validated"

_SUMMARY_SUFFIX = "_validation_summary.json"
_DEFAULT_REPORTS_DIR = Path(__file__).resolve().parent.parent / "reports"


def module_strategy_map() -> tuple[Dict[str, Optional[str]], Dict[str, str]]:
    """Return ``(exact, notes)`` from the Pilot catalog.

    ``exact`` maps a signal-module name to its validated strategy id, from
    single-module Pilots only (``None`` when that Pilot has no honest backtest).
    A module claimed by two single-module Pilots with different ids is left out
    (ambiguous: never guessed). ``notes`` carries a per-module remark for a
    module that appears only in multi-module Pilots with a validation id.
    """
    from pilots.catalog import PILOTS  # noqa: PLC0415 - dependency-light, lazy

    exact: Dict[str, Optional[str]] = {}
    ambiguous: set[str] = set()
    blend_only: Dict[str, List[str]] = {}
    for pilot in PILOTS:
        weights = dict(pilot.weights or {})
        if len(weights) == 1:
            module = next(iter(weights))
            if module in exact and exact[module] != pilot.validation_strategy_id:
                ambiguous.add(module)
            exact[module] = pilot.validation_strategy_id
        elif pilot.validation_strategy_id and len(weights) <= 4:
            # A small reviewed blend (e.g. macd-trend). The full-blend Pilot is
            # excluded: it names every module and says nothing per module.
            for module in weights:
                blend_only.setdefault(module, []).append(
                    f"{pilot.id} ({pilot.validation_strategy_id})"
                )
    for module in ambiguous:
        exact.pop(module, None)
    notes = {
        m: "validated only as part of blend Pilot(s): " + ", ".join(v)
        for m, v in blend_only.items()
        if m not in exact
    }
    for module in ambiguous:
        notes[module] = "ambiguous catalog join (conflicting single-module Pilots)"
    return exact, notes


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def _read_summary(reports_dir: Path, strategy_id: str) -> Optional[Dict[str, Any]]:
    path = reports_dir / f"{strategy_id}{_SUMMARY_SUFFIX}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.debug("live_weight_deployability: %s unreadable (%s)", path, exc)
        return None
    return data if isinstance(data, dict) else None


def _unavailable(reason: str) -> Dict[str, Any]:
    return {
        "status": "unavailable",
        "reason": reason,
        "n_live_weighted": None,
        "flagged_count": None,
        "modules": [],
        "notes": [],
    }


def live_weight_deployability(
    reports_dir: Optional[Path | str] = None,
    *,
    weights: Optional[Dict[str, float]] = None,
    disabled: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Judge every live-weighted signal module against its latest validation.

    ``weights`` / ``disabled`` default to the live ``settings`` values (tests
    inject them). Returns ``{"status", "n_live_weighted", "flagged_count",
    "modules": [row, ...], "notes": [...]}`` where ``status`` is ``"ok"`` (no
    module flagged), ``"flagged"`` or ``"unavailable"``. Rows are sorted by
    weight descending; each carries ``module, weight, verdict, strategy_id,
    deployable, pbo, pbo_basis, dsr, sharpe, max_drawdown, report_date, flagged, note``.
    Never raises.
    """
    try:
        if weights is None or disabled is None or reports_dir is None:
            from settings import settings  # noqa: PLC0415
        w_src = dict(weights if weights is not None else settings.SIGNAL_WEIGHTS)
        off = set(disabled if disabled is not None else settings.DISABLED_SIGNAL_MODULES)
        rdir = Path(reports_dir) if reports_dir is not None else _DEFAULT_REPORTS_DIR
        exact, blend_notes = module_strategy_map()
        notes: List[str] = []
        if weights is None and getattr(settings, "REGIME_SIGNAL_WEIGHTS", None):
            notes.append(
                "REGIME_SIGNAL_WEIGHTS is non-empty: per-regime overrides are not "
                "folded into the weights shown (flat SIGNAL_WEIGHTS only)"
            )
        registered: Optional[set] = None
        if weights is None:
            try:  # modules the aggregator can actually run; stale keys are ignored by it
                import signals  # noqa: F401,PLC0415
                from signals.registry import global_registry  # noqa: PLC0415
                registered = set(global_registry._modules)
            except Exception as exc:
                notes.append(f"signal registry unavailable ({type(exc).__name__}); stale keys not filtered")
        reports_found = rdir.is_dir()
        if not reports_found:
            notes.append(f"reports directory not found: {rdir}; every mapped verdict is unknown")

        rows: List[Dict[str, Any]] = []
        for module, raw_w in w_src.items():
            weight = _num(raw_w)
            if module in off or weight is None or abs(weight) < 1e-12:
                continue
            if registered is not None and module not in registered:
                notes.append(f"{module}: weighted but no registered module (ignored by the aggregator)")
                continue
            row: Dict[str, Any] = {
                "module": module, "weight": weight, "verdict": VERDICT_NEVER_VALIDATED,
                "strategy_id": None, "deployable": None, "pbo": None, "pbo_basis": None, "dsr": None,
                "sharpe": None, "max_drawdown": None, "report_date": None,
                "flagged": True, "note": None,
            }
            sid = exact.get(module)
            if sid is None:
                row["note"] = blend_notes.get(module) or (
                    "no single-module Pilot with a validation_strategy_id"
                )
            else:
                row["strategy_id"] = sid
                summary = _read_summary(rdir, sid)
                dep = summary.get("deployable") if summary else None
                if summary is None or not isinstance(dep, bool):
                    row["verdict"] = VERDICT_UNKNOWN
                    row["note"] = (
                        "validation summary missing or unreadable" if summary is None
                        else "summary has no boolean 'deployable'"
                    )
                else:
                    row.update(
                        deployable=dep,
                        pbo=_num(summary.get("pbo")),
                        # "single_trial": that pbo is the 0.0 convention, not a measurement.
                        pbo_basis=pbo_basis_of(summary),
                        dsr=_num(summary.get("dsr")),
                        sharpe=_num(summary.get("sharpe")),
                        max_drawdown=_num(summary.get("max_drawdown")),
                        report_date=(str(summary["report_date"])
                                     if summary.get("report_date") else None),
                        verdict=VERDICT_DEPLOYABLE if dep else VERDICT_FAILED,
                        flagged=not dep,
                    )
            rows.append(row)
        rows.sort(key=lambda r: (-abs(r["weight"]), r["module"]))
        flagged = sum(1 for r in rows if r["flagged"])
        return {
            "status": "flagged" if flagged else "ok",
            "reason": None,
            "n_live_weighted": len(rows),
            "flagged_count": flagged,
            "modules": rows,
            "notes": notes,
        }
    except Exception as exc:  # CONSTRAINT #6: never crash a caller
        logger.warning("live_weight_deployability failed: %s", exc)
        return _unavailable(f"{type(exc).__name__}: {exc}")
