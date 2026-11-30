"""The rule-study queue: who holds a slot, and activating the next study.

Plan: ``.claude/study_automation_d1_implementation_plan.md`` Part 2 (approved
2026-11-27, with the operator's answers). Registry: ``execution/rule_studies.py``
(``STUDY_QUEUE``, ``MAX_ACTIVE_STUDIES``, the activation-record readers).

**Slots.** A study holds a slot while it is active and its shadow read
(``OUTPUT_DIR/rule_studies/<study>_read.json``) is not frozen. It SETTLES when
that file exists, parses, is not stale for the registry
(``rule_study_read._frozen_is_stale``) and is not a pending or failed read: then
it opens no new shadow legs (``rule_shadow``), an entry study's rule-arm paper
sleeves open no new entries (``rule_arm_sleeves``, operator answer 4), and the
slot is free. An unreadable or stale frozen file never frees a slot. A queued
study whose activation record is unreadable, stale or orphaned holds a slot
too (fail closed). :func:`slot_holders` must stay <= ``MAX_ACTIVE_STUDIES``
(5 since 2026-11-30: S2..S6 run concurrently, so S4, S6 and S5 activate in one
pass when S2 and S3 hold the other two slots and S5 no longer ``waits_for`` S2).

**Activation** (:func:`activate_due`, run by ``scripts/rule_study_queue.py`` on
the daily rule-evidence timer, after the promotion). Strict registration order
(operator answer 1): the first queued study is due when its collection code
exists (``rule_studies.collection_ready``), every study it ``waits_for`` has
settled (read frozen, and its promotion terminal or nothing to adopt), and a
slot is free. An exit-rules study (S5) that takes the live ATR multiple at
activation is also held while that multiple is unusable (``control_unavailable``:
missing, non-numeric, non-finite or <= 0, e.g. 0 = stops off; S5 operator
answer N4), so it is never activated with nothing to take; any usable value is
taken (there is no "differs from 2.5" hold). If the head is not due, nothing
behind it activates, and the slot stays empty. A due study gets a write-once activation record
(``rule_studies.activation_path``, a hard-link publish, so it can never be
overwritten) holding the activation time, ``start_date`` (the ET day after
it: no partial session), the frozen reads in force, the slots, the registered
definition's identity, the control settings' live values and the code
commit; then one push and a draft dated note
``OUTPUT_DIR/rule_studies/<study>_activation_note.md``. Nothing here writes a
setting, places an order or deactivates a study.
``RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED`` off: the step reports what it would
activate and writes nothing.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import subprocess  # nosec B404 -- one bounded, fixed `git rev-parse HEAD`
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from zoneinfo import ZoneInfo

from execution import rule_studies as rs

logger = logging.getLogger(__name__)

_ET = ZoneInfo("America/New_York")
_REPO_ROOT = Path(__file__).resolve().parent.parent

#: Display states of a queue row beyond rule_studies' QSTATE_*.
ROW_DUE = "due"
ROW_ACTIVATED_NOW = "activated_now"
ROW_WOULD_ACTIVATE = "would_activate"

ACTIVATED_BY = "scripts/rule_study_queue.py"
_NOT_FROZEN_KEYS = ("read_pending", "frozen_read_error", "data_unavailable")


# ---------------------------------------------------------------------------
# Frozen reads and settling
# ---------------------------------------------------------------------------

def frozen_read(study: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str], str]:
    """``(read, sha256, why)``: the study's usable frozen shadow read, or None
    with why not (``no_frozen_read``, ``read_unreadable``, ``read_stale``,
    ``read_not_frozen``). Never raises."""
    try:
        from execution import rule_study_read as rsr  # noqa: PLC0415

        path = Path(rsr.frozen_read_path(study))
        if not path.exists():
            return None, None, "no_frozen_read"
        raw = path.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        try:
            rd = json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            return None, sha, f"read_unreadable ({type(exc).__name__})"
        if not isinstance(rd, dict) or rd.get("study_id") != study.study_id:
            return None, sha, "read_unreadable (not this study's read)"
        stale = rsr._frozen_is_stale(study, rd)
        if stale is not None:
            return None, sha, f"read_stale ({stale} changed)"
        for bad in _NOT_FROZEN_KEYS:
            if rd.get(bad):
                return None, sha, f"read_not_frozen ({bad})"
        return rd, sha, ""
    except Exception as exc:  # noqa: BLE001 -- unreadable: not frozen, slot kept
        return None, None, f"read_unreadable ({type(exc).__name__}: {exc})"


def read_is_frozen(study: Any) -> bool:
    """True when the study's shadow read is frozen and usable: the study is
    settling (no new shadow legs, no new rule-arm entries, no slot)."""
    return frozen_read(study)[0] is not None


def is_settled(study_id: str, store: Any = None) -> Tuple[bool, str]:
    """``(settled, why)``: the study's read is frozen and its promotion has
    nothing left to do (no recommended arm, or a terminal promotion row:
    applied, rolled back or expired). Fails closed (not settled) on any read
    error."""
    st = rs.get_study(study_id)
    if st is None:
        return False, "not active"
    rd, _sha, why = frozen_read(st)
    if rd is None:
        return False, f"its read is not frozen ({why})"
    if not rd.get("recommended_arm"):
        return True, "read frozen, nothing to adopt"
    try:
        if store is None:
            from data.rule_study_promotion_store import RuleStudyPromotionStore  # noqa: PLC0415

            store = RuleStudyPromotionStore()
        row = store.terminal_row(study_id)
    except Exception as exc:  # noqa: BLE001
        return False, f"promotion state unreadable ({type(exc).__name__})"
    if row is None:
        return False, "read frozen, its promotion is still pending"
    return True, f"promotion {row.get('status')}"


# ---------------------------------------------------------------------------
# Slots and the queue plan (read-only)
# ---------------------------------------------------------------------------

def slot_holders(entries: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, str]]:
    """``[{"study_id", "why"}]``: every active study whose read is not frozen,
    plus every queued study whose activation record is unusable."""
    entries = rs.resolved_queue() if entries is None else entries
    out: List[Dict[str, str]] = []
    for st in rs.active_studies():
        rd, _sha, why = frozen_read(st)
        if rd is None:
            out.append({"study_id": st.study_id, "why": f"collecting ({why})"})
    for e in entries:
        if e["state"] in rs.SLOT_HOLDING_BAD_STATES:
            out.append({"study_id": e["queued"].study_id, "why": f"{e['state']}: {e['reason']}"})
    return out


#: A queue reason (S5, operator answer N4): the live multiple an exit-rules
#: study would take at activation is unusable, so it is held queued.
REASON_CONTROL_UNAVAILABLE = "control_unavailable"


def _control_unavailable(q: Any, settings_obj: Any) -> Optional[str]:
    """``control_unavailable:<KEY>=<live>`` when ``q`` is an exit-rules study
    (S5) whose live ``PAPER_PIPELINE_ATR_STOP_MULTIPLE`` is unusable, else
    None. Only that kind: no other study takes a value at activation."""
    defn = getattr(q, "definition", None)
    if getattr(defn, "kind", None) != rs.KIND_EXIT_RULES:
        return None
    if rs.live_deferral_multiple(settings_obj) is not None:
        return None
    try:
        raw = getattr(settings_obj, rs.EXIT_RULES_MULTIPLE_KEY, None)
    except Exception:  # noqa: BLE001 -- unreadable is unusable
        raw = None
    return f"{REASON_CONTROL_UNAVAILABLE}:{rs.EXIT_RULES_MULTIPLE_KEY}={raw!r}"


def plan(*, store: Any = None, settings_obj: Any = None) -> Dict[str, Any]:
    """The queue as it stands: ``{"max", "holders", "over_cap", "rows",
    "due"}``. Read-only. ``rows`` (queue order) carry ``study_id``,
    ``position``, ``state``, ``reason``, ``activated_at``, ``start_date``;
    ``due`` are the queue entries this pass may activate, in order.
    ``settings_obj`` (default the live settings) is read for an exit-rules
    study's ``control_unavailable`` hold only."""
    if settings_obj is None:
        from settings import settings as settings_obj  # noqa: PLC0415
    entries = rs.resolved_queue()
    holders = slot_holders(entries)
    free = rs.MAX_ACTIVE_STUDIES - len(holders)
    rows: List[Dict[str, Any]] = []
    due: List[Dict[str, Any]] = []
    blocked: Optional[str] = None
    for e in entries:
        q = e["queued"]
        rec = e.get("activation") or {}
        row = {"study_id": q.study_id, "position": q.position, "title": q.title, "doc_path": q.doc_path,
               "state": e["state"], "reason": e["reason"],
               "activated_at": rec.get("activated_at"), "start_date": rec.get("start_date")}
        rows.append(row)
        if e["state"] != rs.QSTATE_QUEUED:
            continue
        own: List[str] = []
        if not rs.collection_ready(q):
            own.append("collection_not_built")
        if blocked is not None:
            row["reason"] = "; ".join([f"queued_behind:{blocked}"] + own)
            continue
        for w in q.waits_for:
            ok, why = is_settled(w, store=store)
            if not ok:
                own.append(f"waiting_for:{w} ({why})")
        held = _control_unavailable(q, settings_obj)
        if held is not None:
            own.append(held)
        if free - len(due) <= 0:
            own.append("waiting_for_slot")
        if own:
            row["reason"] = "; ".join(own)
            blocked = q.study_id
            continue
        row["state"], row["reason"] = ROW_DUE, None
        due.append(e)
    return {"max": rs.MAX_ACTIVE_STUDIES, "holders": holders,
            "over_cap": len(holders) > rs.MAX_ACTIVE_STUDIES, "rows": rows, "due": due}


