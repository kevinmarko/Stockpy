"""pilots/dynamic_weights.py — read the dynamic signal-weights decision block.
================================================================================

Pure reader behind ``GET /strategy/dynamic-weights``. The engine
(``signals/dynamic_weights.py``, run by the orchestrator) writes a top-level
``dynamic_signal_weights`` block into ``OUTPUT_DIR/state_snapshot.json`` every
cycle; this module only reads it back for the Strategy Matrix screen's
"Dynamic weights" panel. See ``.claude/dynamic_signal_weights_implementation_plan.md``
section 6 for the block contract.

Design invariants (same as ``pilots/strategy_matrix.py``):

* **Dependency-light** — stdlib only. It MUST NOT ``import signals`` or any
  heavy engine: ``api/pilots_api.py`` imports this module, and the allowlist
  test ``tests/test_pilots_strategy_matrix.py::test_pilots_read_helpers_stay_dependency_light``
  auto-covers every ``pilots/*.py`` file.
* **Honesty (CONSTRAINT #4)** — a number the engine did not measure stays
  ``None``; nothing is defaulted to ``0.0``. A non-finite or non-numeric value is
  dropped to ``None`` rather than passed through. Booleans are not numbers.
* **M1 blinding (operator, 2026-11-27)** — until M1's read is frozen each
  module's ``paper.excess_vs_control_pct`` / ``paper.factor`` and the reason
  string quoting them are hidden in the served payload
  (``execution.module_sleeve_study.blind_weight_rows``, imported lazily);
  ``m1_blinding`` labels it. The engine's machine input is untouched.
* **Never raises (CONSTRAINT #6)** — a missing, unreadable, corrupt or
  malformed snapshot/block degrades to ``{"status": "unavailable", "reason": ...}``
  with the same keys as a good payload, so the screen needs one shape.
"""
from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

__all__ = ["dynamic_weights"]

BLOCK_KEY = "dynamic_signal_weights"
_VALID_MODES = frozenset({"off", "shadow", "on"})
_VALID_STATUS = frozenset({"ok", "partial", "stale", "unavailable"})
_GATE_NUMERIC = ("pbo", "dsr", "sharpe", "max_drawdown", "factor")
_IC_NUMERIC = ("mean_ic", "t_nw", "n_eff", "factor")
_IC_INT = ("n_days", "horizon_days")


def _unavailable(reason: str, *, mode: Optional[str] = None) -> Dict[str, Any]:
    return {
        "status": "unavailable",
        "reason": reason,
        "mode": mode,
        "computed_for": None,
        "computed_at": None,
        "scope_notes": [],
        "modules": [],
    }


