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

A deferral study (S4, ``kind="deferral"``) reads its ``rule_shadow_deferrals``
rows (strict; unreadable -> ``data_unavailable``) and its progress block holds
exactly the registered fields (extended entries counted, legs per arm by
status, weeks elapsed, the read point, the pending-B count); every other
progress key is null (no agreement rate, no cancelled count, no outcome).

A sizing study (S6, ``kind="sizing"``) reads its ``rule_shadow_sizing`` rows
(strict; unreadable -> ``data_unavailable``) and its progress block holds
exactly the registered fields (entries counted, legs per arm by status, the
divergent count -- weights only --, weeks elapsed, the read point); every
other progress key is null (no agreement rate, no d, no weight sums).

An exit-rules study (S5, ``kind="exit_rules"``) reads like an exit study (the
legs and the real closes; its progress is S2's block plus ``hard_stop`` and
``activation_multiple``, k_act, the multiple every arm stops at). Its
``preregistered`` adds each arm's ``exit_profiles`` and ``multiple_at_activation``;
its frozen file is checked against the exit-rules identity keys too.

``queue`` / ``slots`` (:func:`queue_block`): the rule-study queue
(``execution.rule_study_queue.plan``, read-only) -- each queued study's state
and reasons in registered order, any activation record's time and start date,
and who holds the ``MAX_ACTIVE_STUDIES`` slots and why. On error both are null
with ``queue_error`` set; the cards are unaffected.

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
from typing import Any, Dict, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

__all__ = ["compute_rule_studies", "clear_cache", "queue_block", "study_start", "read_study_legs",
           "count_legs_before_start", "sample_eta", "CACHE_TTL_SECONDS", "READ_STATES"]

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
# One computation in flight: requests that miss the cache together wait for
# it instead of each re-reading the ledger and the decision log.
_compute_lock = threading.Lock()
_cache: Dict[Tuple[Optional[str], Optional[str]], Tuple[float, Dict[str, Any]]] = {}


def clear_cache() -> None:
    """Drop every cached payload (tests; also safe in production)."""
    with _cache_lock:
        _cache.clear()


