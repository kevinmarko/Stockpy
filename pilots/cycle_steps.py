"""pilots/cycle_steps.py — the last cycle's per-step record, for ``GET /pipeline/last-cycle``.

Reads three files under ``settings.OUTPUT_DIR``:

* ``cycle_steps.json`` — written by ``main_orchestrator._main_body_impl`` (via
  ``pipeline/cycle_steps_record.py``) after every full cycle, including one that
  failed or timed out. Missing or corrupt → ``available: false`` and
  :data:`UNAVAILABLE_REASON`.
* ``state_snapshot.json`` — the ``extras`` block (``paper_corporate_actions``,
  ``paper_stuck_exits``, ``paper_partial_exits``, ``timestamp`` →
  ``snapshot_timestamp``). The snapshot is written only by a cycle that reached
  ``StateSnapshotStep``, so it can be older than a failed cycle.
* ``dead_letter.json`` — ``dead_letter_count``. A missing file is ``null`` + a
  reason, never ``0`` (unlike ``pilots/run_status.py::read_dead_letter``).

Stdlib + ``settings`` only (guard A, ``tests/test_pilots_strategy_matrix.py``).
Never raises (CONSTRAINT #6); an unknown value is ``null`` with a reason, never a
fabricated default (CONSTRAINT #4).
"""
from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from settings import settings

logger = logging.getLogger(__name__)

CYCLE_STEPS_FILENAME = "cycle_steps.json"
UNAVAILABLE_REASON = "No per-step record yet: it is written from the next full cycle on."

_STATUSES = frozenset({"ran", "skipped", "failed", "timed_out", "not_reached", "cancelled"})
_OUTCOMES = frozenset({"succeeded", "failed", "timed_out", "cancelled"})
_SNAPSHOT_KEYS = ("paper_corporate_actions", "paper_stuck_exits", "paper_partial_exits")


def _output_dir() -> Path:
    return Path(settings.OUTPUT_DIR)


def _read_json(path: Path) -> Tuple[Optional[Any], Optional[str]]:
    """``(data, None)`` or ``(None, reason)``. Never raises."""
    try:
        if not path.exists():
            return None, f"{path.name} not found"
        return json.loads(path.read_text(encoding="utf-8")), None
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
        return None, f"{path.name} unreadable: {type(exc).__name__}"