def _num(v: Any) -> Optional[float]:
    """A finite float or None. bool is rejected (it is an int subclass)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _int(v: Any) -> Optional[int]:
    n = _num(v)
    return int(n) if n is not None else None


def _str(v: Any) -> Optional[str]:
    return v if isinstance(v, str) and v else None


def _bool(v: Any) -> Optional[bool]:
    return v if isinstance(v, bool) else None


def _gate(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    out: Dict[str, Any] = {
        "verdict": _str(raw.get("verdict")),
        "strategy_id": _str(raw.get("strategy_id")),
        "proxy": _bool(raw.get("proxy")),
        "run_date": _str(raw.get("run_date")),
        # "single_trial" = the pbo below is the 0.0 convention, not a
        # measurement (validation/pbo_basis.py); anything else is unknown.
        "pbo_basis": raw.get("pbo_basis") if raw.get("pbo_basis") in ("single_trial", "cpcv") else None,
    }
    for k in _GATE_NUMERIC:
        out[k] = _num(raw.get(k))
    return out


def _ic(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    out: Dict[str, Any] = {"status": _str(raw.get("status"))}
    for k in _IC_NUMERIC:
        out[k] = _num(raw.get(k))
    for k in _IC_INT:
        out[k] = _int(raw.get(k))
    return out


def _paper(raw: Any) -> Optional[Dict[str, Any]]:
    """Realized paper-sleeve evidence (None when the module has no sleeve)."""
    if not isinstance(raw, dict):
        return None
    return {
        "strategy_id": _str(raw.get("strategy_id")),
        "n_closed": _int(raw.get("n_closed")),
        "excess_vs_control_pct": _num(raw.get("excess_vs_control_pct")),
        "prior_n": _num(raw.get("prior_n")),
        "factor": _num(raw.get("factor")),
        "reason": _str(raw.get("reason")),
    }


def _module(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    name = _str(raw.get("module"))
    if name is None:
        return None
    reasons = raw.get("reasons")
    return {
        "module": name,
        "base_weight": _num(raw.get("base_weight")),
        "proposed_weight": _num(raw.get("proposed_weight")),
        "applied_weight": _num(raw.get("applied_weight")),
        "multiplier": _num(raw.get("multiplier")),
        "pinned": _bool(raw.get("pinned")),
        "gate": _gate(raw.get("gate")),
        "ic": _ic(raw.get("ic")),
        "lambda": _num(raw.get("lambda")),
        "paper": _paper(raw.get("paper")),
        "reasons": [r for r in reasons if isinstance(r, str)] if isinstance(reasons, list) else [],
    }


def dynamic_weights(snapshot_path: str) -> Dict[str, Any]:
    """Return the persisted dynamic-weights decision block, normalized.

    Never raises. Payload keys: ``status`` (ok|partial|stale|unavailable),
    ``reason`` (None unless unavailable/degraded), ``mode``, ``computed_for``,
    ``computed_at``, ``scope_notes``, ``modules``.
    """
    try:
        path = Path(snapshot_path)
        if not path.is_file():
            return _unavailable("No state snapshot yet — the pipeline has not completed a cycle.")
        snap = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # UnicodeDecodeError and JSONDecodeError are ValueErrors
        logger.warning("dynamic_weights: snapshot unreadable: %s", exc)
        return _unavailable("State snapshot is unreadable or corrupt.")

    if not isinstance(snap, dict):
        return _unavailable("State snapshot is malformed (not a JSON object).")
    block = snap.get(BLOCK_KEY)
    if block is None:
        return _unavailable(
            "The latest snapshot has no dynamic_signal_weights block — the engine has not "
            "run since this feature shipped, or the snapshot predates it."
        )
    if not isinstance(block, dict):
        return _unavailable("dynamic_signal_weights block is malformed (not an object).")

    mode = block.get("mode")
    mode = mode if mode in _VALID_MODES else None
    raw_modules = block.get("modules")
    if not isinstance(raw_modules, list):
        return _unavailable("dynamic_signal_weights block has no module list.", mode=mode)
    modules: List[Dict[str, Any]] = [m for m in (_module(r) for r in raw_modules) if m is not None]

    status = block.get("status")
    if status not in _VALID_STATUS:
        # An unrecognized or missing status is not "ok" — fail honest.
        status = "unavailable"
        reason: Optional[str] = "dynamic_signal_weights block carries no valid status."
    else:
        reason = _str(block.get("reason"))
    notes = block.get("scope_notes")
    blind = _m1_blinding()
    if blind.get("blinded"):
        modules = _blind_modules(modules, blind)
    return {
        "status": status,
        "reason": reason,
        "mode": mode,
        "computed_for": _str(block.get("computed_for")),
        "computed_at": _str(block.get("computed_at")),
        "scope_notes": [n for n in notes if isinstance(n, str)] if isinstance(notes, list) else [],
        "modules": modules,
        "m1_blinding": blind,
    }


def _m1_blinding() -> Dict[str, Any]:
    """M1's blinding block (``execution.module_sleeve_study.blinding``, lazy);
    a failed check fails closed (blinded)."""
    try:
        from execution.module_sleeve_study import blinding

        return blinding()
    except Exception as exc:  # noqa: BLE001
        return {"blinded": True, "basis": "seen_before_m1", "as_of_cutoff": "2026-11-27",
                "m1_read_state": None, "detail": f"{type(exc).__name__}: {exc}"[:300],
                "note": "M1 blinding state unreadable: the paper-sleeve excess stays hidden."}


def _blind_modules(modules: List[Dict[str, Any]], blind: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Hide each module's paper excess / paper factor (and the reason quoting
    them) until M1's read is frozen (operator answer 5). Only this served copy
    changes; the engine's machine input is untouched. If the shared helper
    cannot load, every paper block is dropped (fail closed)."""
    try:
        from execution.module_sleeve_study import blind_weight_rows

        return blind_weight_rows(modules, blind)
    except Exception:  # noqa: BLE001
        return [{**m, "paper": None,
                 "reasons": [r for r in m.get("reasons") or [] if not str(r).startswith("paper sleeve excess")]}
                for m in modules]