def _jsonable(obj: Any) -> Any:
    """JSON-safe copy: NaN/inf -> None, numpy scalars -> Python, dates -> ISO."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if type(obj).__name__ in ("NaTType", "NAType"):  # pd.NaT / pd.NA: missing, never "NaT"
        return None
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, Mapping):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return sorted((_jsonable(v) for v in obj), key=repr)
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
    # An unrecognised object is not a value we can vouch for: null, never str(obj).
    logger.debug("rule studies: unserializable %s nulled", type(obj).__name__)
    return None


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


def study_start(study: Any) -> Tuple[Optional[datetime], datetime]:
    """``(rebased_at, starts_at)`` (aware UTC) of a study, through the
    registry's own ``execution.rule_studies.study_rebased_at`` /
    ``study_starts_at`` (S3 amendment 8) when this checkout has them; before
    that merge, never re-based and 00:00 ET of ``start_date``."""
    rebased: Optional[datetime] = None
    starts: Optional[datetime] = None
    try:
        from execution import rule_studies as rs

        fn_rebased = getattr(rs, "study_rebased_at", None)
        fn_starts = getattr(rs, "study_starts_at", None)
        if callable(fn_rebased):
            rebased = fn_rebased(study)
        if callable(fn_starts):
            starts = fn_starts(study)
    except Exception:  # noqa: BLE001 -- the fallback below is the pre-merge definition
        logger.warning("rule studies: study start helpers unavailable", exc_info=True)
    if not isinstance(starts, datetime):
        from zoneinfo import ZoneInfo

        starts = datetime.combine(study.start_date, datetime.min.time(),
                                  tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
    if not isinstance(rebased, datetime):
        rebased = None
    return rebased, starts


def _read_frame_pushdown_supported(store: Any) -> bool:
    """Whether ``store.read_frame`` takes ``since=`` / ``study_ids=`` (the
    S3 amendment-8 store). An older store is read whole, as before."""
    try:
        import inspect

        params = inspect.signature(store.read_frame).parameters
    except (TypeError, ValueError, AttributeError):
        return False
    return "since" in params and "study_ids" in params


def read_study_legs(store: Any, studies: Any, *, strict: bool = True) -> Any:
    """The shadow legs of ``studies`` (registry ``RuleStudy`` objects), with
    each re-based study's pre-re-base legs filtered in SQL.

    One ``read_frame(study_ids=[...])`` for the studies that were never
    re-based, plus one ``read_frame(study_ids=[id], since=starts_at)`` per
    re-based study. The SQL ``since`` keeps a leg whose ``opened_at`` OR
    ``source_entry_ts`` is at or after the cutoff, so it is a superset of
    what ``legs_from_start`` keeps; callers still apply ``legs_from_start``.
    On a store without the pushdown this is ``read_frame(strict=strict)``.
    Ordered by leg id. Raises (when ``strict``) like ``read_frame``."""
    if not _read_frame_pushdown_supported(store):
        return store.read_frame(strict=strict)
    import pandas as pd

    plain: list = []
    frames: list = []
    for study in studies:
        sid = getattr(study, "study_id", None)
        if sid is None:
            continue
        rebased, starts = study_start(study)
        if rebased is None:
            plain.append(str(sid))
        else:
            frames.append(store.read_frame(strict=strict, study_ids=[str(sid)], since=starts))
    frames.insert(0, store.read_frame(strict=strict, study_ids=plain))
    frames = [f for f in frames if f is not None]
    if len(frames) == 1:
        return frames[0]
    non_empty = [f for f in frames if len(f)]
    if not non_empty:
        return frames[0]
    if len(non_empty) == 1:
        df = non_empty[0]
    else:
        import warnings

        # A column that is all None in one frame (e.g. net_ret while every leg
        # is open) is object dtype there; pandas deprecates ignoring all-NA
        # entries in concat, so restore the numeric dtype explicitly.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            df = pd.concat(non_empty, ignore_index=True)
        for col in df.columns:
            if df[col].dtype != object:
                continue
            kinds = {f[col].dtype.kind for f in non_empty if col in f.columns and f[col].notna().any()}
            if kinds and kinds <= {"i", "u", "f"}:
                df[col] = pd.to_numeric(df[col], errors="coerce")
    if "id" in df.columns:
        df = df.sort_values("id", kind="stable").reset_index(drop=True)
    return df


def count_legs_before_start(store: Any, study: Any) -> Optional[int]:
    """How many of a re-based study's legs were entered before its re-base
    instant (``source_entry_ts`` < cutoff): one SQL ``COUNT``, so the legs
    themselves never load. 0 for a never-re-based study (nothing is
    excluded); None when the count cannot be read (shown as unavailable,
    never as 0)."""
    rebased, _starts = study_start(study)
    if rebased is None:
        return 0
    try:
        from sqlalchemy import func, inspect as sa_inspect, select

        from data.rule_shadow_store import RuleShadowLeg

        engine = store.engine
        # The store's own (cached) existence check when it has one.
        has_table = getattr(store, "_has_table", None)
        exists = (has_table(RuleShadowLeg.__tablename__) if callable(has_table)
                  else sa_inspect(engine).has_table(RuleShadowLeg.__tablename__))
        if not exists:
            return 0
        cut = rebased.astimezone(timezone.utc).replace(tzinfo=None)  # the column is naive UTC
        stmt = (select(func.count()).select_from(RuleShadowLeg)
                .where(RuleShadowLeg.study_id == str(study.study_id))
                .where(RuleShadowLeg.source_entry_ts < cut))
        with engine.connect() as conn:
            return int(conn.execute(stmt).scalar_one())
    except Exception:  # noqa: BLE001 -- unavailable, never a fabricated 0
        logger.warning("rule studies: pre-re-base leg count failed", exc_info=True)
        return None


def _start_fields(study: Any) -> Dict[str, Optional[str]]:
    rebased, starts = study_start(study)
    return {"rebased_at": rebased.isoformat() if rebased is not None else None,
            "starts_at": starts.isoformat()}


# Display labels for the entry rules an entry study's control arm pins, in the
# order execution.rule_studies.ENTRY_CONTROL_SETTINGS lists them.
_ENTRY_RULE_LABELS = {
    "max_new_entries_per_day": "Daily entry cap",
    "max_positions_per_sector": "Sector cap",
    "max_runup_20d": "20-day run-up cap",
    "regime_size_floor": "Regime size floor",
    # S3 arm H (amendment 8, #1387); same wording as the webapp's
    # TradeQualityControlsPanel row for PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS.
    "earnings_blackout_days": "Earnings blackout",
}


def _live_rule_number(raw: Any) -> Tuple[bool, Optional[float]]:
    """(readable, value) for a live entry-rule setting; 0 and None mean off
    (value None). A bool, a non-number or a non-finite value is unreadable."""
    if raw is None:
        return True, None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return False, None
    f = float(raw)
    if not math.isfinite(f):
        return False, None
    return True, (None if abs(f) <= 1e-12 else f)


def _entry_rules_check(study: Any, settings_obj: Any) -> Optional[List[Dict[str, Any]]]:
    """For an entry study: each rule's live paper value next to the control
    arm's registered value (``None`` = off), and whether they match. The same
    comparison :func:`execution.rule_studies.pause_reason` makes, laid out per
    rule for the UI. Settings only, never an outcome. None for an exit study
    or when the control arm has no entry profile."""
    if not _is_entry(study):
        return None
    from execution import rule_studies as rs

    prof = dict(getattr(study, "entry_profiles", {}) or {}).get(study.control_arm)
    if prof is None:
        return None
    rows: List[Dict[str, Any]] = []
    for setting, attr in rs.ENTRY_CONTROL_SETTINGS:
        # A profile without the field (an older registry) reads as off, per row;
        # 0 and None both mean off, like the live side and pause_reason.
        _ok, control = _live_rule_number(getattr(prof, attr, None))
        if setting == rs.PAPER_REGIME_FLOOR_KEY:
            floor = rs.paper_regime_floor(settings_obj)
            readable, live = (floor is not None), floor
        else:
            readable, live = _live_rule_number(getattr(settings_obj, setting, None)) \
                if hasattr(settings_obj, setting) else (False, None)
        matches: Optional[bool] = None
        if readable:
            matches = (live is None and control is None) or (
                live is not None and control is not None and abs(live - control) <= 1e-9)
        rows.append({
            "rule": attr,
            "label": _ENTRY_RULE_LABELS.get(attr, attr),
            "setting": setting,
            "live": live,
            "live_readable": readable,
            "control": control,
            "matches": matches,
        })
    # The regime veto: applied on paper by the paper-only switch, or by the
    # regime gates not being skipped in block mode (pause_reason's rule).
    skip = getattr(settings_obj, "PAPER_PIPELINE_SKIP_REGIME_GATES", None)
    veto = getattr(settings_obj, rs.PAPER_REGIME_VETO_KEY, False)
    mode = getattr(settings_obj, "HMM_REGIME_GATE_MODE", None)
    readable = isinstance(skip, bool) and isinstance(veto, bool)
    live_veto: Optional[bool] = (veto or (not skip and mode == "block")) if readable else None
    want_veto = bool(getattr(prof, "regime_veto", False))
    matches_veto: Optional[bool] = None
    if live_veto is not None:
        # pause_reason's rule: a no-veto control also needs the regime gates
        # skipped in size_down mode, so "no veto" alone is not a match.
        matches_veto = live_veto if want_veto else (not live_veto and skip and mode == "size_down")
    rows.append({
        "rule": "regime_veto",
        "label": "Regime veto",
        "setting": rs.PAPER_REGIME_VETO_KEY,
        "live": live_veto,
        "live_readable": readable,
        "control": want_veto,
        "matches": matches_veto,
    })
    return rows


def _preregistered(study: Any) -> Dict[str, Any]:
    return {**_preregistered_core(study), **_start_fields(study)}


def _preregistered_core(study: Any) -> Dict[str, Any]:
    if _is_sizing(study):
        return {
            "start_date": study.start_date.isoformat(),
            "arms": {str(k): float(v) for k, v in sorted(study.arms.items())},
            "control_arm": study.control_arm,
            "control_setting": study.control_setting,
            "planned_entries": int(study.planned_entries),
            "min_divergent": int(study.min_divergent),
            "reference_equity": _float_or_none(study.reference_equity),
            "max_weight_ratio": _float_or_none(study.max_weight_ratio),
            "hard_stop_weeks": int(study.hard_stop_weeks),
            "min_shadow_agreement": float(study.min_shadow_agreement),
            "min_comparable_closes": int(study.min_comparable_closes),
            "one_sided_alpha": float(study.one_sided_alpha),
            "bootstrap_draws": int(study.bootstrap_draws),
            "bootstrap_seed": int(study.bootstrap_seed),
        }
    if _is_exit_rules(study):
        from execution import rule_study_read as rsr

        return {
            "start_date": study.start_date.isoformat(),
            # Every arm at k_act (the resolved study), never the registration's nominal 2.5.
            "arms": {str(k): float(v) for k, v in sorted(study.arms.items())},
            "control_arm": study.control_arm,
            "control_setting": study.control_setting,
            "exit_profiles": dict(sorted(rsr._exit_profile_dicts(study).items())),
            "multiple_at_activation": bool(study.multiple_at_activation),
            "activation_multiple": rsr.activation_multiple(study),
            "planned_entries": int(study.planned_entries),
            "min_divergent": int(study.min_divergent),
            "hard_stop_weeks": int(study.hard_stop_weeks),
            "min_shadow_agreement": float(study.min_shadow_agreement),
            "min_comparable_closes": int(study.min_comparable_closes),
            "one_sided_alpha": float(study.one_sided_alpha),
            "bootstrap_draws": int(study.bootstrap_draws),
            "bootstrap_seed": int(study.bootstrap_seed),
        }
    if _is_deferral(study):
        return {
            "start_date": study.start_date.isoformat(),
            "arms": {str(k): float(v) for k, v in sorted(study.arms.items())},
            "control_arm": study.control_arm,
            "control_setting": study.control_setting,
            "planned_entries": int(study.planned_entries),
            "min_usable_pairs": _int_or_none(study.min_usable_pairs),
            "min_effect": _float_or_none(study.min_effect),
            "hard_stop_weeks": int(study.hard_stop_weeks),
            "min_shadow_agreement": float(study.min_shadow_agreement),
            "min_comparable_closes": int(study.min_comparable_closes),
            "one_sided_alpha": float(study.one_sided_alpha),
            "bootstrap_draws": int(study.bootstrap_draws),
            "bootstrap_seed": int(study.bootstrap_seed),
        }
    if _is_entry(study):
        return {
            "start_date": study.start_date.isoformat(),
            "arms": {str(k): float(v) for k, v in sorted(study.arms.items())},
            "control_arm": study.control_arm,
            "planned_days": _int_or_none(study.planned_days),
            "min_divergent_weeks": _int_or_none(study.min_divergent_weeks),
            "min_agreement_entries": _int_or_none(study.min_agreement_entries),
            "max_row_lost_share": _float_or_none(study.max_row_lost_share),
            "benchmark_symbol": study.benchmark_symbol,
            "hard_stop_weeks": int(study.hard_stop_weeks),
            "min_shadow_agreement": float(study.min_shadow_agreement),
            "one_sided_alpha": float(study.one_sided_alpha),
            "bootstrap_draws": int(study.bootstrap_draws),
            "bootstrap_seed": int(study.bootstrap_seed),
        }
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


_AGREEMENT_COUNTS = ("matches", "comparable", "excluded_non_rule_close", "pending_today")

# Entry studies' progress fields beyond the exit-study block (S3).
_ENTRY_PROGRESS_KEYS = ("sessions", "planned_days", "unobserved_sessions", "sessions_unavailable",
                        "divergent_weeks_per_arm", "min_divergent_weeks", "hard_stop")


def _is_entry(study: Any) -> bool:
    return str(getattr(study, "kind", None) or "exit") == "entry"


def _is_deferral(study: Any) -> bool:
    return str(getattr(study, "kind", None) or "exit") == "deferral"


def _is_sizing(study: Any) -> bool:
    return str(getattr(study, "kind", None) or "exit") == "sizing"


def _is_exit_rules(study: Any) -> bool:
    return str(getattr(study, "kind", None) or "exit") == "exit_rules"


# A deferral study's (S4) progress block before a frozen read: exactly the
# registered fields (reading 14: extended entries counted, legs per arm by
# status, weeks elapsed, the read point, the pending-B count), never an
# outcome, a cancelled count or an agreement rate. The other keys of the
# common shape are null.
_DEFERRAL_PROGRESS_KEYS = ("entries", "legs_per_arm", "weeks_elapsed", "read_point", "read_point_reason",
                           "pending_b", "hard_stop")

# A sizing study's (S6) progress block before a frozen read: exactly the
# registered fields (plan section 3: entries, legs per arm, the divergent
# count -- |w_B - w_A| > 1e-9, weights only --, weeks elapsed, the read point),
# never a d, a weight sum, a verdict or an agreement rate. The other keys of
# the common shape are null.
_SIZING_PROGRESS_KEYS = ("entries", "legs_per_arm", "divergent_pairs_in_cohort", "weeks_elapsed", "read_point",
                         "read_point_reason", "hard_stop")

# An exit-rules study's (S5) progress block adds these to the exit-study block
# (plan section 7): the hard stop and k_act. The rest is S2's block (registered
# fields only: never a d, a verdict, a close reason, a mark or a wait).
_EXIT_RULES_EXTRA_KEYS = ("hard_stop", "activation_multiple")


def _int_or_none(v: Any) -> Optional[int]:
    return None if v is None else int(v)


def _float_or_none(v: Any) -> Optional[float]:
    return None if v is None else float(v)


def _agreement(ag: Any, real_readable: bool) -> Any:
    """The A-shadow agreement; its counts are null (not 0) when the real closes were unreadable."""
    if not isinstance(ag, Mapping) or real_readable:
        return ag
    out = dict(ag)
    for k in _AGREEMENT_COUNTS:
        if k in out:
            out[k] = None
    out["rate"] = None
    return out


def _progress(rep: Optional[Mapping[str, Any]], legs_readable: bool, weeks: Optional[float],
              real_readable: bool = True, entry: bool = False, deferral: bool = False,
              sizing: bool = False, exit_rules: bool = False) -> Dict[str, Any]:
    """Progress block. Leg-derived numbers are null when the legs are unreadable;
    the agreement counts are null when the real closes are (exit studies only:
    an entry study's agreement is against the entry-decision log). An entry
    study's block adds its session counts (``_ENTRY_PROGRESS_KEYS``); an
    exit-rules study's the hard stop and k_act (``_EXIT_RULES_EXTRA_KEYS``)."""
    if exit_rules:
        out = _progress(rep, legs_readable, weeks, real_readable)
        out.update({k: (rep.get(k) if rep is not None and legs_readable else None) for k in _EXIT_RULES_EXTRA_KEYS})
        return out
    if sizing:
        out = {"entries": None, "legs_per_arm": None, "divergent_pairs_in_cohort": None,
               "weeks_elapsed": weeks, "row_lost_share": None, "shadow_agreement": None,
               "read_point": None, "read_point_reason": None, "hard_stop": None}
        if rep is not None and legs_readable:
            out.update({k: rep.get(k) for k in _SIZING_PROGRESS_KEYS})
        return out
    if deferral:
        out = {"entries": None, "legs_per_arm": None, "divergent_pairs_in_cohort": None,
               "weeks_elapsed": weeks, "row_lost_share": None, "shadow_agreement": None,
               "read_point": None, "read_point_reason": None, "pending_b": None, "hard_stop": None}
        if rep is not None and legs_readable:
            out.update({k: rep.get(k) for k in _DEFERRAL_PROGRESS_KEYS})
        return out
    if rep is None or not legs_readable:
        out = {
            "entries": None, "legs_per_arm": None, "divergent_pairs_in_cohort": None,
            "weeks_elapsed": weeks, "row_lost_share": None, "shadow_agreement": None,
            "read_point": None, "read_point_reason": None,
        }
        if entry:
            out.update({k: None for k in _ENTRY_PROGRESS_KEYS})
        else:
            out["guard_blocked_per_arm"] = None
        return out
    if entry:
        out = {
            "entries": rep.get("entries"),
            "legs_per_arm": rep.get("legs_per_arm"),
            "divergent_pairs_in_cohort": None,
            "weeks_elapsed": rep.get("weeks_elapsed"),
            "row_lost_share": rep.get("row_lost_share"),
            "shadow_agreement": rep.get("shadow_agreement"),
            "read_point": rep.get("read_point"),
            "read_point_reason": rep.get("read_point_reason"),
        }
        out.update({k: rep.get(k) for k in _ENTRY_PROGRESS_KEYS})
        return out
    return {
        "entries": rep.get("entries"),
        "legs_per_arm": rep.get("legs_per_arm"),
        "divergent_pairs_in_cohort": rep.get("divergent_pairs_in_cohort"),
        # Disclosure only (backlog F3): legs whose stop the >50% bad-price
        # guard blocked; they stay in d with their real outcome.
        "guard_blocked_per_arm": rep.get("guard_blocked_per_arm"),
        "weeks_elapsed": rep.get("weeks_elapsed"),
        "row_lost_share": rep.get("row_lost_share"),
        "shadow_agreement": _agreement(rep.get("shadow_agreement"), real_readable),
        "read_point": rep.get("read_point"),
        "read_point_reason": rep.get("read_point_reason"),
    }


_ETA_NOTE = ("Counts and arrival rate only. No effect estimate, p-value or arm comparison is shown "
             "before the planned n (docs/experiments/README.md, Rules).")


def sample_eta(study: Any, rep: Optional[Mapping[str, Any]], legs: Any,
               observed_sessions: Any, today: date) -> Dict[str, Any]:
    """The card's ``sample_eta`` block: n, the registered planned n, progress
    and a projected date at the trailing-window rate
    (:func:`shared.study_sample_eta.project_eta`), for the study and per arm.

    Exit studies (S2) count entries toward ``planned_entries``; every arm opens
    one leg per entry, so each arm's n is its legs. Entry studies (S3) read on
    ``planned_days`` OBSERVED sessions shared by every arm: the study row
    projects sessions, and an arm row has its legs entered but no planned n of
    its own. ``rep`` None (legs unreadable) gives null counts with a reason.
    Never touches an outcome: counts and dates only."""
    from datetime import timedelta

    from execution import rule_study_read as rsr
    from shared.study_sample_eta import DEFAULT_WINDOW_DAYS, MIN_ENTRIES_FOR_RATE, project_eta

    _rebased, starts = study_start(study)
    start_day = rsr._et_date(starts) or study.start_date
    hard_stop = study.start_date + timedelta(weeks=int(study.hard_stop_weeks))
    common = dict(today=today, start=start_day, hard_stop=hard_stop)
    block: Dict[str, Any] = {
        "window_days": DEFAULT_WINDOW_DAYS,
        "min_entries": MIN_ENTRIES_FOR_RATE,
        "note": _ETA_NOTE,
        "study": None,
        "arms": {},
    }
    entries = None
    if rep is not None and legs is not None:
        entries = rsr.entry_table(rsr.legs_from_start(legs, study), study)
    if _is_entry(study):
        block["unit"] = "sessions"
        block["planned_n_field"] = "planned_days"
        days = None
        if rep is not None and observed_sessions is not None:
            days = rsr._parse_observed(observed_sessions, study, today)
        block["study"] = project_eta(days, n=(rep or {}).get("sessions"), planned_n=study.planned_days,
                                     unit="sessions", **common)
        per_arm = (rep or {}).get("legs_per_arm") or {}
        for arm in study.arm_ids:
            counts = per_arm.get(arm) if isinstance(per_arm, Mapping) else None
            row = project_eta(None, n=(counts or {}).get("total"), planned_n=None, unit="legs", **common)
            row["eta_unavailable_reason"] = ("no per-arm planned n: every arm reads at the study's "
                                             f"{study.planned_days} planned observed sessions")
            row["is_control"] = arm == study.control_arm
            block["arms"][arm] = row
        return block

    block["unit"] = "entries"
    block["planned_n_field"] = "planned_entries"
    if _is_deferral(study):
        # S4: n is the extended entries (arm A's legs); B opens only for a
        # deferral that is not cancelled, so it has no planned n of its own
        # (its count is in the progress block's legs per arm).
        dates = [rsr._et_date(e["source_entry_ts"]) for e in entries] if entries is not None else None
        block["study"] = project_eta(dates, n=(rep or {}).get("entries"), planned_n=study.planned_entries,
                                     unit="entries", **common)
        for arm in study.arm_ids:
            if arm == study.control_arm:
                row = project_eta(dates, n=len(dates) if dates is not None else None,
                                  planned_n=study.planned_entries, unit="entries", **common)
            else:
                row = project_eta(None, n=None, planned_n=None, unit="legs", **common)
                row["eta_unavailable_reason"] = ("no planned n of its own: B opens only when the BUY still "
                                                 f"stands at the open; the study reads at {study.planned_entries} "
                                                 "extended entries")
            row["is_control"] = arm == study.control_arm
            block["arms"][arm] = row
        return block
    dates = [rsr._et_date(e["source_entry_ts"]) for e in entries] if entries is not None else None
    block["study"] = project_eta(dates, n=(rep or {}).get("entries"), planned_n=study.planned_entries,
                                 unit="entries", **common)
    for arm in study.arm_ids:
        arm_dates = ([rsr._et_date(e["source_entry_ts"]) for e in entries if arm in e["arms"]]
                     if entries is not None else None)
        row = project_eta(arm_dates, n=len(arm_dates) if arm_dates is not None else None,
                          planned_n=study.planned_entries, unit="entries", **common)
        row["is_control"] = arm == study.control_arm
        block["arms"][arm] = row
    return block


def _study_card(study: Any, legs: Any, legs_error: Optional[str], real: Any,
                today: date, output_dir: Optional[str], store: Any = None) -> Dict[str, Any]:
    from execution import rule_studies as rs
    from execution import rule_study_read as rsr
    from settings import settings

    card: Dict[str, Any] = {
        "study_id": study.study_id,
        "title": study.title,
        "doc_path": study.doc_path,
        "status": study.status,
        # "exit" (S2-style ATR-stop arms) unless the registry says otherwise; the UI
        # renders unknown kinds generically.
        "kind": str(getattr(study, "kind", None) or "exit"),
        "preregistered": _preregistered(study),
        "live_control_value": _live_value(settings, study.control_setting),
        "entry_rules_check": None,
        "paused": None,
        "pause_reason": None,
        "read_state": None,
        "read_state_detail": None,
        "progress": None,
        "sample_eta": None,
        "frozen_read": None,
    }
    try:
        card["entry_rules_check"] = _entry_rules_check(study, settings)
    except Exception:  # noqa: BLE001 -- a display aid; the pause state below still fails closed
        logger.warning("rule study %s: entry rules check failed", study.study_id, exc_info=True)
    reason = rs.pause_reason(study)  # fails closed (paused) on any read error
    card["paused"] = reason is not None
    card["pause_reason"] = reason

    weeks = round(rsr.weeks_elapsed(study, today), 2)
    rep = None
    legs_readable = legs_error is None
    # An entry study (S3) reads on the sessions it observed and checks arm A
    # against the live entry decisions: load both (strict reads, as the CLI),
    # so its progress is real and an unreadable source is never shown as empty.
    # No benchmark: compute_results=False stops before any market adjustment.
    entry = _is_entry(study)
    path = (Path(output_dir) / "rule_studies" / f"{study.study_id}_read.json"
            if output_dir is not None else rsr.frozen_read_path(study))
    entry_inputs: Dict[str, Any] = {}
    entry_unavailable: Optional[str] = None
    deferral = _is_deferral(study)
    if deferral:
        # The deferral rows (strict); unreadable -> data_unavailable, never "no entries".
        deferrals, deferrals_error = rsr._load_deferrals(store, study)
        entry_inputs = dict(deferrals=deferrals, deferrals_error=deferrals_error)
        entry_unavailable = deferrals_error
    sizing = _is_sizing(study)
    if sizing:
        # The sizing rows (strict); unreadable -> data_unavailable, never "no entries".
        sizing_rows, sizing_error = rsr._load_sizing(store, study)
        entry_inputs = dict(sizing=sizing_rows, sizing_error=sizing_error)
        entry_unavailable = sizing_error
    if entry:
        observed, observed_error, observed_raised = rsr._load_observed_sessions(store, study)
        entry_inputs = dict(observed_sessions=observed, observed_error=observed_error)
        entry_unavailable = observed_error if observed_raised else None
        if not path.exists():  # a frozen study needs no decision-log read per request
            decisions, decisions_error = rsr._load_entry_decisions(study.start_date)
            entry_inputs["decisions"] = decisions
            entry_unavailable = entry_unavailable or decisions_error
    if legs_readable:
        rep = rsr.build_report(study, legs, real, today, compute_results=False, **entry_inputs)
    card["progress"] = _progress(rep, legs_readable, weeks,
                                 real_readable=entry or real is not None, entry=entry, deferral=deferral,
                                 sizing=sizing, exit_rules=_is_exit_rules(study))
    try:
        card["sample_eta"] = sample_eta(study, rep, legs if legs_readable else None,
                                        entry_inputs.get("observed_sessions"), today)
    except Exception:  # noqa: BLE001 -- a display aid: null, never a guessed date
        logger.warning("rule study %s: sample ETA failed", study.study_id, exc_info=True)

    if path.exists():  # read only; this module never writes it
        try:
            frozen = json.loads(path.read_text())
            if not isinstance(frozen, dict):
                raise ValueError(f"expected a JSON object, got {type(frozen).__name__}")
            # Only a read the CLI froze for THIS study counts: it carries the study id
            # and a results block (the CLI freezes only with every arm's verdict).
            if frozen.get("study_id") != study.study_id:
                raise ValueError(f"study_id {frozen.get('study_id')!r} != {study.study_id!r}")
            if not isinstance(frozen.get("results"), dict) or not frozen["results"]:
                raise ValueError("no per-arm results in the frozen read")
            # A read frozen under earlier arm definitions (a re-base) is never shown
            # as this study's read. File mtime proves nothing (a copy, restore or
            # touch rewrites it), so the check is on the frozen CONTENT: the report
            # embeds the start_date and the arms it was computed under.
            _check_frozen_matches_study(frozen, study)
        except Exception as exc:  # noqa: BLE001
            card["read_state"] = READ_FROZEN_UNREADABLE
            card["read_state_detail"] = f"frozen read unreadable ({path}: {type(exc).__name__}: {exc}); no results shown"
            return card
        card["read_state"] = READ_FROZEN
        card["read_state_detail"] = f"frozen read of {frozen.get('today_et')} ET ({Path(path).name})"
        card["frozen_read"] = frozen
        return card

    # An entry study does not read the real closes (its agreement is against
    # the entry-decision log), so only its own sources make it unavailable.
    real_missing = real is None and not entry
    if legs_error is not None or real_missing or entry_unavailable:
        card["read_state"] = READ_DATA_UNAVAILABLE
        card["read_state_detail"] = legs_error or entry_unavailable or "real main_pipeline closes unreadable"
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



def _arms_equal(frozen_arms: Any, study_arms: Any) -> bool:
    """Arm maps equal by key and numerically by value (JSON floats vs registry)."""
    if not isinstance(frozen_arms, dict) or not isinstance(study_arms, Mapping):
        return False
    if {str(k) for k in frozen_arms} != {str(k) for k in study_arms}:
        return False
    for k, want in study_arms.items():
        got = frozen_arms.get(k, frozen_arms.get(str(k)))
        try:
            if isinstance(want, bool) or isinstance(got, bool):
                if got != want:
                    return False
            elif not math.isclose(float(got), float(want), rel_tol=1e-9, abs_tol=1e-12):
                return False
        except (TypeError, ValueError):
            if got != want:
                return False
    return True


def _check_frozen_matches_study(frozen: Dict[str, Any], study: Any) -> None:
    """Raise ValueError unless the frozen report was computed under this study's
    current start_date and arms.

    A PRESENT value that differs always rejects. An ABSENT key rejects only a
    re-based study (``study_start`` rebased is not None): the CLI's report has
    embedded both keys since it was written, so a genuine file always has them,
    but a never-re-based study's arms cannot have changed, so a legacy file
    without them is still that study's read. A re-based study fails closed."""
    rebased, _starts = study_start(study)
    missing_ok = rebased is None
    want_start = study.start_date.isoformat()
    if "start_date" in frozen or not missing_ok:
        if frozen.get("start_date") != want_start:
            raise ValueError(f"frozen under start_date {frozen.get('start_date')!r}, study starts "
                             f"{want_start!r}: it read the earlier arm definitions")
    if "arms" in frozen or not missing_ok:
        if not _arms_equal(frozen.get("arms"), study.arms):
            raise ValueError(f"frozen under arms {frozen.get('arms')!r}, study arms are "
                             f"{dict(study.arms)!r}: it read the earlier arm definitions")
    # The registry's own freeze identity (S3 amendment 8) when this checkout
    # has it, with its rules: a file without ``rebased_at`` counts as
    # ``rebased_at=None``; one without ``entry_profiles`` is not judged on them.
    want_rebased = rebased.isoformat() if rebased is not None else None
    want_profiles = None
    try:
        from execution import rule_study_read as rsr

        ident_fn = getattr(rsr, "freeze_identity", None)
        if callable(ident_fn):
            ident = ident_fn(study)
            want_rebased = ident.get("rebased_at")
            want_profiles = ident.get("entry_profiles")
    except Exception:  # noqa: BLE001 -- the rebased_at check below still runs
        logger.warning("rule studies: freeze_identity unavailable", exc_info=True)
    if frozen.get("rebased_at") != want_rebased:
        raise ValueError(f"frozen under rebased_at {frozen.get('rebased_at')!r}, study re-based at "
                         f"{want_rebased!r}: it read the earlier arm definitions")
    if _is_deferral(study) or _is_sizing(study) or _is_exit_rules(study):
        try:
            from execution import rule_study_read as rsr

            ident = rsr.freeze_identity(study)
            keys = (rsr.DEFERRAL_IDENTITY_KEYS if _is_deferral(study)
                    else rsr.SIZING_IDENTITY_KEYS if _is_sizing(study) else rsr.EXIT_RULES_IDENTITY_KEYS)
            for key in keys:
                if key not in frozen or json.loads(json.dumps(frozen.get(key))) != json.loads(json.dumps(ident.get(key))):
                    raise ValueError(f"frozen under a different {key}: it read an earlier definition")
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001 -- fail closed: not shown as this study's read
            raise ValueError(f"{study.kind} identity unavailable: {type(exc).__name__}") from exc
    if want_profiles is not None and "entry_profiles" in frozen:
        try:
            same = json.loads(json.dumps(frozen.get("entry_profiles"))) == json.loads(json.dumps(want_profiles))
        except (TypeError, ValueError):
            same = False
        if not same:
            raise ValueError("frozen under different entry profiles: it read the earlier arm definitions")


def _split_reason(reason: Any, state: Optional[str] = None) -> List[str]:
    """``plan()`` joins a *queued* row's reason codes with "; "; a code's own
    detail is in parentheses and never contains "; ". Any other state (the
    ``activation_*`` ones) carries free text, possibly a raw exception string
    containing "; ", so it stays one item. ``state=None`` means a queue-code
    string (the splitting behaviour)."""
    if not isinstance(reason, str) or not reason.strip():
        return []
    if state is not None and state != "queued":
        return [reason.strip()]
    return [p.strip() for p in reason.split("; ") if p.strip()]


def queue_block() -> Dict[str, Any]:
    """``{"queue", "slots", "queue_error"}`` for the payload, from
    ``execution.rule_study_queue.plan()`` (read-only: it never writes an
    activation record, a read or a setting). ``queue`` rows, in registered
    order: ``study_id``, ``title``, ``doc_path``, ``position``, ``state``
    (``queued`` | ``due`` | ``active`` | ``activation_unreadable`` |
    ``activation_stale`` | ``activation_orphan``), ``reason`` (as ``plan()``
    gives it) and ``reasons`` (split into codes such as
    ``collection_not_built``, ``waiting_for_slot``, ``queued_behind:<id>``,
    ``waiting_for:<id> (why)``), ``waits_for``, and from the activation record
    ``activated_at``, ``start_date``, ``controls_in_force``. ``slots``:
    ``max``, ``held``, ``holders`` (``study_id``, ``why``), ``over_cap``.
    Never raises: on error both are null and ``queue_error`` says why."""
    try:
        from execution import rule_studies as rs
        from execution import rule_study_queue as rsq

        p = rsq.plan()
        waits = {q.study_id: list(q.waits_for) for q in rs.STUDY_QUEUE}
        records: Dict[str, Any] = {}
        try:
            for e in rs.resolved_queue():
                records[e["queued"].study_id] = e.get("activation") or {}
        except Exception:  # noqa: BLE001 -- the rows still carry activated_at/start_date
            records = {}
        rows = []
        for r in p.get("rows") or []:
            rec = records.get(r.get("study_id")) or {}
            controls = rec.get("controls_in_force")
            rows.append({
                "study_id": r.get("study_id"), "title": r.get("title"), "doc_path": r.get("doc_path"),
                "position": r.get("position"), "state": r.get("state"), "reason": r.get("reason"),
                "reasons": _split_reason(r.get("reason"), r.get("state")), "waits_for": waits.get(r.get("study_id"), []),
                "activated_at": r.get("activated_at"), "start_date": r.get("start_date"),
                "controls_in_force": dict(controls) if isinstance(controls, Mapping) else None,
            })
        holders = [{"study_id": h.get("study_id"), "why": h.get("why")} for h in p.get("holders") or []]
        slots = {"max": p.get("max"), "held": len(holders), "holders": holders,
                 "over_cap": bool(p.get("over_cap"))}
        return {"queue": rows, "slots": slots, "queue_error": None}
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6: an honest unavailable, never an empty queue
        logger.warning("rule studies: queue unavailable: %s", exc)
        return {"queue": None, "slots": None, "queue_error": f"queue unavailable: {type(exc).__name__}: {exc}"}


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
    payload.update(queue_block())
    legs, legs_error, store = None, None, None
    try:
        from data.rule_shadow_store import RuleShadowStore

        store = RuleShadowStore(readonly=True)
        legs = read_study_legs(store, rs.registered_studies(), strict=True)
    except Exception as exc:  # noqa: BLE001 -- reported; never shown as an empty ledger
        legs_error = f"shadow legs unreadable: {type(exc).__name__}: {exc}"
    real = rsr._load_real_closes()  # None when unreadable

    # RULE_STUDIES plus any activated queued study (resolved with its activation
    # start date); a queued study that is not active has no card (no legs).
    for study in rs.registered_studies():
        try:
            payload["studies"].append(_study_card(study, legs, legs_error, real, today, output_dir, store))
        except Exception as exc:  # noqa: BLE001 -- one study's failure never blanks the rest
            logger.warning("rule study %s card failed: %s", getattr(study, "study_id", "?"), exc)
            payload["studies"].append({
                "study_id": getattr(study, "study_id", None),
                "title": getattr(study, "title", None),
                "doc_path": getattr(study, "doc_path", None),
                "status": getattr(study, "status", None),
                "kind": str(getattr(study, "kind", None) or "exit"),
                "preregistered": None, "live_control_value": None,
                "entry_rules_check": None,
                "paused": None, "pause_reason": None,
                "read_state": READ_DATA_UNAVAILABLE,
                "read_state_detail": f"study read failed: {type(exc).__name__}: {exc}",
                "progress": None, "sample_eta": None, "frozen_read": None,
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
    with _compute_lock:
        with _cache_lock:  # filled while this request waited for the lock?
            hit = _cache.get(key)
            if hit is not None and hit[0] > time.monotonic():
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
                "queue": None, "slots": None, "queue_error": "rule studies unavailable",
            }  # a failure is not cached: the next request retries
        with _cache_lock:
            _cache[key] = (time.monotonic() + CACHE_TTL_SECONDS, copy.deepcopy(payload))
        return payload