def _finite_or_none(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _json_safe(value: Any, depth: int = 0) -> Any:
    """Non-finite floats -> None, recursively (a NaN would 500 the JSON
    response). Depth-capped; never raises."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if depth > 20:
        return None
    if isinstance(value, dict):
        return {str(k): _json_safe(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v, depth + 1) for v in value]
    return value


def _str_or_none(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _steps(raw: Any) -> Optional[List[Dict[str, Any]]]:
    """Well-formed step rows in index order, or None when ``raw`` is not a list."""
    if not isinstance(raw, list):
        return None
    out: List[Dict[str, Any]] = []
    for rec in raw:
        if not isinstance(rec, dict):
            continue
        index = rec.get("index")
        status = rec.get("status")
        if isinstance(index, bool) or not isinstance(index, int) or status not in _STATUSES:
            continue
        out.append({
            "index": index,
            "name": rec.get("name") if isinstance(rec.get("name"), str) else None,
            "step_class": rec.get("step_class") if isinstance(rec.get("step_class"), str) else None,
            "status": status,
            "duration_seconds": _finite_or_none(rec.get("duration_seconds")),
            "error": rec.get("error") if isinstance(rec.get("error"), str) else None,
        })
    out.sort(key=lambda r: r["index"])
    return out


def _snapshot_extras(output_dir: Path) -> Dict[str, Any]:
    data, reason = _read_json(output_dir / "state_snapshot.json")
    extras: Dict[str, Any] = {k: None for k in _SNAPSHOT_KEYS}
    extras["snapshot_timestamp"] = None
    if not isinstance(data, dict):
        extras["snapshot_reason"] = reason or "state_snapshot.json is not a JSON object"
        return extras
    for key in _SNAPSHOT_KEYS:
        extras[key] = _json_safe(data.get(key))
    extras["snapshot_timestamp"] = _str_or_none(data.get("timestamp"))
    missing = [k for k in (*_SNAPSHOT_KEYS, "timestamp") if k not in data]
    extras["snapshot_reason"] = (
        "state_snapshot.json has no " + ", ".join(missing) + " (older snapshot)"
        if missing else None
    )
    return extras


def _dead_letter_extras(output_dir: Path) -> Dict[str, Any]:
    data, reason = _read_json(output_dir / "dead_letter.json")
    if reason is not None:
        return {"dead_letter_count": None, "dead_letter_reason": reason}
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return {"dead_letter_count": None,
                "dead_letter_reason": "dead_letter.json has no entries list"}
    return {"dead_letter_count": len(entries), "dead_letter_reason": None}


def _extras(output_dir: Path) -> Dict[str, Any]:
    extras: Dict[str, Any] = {}
    try:
        extras.update(_snapshot_extras(output_dir))
    except Exception as exc:  # noqa: BLE001 - graduated: one source never blanks the other
        extras.update({k: None for k in _SNAPSHOT_KEYS})
        extras["snapshot_timestamp"] = None
        extras["snapshot_reason"] = f"state_snapshot.json unreadable: {type(exc).__name__}"
    try:
        extras.update(_dead_letter_extras(output_dir))
    except Exception as exc:  # noqa: BLE001
        extras["dead_letter_count"] = None
        extras["dead_letter_reason"] = f"dead_letter.json unreadable: {type(exc).__name__}"
    return extras


def _empty(reason: str) -> Dict[str, Any]:
    return {
        "available": False,
        "reason": reason,
        "cycle_started_at": None,
        "cycle_finished_at": None,
        "outcome": None,
        "data_is_synthetic": None,
        "total_seconds": None,
        "file_age_seconds": None,
        "steps": [],
    }


def _file_age_seconds(path: Path) -> Optional[float]:
    """Seconds since ``path`` was last written, or None when unknown. Never raises."""
    try:
        import time  # lazy: pilots read helpers keep a tight module-scope import allowlist

        age = time.time() - path.stat().st_mtime
    except Exception:  # noqa: BLE001
        return None
    return age if math.isfinite(age) and age >= 0 else None


def last_cycle(output_dir: Optional[Path] = None) -> Dict[str, Any]:
    """The ``GET /pipeline/last-cycle`` payload. Never raises."""
    try:
        out_dir = Path(output_dir) if output_dir is not None else _output_dir()
    except Exception as exc:  # noqa: BLE001
        logger.debug("cycle_steps: OUTPUT_DIR unavailable: %s", exc)
        payload = _empty(UNAVAILABLE_REASON)
        payload["extras"] = {
            **{k: None for k in _SNAPSHOT_KEYS},
            "snapshot_timestamp": None,
            "snapshot_reason": "OUTPUT_DIR unavailable",
            "dead_letter_count": None,
            "dead_letter_reason": "OUTPUT_DIR unavailable",
        }
        return payload

    try:
        data, _reason = _read_json(out_dir / CYCLE_STEPS_FILENAME)
        steps = _steps(data.get("steps")) if isinstance(data, dict) else None
        if steps is None:
            payload = _empty(UNAVAILABLE_REASON)
        else:
            outcome = data.get("outcome")
            synthetic = data.get("data_is_synthetic")
            payload = {
                "available": True,
                "reason": None,
                "cycle_started_at": _str_or_none(data.get("cycle_started_at")),
                "cycle_finished_at": _str_or_none(data.get("cycle_finished_at")),
                "outcome": outcome if outcome in _OUTCOMES else None,
                "data_is_synthetic": synthetic if isinstance(synthetic, bool) else None,
                "total_seconds": _finite_or_none(data.get("total_seconds")),
                "file_age_seconds": _file_age_seconds(out_dir / CYCLE_STEPS_FILENAME),
                "steps": steps,
            }
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
        logger.debug("cycle_steps: could not read %s: %s", CYCLE_STEPS_FILENAME, exc)
        payload = _empty(UNAVAILABLE_REASON)
    payload["extras"] = _extras(out_dir)
    return payload
