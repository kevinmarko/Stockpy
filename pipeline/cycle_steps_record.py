"""The last cycle's per-step record: ``OUTPUT_DIR/cycle_steps.json``.

``pipeline/runner.py::AsyncPipelineRunner`` appends one row per step, by index,
to ``ctx.step_records`` (``ran`` / ``skipped`` / ``failed`` / ``timed_out`` /
``not_reached``). ``main_orchestrator._main_body_impl`` calls
:func:`write_cycle_steps` from the ``finally`` around ``runner.run`` for mode
``full``, so the file exists for exactly the cycles ``StateSnapshotStep`` never
reaches: a step that raised, or one that timed out. ``pilots/cycle_steps.py``
reads it for ``GET /pipeline/last-cycle``.

Write rules
-----------
* Skipped when the cycle ran on synthetic data
  (``pipeline/synthetic_gate.py::is_cycle_synthetic``).
* Written even when the cycle was abandoned (a step timed out). This is the
  one owner-side exception to ``pipeline/cycle_abandon.py::should_persist``:
  the cycle-owner coroutine writes it once, after the runner returned or
  raised, never a leftover step thread, and recording that a step timed out is
  the point of the file.
* Atomic (temp file + ``os.replace``), and never raises: a failed write only
  logs (CONSTRAINT #6).

Stdlib-only apart from ``settings`` and the two stdlib-only gate leaves.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

CYCLE_STEPS_FILENAME = "cycle_steps.json"

OUTCOMES = ("succeeded", "failed", "timed_out", "cancelled")
_STATUSES = frozenset({"ran", "skipped", "failed", "timed_out", "not_reached", "cancelled"})


def _finite_or_none(value: Any) -> Optional[float]:
    try:
        if value is None or isinstance(value, bool):
            return None
        f = float(value)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _iso(ts: Any) -> Optional[str]:
    """ISO-8601 for a datetime (naive -> assumed UTC), a str passed through,
    else None."""
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.astimezone(timezone.utc).isoformat()
    if isinstance(ts, str) and ts:
        return ts
    return None


def normalize_step_records(records: Any) -> List[Dict[str, Any]]:
    """The six contract keys of each well-formed record, in index order.

    A malformed row is dropped rather than repaired (never a fabricated
    status). Never raises."""
    out: List[Dict[str, Any]] = []
    try:
        for rec in records or []:
            if not isinstance(rec, dict):
                continue
            status = rec.get("status")
            index = rec.get("index")
            if status not in _STATUSES or isinstance(index, bool) or not isinstance(index, int):
                continue
            error = rec.get("error")
            out.append({
                "index": index,
                "name": str(rec.get("name") or ""),
                "step_class": str(rec.get("step_class") or ""),
                "status": status,
                "duration_seconds": _finite_or_none(rec.get("duration_seconds")),
                "error": None if error is None else str(error)[:300],
            })
        out.sort(key=lambda r: r["index"])
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
        logger.debug("cycle_steps_record: normalize failed: %s", exc)
    return out


def derive_outcome(steps: Iterable[Dict[str, Any]], *, raised: bool = False) -> str:
    """``timed_out`` if any step timed out, else ``cancelled`` if the abort was
    a cancel (a step ended ``cancelled`` and none failed), else ``failed`` if any step failed
    (or the runner raised without a failed row), else ``succeeded``."""
    statuses = {s.get("status") for s in steps if isinstance(s, dict)}
    if "timed_out" in statuses:
        return "timed_out"
    if "failed" in statuses:
        return "failed"
    if "cancelled" in statuses:
        return "cancelled"
    if raised:
        return "failed"
    return "succeeded"


def build_cycle_steps_payload(
    ctx: Any,
    *,
    cycle_started_at: Any,
    cycle_finished_at: Any,
    total_seconds: Any,
    raised: bool = False,
) -> Dict[str, Any]:
    """The ``cycle_steps.json`` payload. Never raises."""
    steps = normalize_step_records(getattr(ctx, "step_records", None))
    try:
        from pipeline.synthetic_gate import is_cycle_synthetic

        synthetic: Optional[bool] = bool(is_cycle_synthetic(ctx))
    except Exception:  # noqa: BLE001
        synthetic = None  # unknown (CONSTRAINT #4): never claim a cycle was real
    return {
        "cycle_started_at": _iso(cycle_started_at),
        "cycle_finished_at": _iso(cycle_finished_at),
        "outcome": derive_outcome(steps, raised=raised),
        "data_is_synthetic": synthetic,
        "total_seconds": _finite_or_none(total_seconds),
        "steps": steps,
    }


def cycle_steps_path(output_dir: Optional[Path] = None) -> Path:
    """``OUTPUT_DIR/cycle_steps.json``, resolved now (never at import)."""
    if output_dir is None:
        from settings import settings

        output_dir = Path(settings.OUTPUT_DIR)
    return Path(output_dir) / CYCLE_STEPS_FILENAME


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        tmp.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def write_cycle_steps(
    ctx: Any,
    *,
    cycle_started_at: Any,
    cycle_finished_at: Any,
    total_seconds: Any,
    raised: bool = False,
    output_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Write ``cycle_steps.json`` for one finished (or failed / timed-out)
    cycle. Returns the path written, or None when skipped (synthetic cycle) or
    the write failed. Deliberately does NOT check ``should_persist``: see the
    module docstring. Never raises."""
    try:
        from pipeline.synthetic_gate import is_cycle_synthetic

        if is_cycle_synthetic(ctx):
            logger.info("cycle_steps.json not written: synthetic-data cycle.")
            return None
        payload = build_cycle_steps_payload(
            ctx,
            cycle_started_at=cycle_started_at,
            cycle_finished_at=cycle_finished_at,
            total_seconds=total_seconds,
            raised=raised,
        )
        path = cycle_steps_path(output_dir)
        _atomic_write_json(path, payload)
        return path
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6: never fail the cycle
        logger.warning("cycle_steps.json write failed (non-fatal): %s", exc)
        return None