# ---------------------------------------------------------------------------
# Activation (writes)
# ---------------------------------------------------------------------------

def _code_commit() -> Optional[str]:
    try:
        out = subprocess.run(  # nosec B603 B607 -- fixed argv, no shell
            ["git", "-C", str(_REPO_ROOT), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10,
        )
        sha = out.stdout.strip()
        return sha if out.returncode == 0 and sha else None
    except Exception:  # noqa: BLE001
        return None


def _doc_sha(rel: str) -> Optional[str]:
    try:
        return hashlib.sha256((_REPO_ROOT / rel).read_bytes()).hexdigest()
    except Exception:  # noqa: BLE001
        return None


def control_keys(study: Any) -> List[str]:
    """The settings whose live values the activation records: the study's
    control setting, an entry study's entry rules and regime handling, its
    baseline settings, and ``extra["record_settings"]`` (a D2 definition's own
    controls, e.g. S6's probe weight)."""
    keys = {study.control_setting}
    if study.kind == rs.KIND_ENTRY:
        keys |= {k for k, _ in rs.ENTRY_CONTROL_SETTINGS}
        keys |= {rs.PAPER_REGIME_VETO_KEY, "PAPER_PIPELINE_SKIP_REGIME_GATES", "HMM_REGIME_GATE_MODE"}
    keys |= set(study.baseline_settings)
    keys |= {str(k) for k in (dict(study.extra or {}).get("record_settings") or ())}
    return sorted(keys)


def _json_value(v: Any) -> Any:
    try:
        json.dumps(v)
        return v
    except (TypeError, ValueError):
        return str(v)


def build_record(q: Any, now: datetime, holders_before: List[Dict[str, str]], settings_obj: Any = None) -> Dict[str, Any]:
    """The activation record of queue entry ``q`` at ``now`` (pure but for the
    reads of the frozen files, the doc hash and the git commit)."""
    if settings_obj is None:
        from settings import settings as settings_obj  # noqa: PLC0415
    defn = q.definition
    now_utc = now.astimezone(timezone.utc)
    start = now_utc.astimezone(_ET).date() + timedelta(days=1)
    frozen = []
    for st in rs.active_studies():
        rd, sha, _why = frozen_read(st)
        if rd is not None:
            from execution import rule_study_read as rsr  # noqa: PLC0415

            frozen.append({"study_id": st.study_id, "read_path": str(rsr.frozen_read_path(st)),
                           "sha256": sha, "today_et": rd.get("today_et")})
    return {
        "study_id": q.study_id,
        "position": q.position,
        "title": q.title,
        "doc_path": q.doc_path,
        "doc_sha256": _doc_sha(q.doc_path),
        "registered_on": q.registered_on.isoformat(),
        "activated_at": now_utc.isoformat(),
        "activated_by": ACTIVATED_BY,
        "start_date": start.isoformat(),
        "definition_identity": rs.definition_identity(defn),
        "frozen_reads": frozen,
        "slots": {"max": rs.MAX_ACTIVE_STUDIES, "held_before": holders_before,
                  "held_after": holders_before + [{"study_id": q.study_id, "why": "activated"}]},
        "waits_for": list(q.waits_for),
        "controls_in_force": {k: _json_value(getattr(settings_obj, k, None)) for k in control_keys(defn)},
        "code_commit": _code_commit(),
    }


def draft_note(rec: Dict[str, Any]) -> str:
    controls = ", ".join(f"`{k}` = {v!r}" for k, v in rec["controls_in_force"].items())
    freed = ", ".join(f"{f['study_id']} (frozen {f.get('today_et')})" for f in rec["frozen_reads"]) or "none"
    return (f"- {rec['activated_at'][:10]}: **activated** by {rec['activated_by']} at {rec['activated_at']} "
            f"(queue position {rec['position']}). Collection starts {rec['start_date']}; the planned n, "
            f"the read point and the hard stop count from then. Frozen reads in force: {freed}. "
            f"Controls in force: {controls}. Activation record: "
            f"`OUTPUT_DIR/rule_studies/{rec['study_id']}_activation.json`. Nothing above is edited by this note.\n")


@contextmanager
def _queue_lock() -> Iterator[None]:
    from settings import settings  # noqa: PLC0415

    d = Path(settings.OUTPUT_DIR) / "rule_studies"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / ".queue.lock", "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _publish_once(path: Path, text: str) -> bool:
    from execution.rule_study_read import _publish_once as publish  # noqa: PLC0415

    return publish(path, text)


def _notify(notifier: Optional[Callable[..., Any]], title: str, message: str, priority: str) -> None:
    try:
        if notifier is None:
            import alerting  # noqa: PLC0415

            notifier = alerting.notify
        notifier(title, message, priority)
    except Exception:  # noqa: BLE001 -- a push never fails the step
        logger.warning("rule-study queue: alert failed", exc_info=True)


def activate_due(*, now: Optional[datetime] = None, dry_run: bool = False,
                 notifier: Optional[Callable[..., Any]] = None, settings_obj: Any = None,
                 store: Any = None) -> Dict[str, Any]:
    """One pass of the queue. ``{"ok", "enabled", "dry_run", "activated",
    "rows", "holders", "max", "over_cap", "errors"}``. Never raises."""
    if settings_obj is None:
        from settings import settings as settings_obj  # noqa: PLC0415
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    enabled = bool(getattr(settings_obj, "RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED", False))
    out: Dict[str, Any] = {"ok": True, "enabled": enabled, "dry_run": bool(dry_run), "activated": [],
                           "rows": [], "holders": [], "max": rs.MAX_ACTIVE_STUDIES, "over_cap": False,
                           "errors": []}
    try:
        with _queue_lock():
            for _attempt in range(len(rs.STUDY_QUEUE) + 2):
                p = plan(store=store, settings_obj=settings_obj)
                out.update(rows=p["rows"], holders=p["holders"], over_cap=p["over_cap"])
                if p["over_cap"]:
                    out["ok"] = False
                    _notify(notifier, "Rule-study queue: over the cap",
                            f"{len(p['holders'])} studies hold slots (max {rs.MAX_ACTIVE_STUDIES}): "
                            + ", ".join(h["study_id"] for h in p["holders"])
                            + ". Nothing was activated; see docs/RUNBOOK.md 3.27.", "high")
                    return out
                if not p["due"]:
                    break
                e = p["due"][0]
                q = e["queued"]
                if dry_run or not enabled:
                    for r in out["rows"]:
                        if any(r["study_id"] == d["queued"].study_id for d in p["due"]):
                            r["state"] = ROW_WOULD_ACTIVATE
                            r["reason"] = ("dry run" if dry_run else
                                           "RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED is off: nothing written")
                    break
                rec = build_record(q, now, p["holders"], settings_obj)
                path = rs.activation_path(q.study_id)
                try:
                    published = _publish_once(path, json.dumps(rec, indent=2, default=str))
                except Exception as exc:  # noqa: BLE001
                    out["ok"] = False
                    out["errors"].append(f"{q.study_id}: could not write {path}: {type(exc).__name__}: {exc}")
                    break
                if not published:
                    continue  # another run wrote it: re-plan from the files
                out["activated"].append(q.study_id)
                try:
                    _publish_once(path.with_name(f"{q.study_id}_activation_note.md"), draft_note(rec))
                except Exception:  # noqa: BLE001 -- the note is a convenience
                    logger.warning("rule-study queue: activation note not written", exc_info=True)
                _notify(notifier, f"Rule study {q.study_id} activated",
                        f"Queue position {q.position}. Collection starts {rec['start_date']}. "
                        f"Frozen reads in force: {', '.join(f['study_id'] for f in rec['frozen_reads']) or 'none'}. "
                        f"Record: {path}", "default")
            for r in out["rows"]:
                if r["study_id"] in out["activated"]:
                    r["state"] = ROW_ACTIVATED_NOW
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        out["ok"] = False
        out["errors"].append(f"{type(exc).__name__}: {exc}")
    if any(r["state"] in rs.SLOT_HOLDING_BAD_STATES for r in out["rows"]):
        out["ok"] = False
    return out
