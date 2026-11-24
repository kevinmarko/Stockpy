"""pilots/rule_studies.py -- the ``GET /strategy/rule-studies`` payload.
====================================================================

One card per registered rule study (``execution/rule_studies.py``): the
read-only pre-registered parameters, the live control setting and pause
state, progress toward the read point, and the frozen read once there is one.

**A GET never computes or writes a result.** Progress comes from
``execution.rule_study_read.build_report(..., compute_results=False)``, so no
difference, mean, bound or verdict is ever computed for a request. Results
reach the UI only from the frozen file ``OUTPUT_DIR/rule_studies/<id>_read.json``,
which only ``scripts/rule_study_report.py`` writes (daily via the launchd job
``com.investyo.daily-rule-evidence``). This module only reads it and never
calls ``freeze_or_load_read``.

``read_state`` per study (checked in this order):

* ``frozen`` -- the frozen file exists and parses; ``frozen_read`` is it verbatim.
* ``frozen_unreadable`` -- the file exists but won't parse; no results, the
  error in ``read_state_detail``.
* ``data_unavailable`` -- the shadow legs or the real main_pipeline closes are
  unreadable. When the legs are unreadable every leg-derived progress number
  is null (never 0 from an empty frame); when only the real closes are, the
  leg counts are real and the agreement is null with its reason.
* ``read_pending`` -- read point reached, not frozen, and the read could not be
  frozen yet (``read_pending_reason``: the A-shadow agreement is unavailable).
* ``read_point_reached_unfrozen`` -- read point reached, not frozen yet: the
  next daily report freezes it.
* ``collecting`` -- before the read point.

Honesty: unmeasurable values are null, never 0, and every NaN/inf is nulled
by a JSON sanitizer (CONSTRAINT #4). Never raises: a top-level failure is an
empty ``studies`` list with ``error`` set; one study's failure is that study
marked ``data_unavailable`` (CONSTRAINT #6). Read-only stores throughout.

Dependency-light at import (stdlib only); every project import is lazy,
inside a function (``tests/test_pilots_strategy_matrix.py`` allowlist).
A 30 s in-process TTL cache (locked) sits on :func:`compute_rule_studies`;
:func:`clear_cache` resets it.
"""
from __future__ import annotations

import copy
import json
import logging
import math
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

__all__ = ["compute_rule_studies", "clear_cache", "CACHE_TTL_SECONDS", "READ_STATES"]

CACHE_TTL_SECONDS = 30.0

READ_FROZEN = "frozen"
READ_FROZEN_UNREADABLE = "frozen_unreadable"
READ_DATA_UNAVAILABLE = "data_unavailable"
READ_POINT_UNFROZEN = "read_point_reached_unfrozen"
READ_PENDING = "read_pending"
READ_COLLECTING = "collecting"
READ_STATES = (
    READ_FROZEN, READ_FROZEN_UNREADABLE, READ_DATA_UNAVAILABLE,
    READ_POINT_UNFROZEN, READ_PENDING, READ_COLLECTING,
)

_FREEZE_HOW = ("the daily report freezes it (launchd com.investyo.daily-rule-evidence, "
               "or python scripts/rule_study_report.py)")

_cache_lock = threading.Lock()
_cache: Dict[Tuple[Optional[str], Optional[str]], Tuple[float, Dict[str, Any]]] = {}


def clear_cache() -> None:
    """Drop every cached payload (tests; also safe in production)."""
    with _cache_lock:
        _cache.clear()


def _jsonable(obj: Any) -> Any:
    """JSON-safe copy: NaN/inf -> None, numpy scalars -> Python, dates -> ISO."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, Mapping):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)
    item = getattr(obj, "item", None)  # numpy scalar
    if callable(item):
        try:
            return _jsonable(item())
        except Exception:  # noqa: BLE001
            pass
    iso = getattr(obj, "isoformat", None)  # pandas Timestamp
    if callable(iso):
        try:
            return iso()
        except Exception:  # noqa: BLE001
            pass
    return str(obj)


def _live_value(settings_obj: Any, name: str) -> Optional[float]:
    """The live control setting as a finite float, else None (never 0)."""
    try:
        raw = getattr(settings_obj, name, None)
        if raw is None or isinstance(raw, bool):
            return None
        f = float(raw)
        return f if math.isfinite(f) else None
    except Exception:  # noqa: BLE001
        return None


def _preregistered(study: Any) -> Dict[str, Any]:
    return {
        "start_date": study.start_date.isoformat(),
        "arms": {str(k): float(v) for k, v in sorted(study.arms.items())},
        "control_arm": study.control_arm,
        "control_setting": study.control_setting,
        "planned_entries": int(study.planned_entries),
        "min_divergent": int(study.min_divergent),
        "hard_stop_weeks": int(study.hard_stop_weeks),
        "min_shadow_agreement": float(study.min_shadow_agreement),
        "min_comparable_closes": int(study.min_comparable_closes),
        "one_sided_alpha": float(study.one_sided_alpha),
        "bootstrap_draws": int(study.bootstrap_draws),
        "bootstrap_seed": int(study.bootstrap_seed),
    }


def _progress(rep: Optional[Mapping[str, Any]], legs_readable: bool, weeks: Optional[float]) -> Dict[str, Any]:
    """Progress block. Leg-derived numbers are null when the legs are unreadable."""
    if rep is None or not legs_readable:
        return {
            "entries": None, "legs_per_arm": None, "divergent_pairs_in_cohort": None,
            "weeks_elapsed": weeks, "row_lost_share": None, "shadow_agreement": None,
            "read_point": None, "read_point_reason": None,
        }
    return {
        "entries": rep.get("entries"),
        "legs_per_arm": rep.get("legs_per_arm"),
        "divergent_pairs_in_cohort": rep.get("divergent_pairs_in_cohort"),
        "weeks_elapsed": rep.get("weeks_elapsed"),
        "row_lost_share": rep.get("row_lost_share"),
        "shadow_agreement": rep.get("shadow_agreement"),
        "read_point": rep.get("read_point"),
        "read_point_reason": rep.get("read_point_reason"),
    }


def _study_card(study: Any, legs: Any, legs_error: Optional[str], real: Any,
                today: date, output_dir: Optional[str]) -> Dict[str, Any]:
    from execution import rule_studies as rs
    from execution import rule_study_read as rsr
    from settings import settings

    card: Dict[str, Any] = {
        "study_id": study.study_id,
        "title": study.title,
        "doc_path": study.doc_path,
        "status": study.status,
        "preregistered": _preregistered(study),
        "live_control_value": _live_value(settings, study.control_setting),
        "paused": None,
        "pause_reason": None,
        "read_state": None,
        "read_state_detail": None,
        "progress": None,
        "frozen_read": None,
    }
    reason = rs.pause_reason(study)  # fails closed (paused) on any read error
    card["paused"] = reason is not None
    card["pause_reason"] = reason

    weeks = round(rsr.weeks_elapsed(study, today), 2)
    rep = None
    legs_readable = legs_error is None
    if legs_readable:
        rep = rsr.build_report(study, legs, real, today, compute_results=False)
    card["progress"] = _progress(rep, legs_readable, weeks)

    path = (Path(output_dir) / "rule_studies" / f"{study.study_id}_read.json"
            if output_dir is not None else rsr.frozen_read_path(study))
    if path.exists():  # read only; this module never writes it
        try:
            frozen = json.loads(path.read_text())
            if not isinstance(frozen, dict):
                raise ValueError(f"expected a JSON object, got {type(frozen).__name__}")
        except Exception as exc:  # noqa: BLE001
            card["read_state"] = READ_FROZEN_UNREADABLE
            card["read_state_detail"] = f"frozen read unreadable ({path}: {type(exc).__name__}: {exc}); no results shown"
            return card
        card["read_state"] = READ_FROZEN
        card["read_state_detail"] = f"frozen read of {frozen.get('today_et')} ET ({path})"
        card["frozen_read"] = frozen
        return card

    if legs_error is not None or real is None:
        card["read_state"] = READ_DATA_UNAVAILABLE
        card["read_state_detail"] = legs_error or "real main_pipeline closes unreadable"
        return card

    if rep.get("read_point"):
        pending = rsr.read_pending_reason(rep)  # results not computed: agreement only
        if pending is not None:
            card["read_state"] = READ_PENDING
            card["read_state_detail"] = (f"read point reached ({rep.get('read_point_reason')}) but the read "
                                         f"cannot be frozen yet: {pending}. Once it can, {_FREEZE_HOW}. "
                                         "No results are shown until then.")
        else:
            card["read_state"] = READ_POINT_UNFROZEN
            card["read_state_detail"] = (f"read point reached ({rep.get('read_point_reason')}); not frozen yet: "
                                         f"{_FREEZE_HOW}. No results are shown until then.")
        return card

    card["read_state"] = READ_COLLECTING
    return card


def _compute(today: Optional[date], output_dir: Optional[str]) -> Dict[str, Any]:
    from execution import rule_studies as rs
    from execution import rule_study_read as rsr

    today = today or rsr._today_et()
    payload: Dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "today_et": today.isoformat(),
        "error": None,
        "studies": [],
    }
    legs, legs_error = None, None
    try:
        from data.rule_shadow_store import RuleShadowStore

        legs = RuleShadowStore(readonly=True).read_frame(strict=True)
    except Exception as exc:  # noqa: BLE001 -- reported; never shown as an empty ledger
        legs_error = f"shadow legs unreadable: {type(exc).__name__}: {exc}"
    real = rsr._load_real_closes()  # None when unreadable

    for study in rs.RULE_STUDIES:
        try:
            payload["studies"].append(_study_card(study, legs, legs_error, real, today, output_dir))
        except Exception as exc:  # noqa: BLE001 -- one study's failure never blanks the rest
            logger.warning("rule study %s card failed: %s", getattr(study, "study_id", "?"), exc)
            payload["studies"].append({
                "study_id": getattr(study, "study_id", None),
                "title": getattr(study, "title", None),
                "doc_path": getattr(study, "doc_path", None),
                "status": getattr(study, "status", None),
                "preregistered": None, "live_control_value": None,
                "paused": None, "pause_reason": None,
                "read_state": READ_DATA_UNAVAILABLE,
                "read_state_detail": f"study read failed: {type(exc).__name__}: {exc}",
                "progress": None, "frozen_read": None,
            })
    return payload


def compute_rule_studies(today: Optional[date] = None, output_dir: Optional[str] = None) -> Dict[str, Any]:
    """The ``GET /strategy/rule-studies`` payload (see the module docstring).

    ``today`` (ET date) and ``output_dir`` (where ``rule_studies/<id>_read.json``
    is looked up; default ``settings.OUTPUT_DIR``) are test injection. Never
    raises, never writes."""
    key = (today.isoformat() if today is not None else None,
           str(output_dir) if output_dir is not None else None)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and hit[0] > now:
            return copy.deepcopy(hit[1])
    try:
        payload = _jsonable(_compute(today, output_dir))
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("compute_rule_studies failed: %s", exc)
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "today_et": today.isoformat() if today is not None else None,
            "error": f"rule studies unavailable: {type(exc).__name__}: {exc}",
            "studies": [],
        }  # a failure is not cached: the next request retries
    with _cache_lock:
        _cache[key] = (now + CACHE_TTL_SECONDS, copy.deepcopy(payload))
    return payload
