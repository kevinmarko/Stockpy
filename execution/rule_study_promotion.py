"""Stage 3: paper-only auto-adoption of a rule study's frozen winner.

Plan: ``.claude/rule_study_promotion_implementation_plan.md``. When a
pre-registered rule study's single FROZEN shadow read recommends an arm with
verdict ADOPT (and, for an entry study, its frozen paper-sleeve read does not
contradict the shadow), the arm's ONE rule is written to the paper pipeline
through the runtime-flags store (``runtime_flags_writer.write_override``),
with an audit row (``data/rule_study_promotion_store.py``), a push alert and a
one-step rollback (:func:`rollback`).

Safety properties (each pinned by ``tests/test_rule_study_promotion.py``):

* The module can only ever write :data:`ALLOWED_KEYS`, six paper-only
  ``PAPER_PIPELINE_*`` settings. Never PAPER_TRADING, ADVISORY_ONLY, a
  Robinhood, queue-mode, notional-cap, secret or bootstrap key.
* The change is DERIVED from the registry (``execution/rule_studies.py``), not
  hard-coded: exactly one key may differ between the arm and the control arm,
  else ``registry_arm_not_single_change`` and nothing is written. S3's arm F
  (``regime_veto``) writes ``PAPER_PIPELINE_REGIME_VETO_ENABLED``, the rule
  the arm measured.
* It acts on a frozen read only, on its ``recommended_arm`` only (no fallback
  to another ADOPT arm), once per study, only while the live value still
  equals the control arm's (an entry study: while the rest of arm A's
  baseline holds too, :func:`pause_reason` apart from the shared exit rule),
  and never while another active study that reads the key as one of its own
  control settings has not settled (its read not frozen, or its own
  promotion still pending), paused or not.
* One promotion slot per study (the store's partial unique index): a run
  takes it with an ``applying`` intent row BEFORE writing, then re-reads the
  runtime-flags store and the effective value, so an overlapping run or an
  outside change can never be overwritten with a stale "before" value. A run
  that dies between its write and its audit row is recovered by a later run
  (:func:`_recover`); a run whose audit row fails after the write undoes the
  write.
* Fail closed, never raise (CONSTRAINT #6): every decision returns a
  :class:`PromotionResult` with a reason; a failed write is recorded and
  alerted, never swallowed. Alert failures never propagate.
* ``RULE_STUDY_AUTO_ADOPT_ENABLED`` off, or ``dry_run``: the decision is made
  and reported, nothing is written (no setting, no row, no alert).

Never fabricates (CONSTRAINT #4): a live value that cannot be read is
"unavailable" and refuses the promotion.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from execution.rule_studies import (
    ENTRY_CONTROL_SETTINGS,
    KIND_ENTRY,
    KIND_EXIT,
    PAPER_REGIME_FLOOR_KEY,
    PAPER_REGIME_VETO_KEY,
    RULE_STUDIES,
    RuleStudy,
    active_studies,
    paper_regime_floor,
    pause_reason,
)

logger = logging.getLogger(__name__)

#: The only settings this module may write (all paper-only; see module doc).
ALLOWED_KEYS = frozenset({
    "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY",
    "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR",
    "PAPER_PIPELINE_MAX_RUNUP_20D",
    "PAPER_PIPELINE_ATR_STOP_MULTIPLE",
    PAPER_REGIME_FLOOR_KEY,
    PAPER_REGIME_VETO_KEY,
})

#: Read (never written) by an entry study's control check.
SKIP_REGIME_GATES_KEY = "PAPER_PIPELINE_SKIP_REGIME_GATES"
REGIME_GATE_MODE_KEY = "HMM_REGIME_GATE_MODE"
#: Boolean allowlisted keys.
_BOOL_KEYS = frozenset({PAPER_REGIME_VETO_KEY})
#: Cap-style keys where None and 0 both mean "rule off".
_INT_CAP_KEYS = frozenset({
    "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY",
    "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR",
})
_OFF_IS_ZERO_KEYS = _INT_CAP_KEYS | {"PAPER_PIPELINE_MAX_RUNUP_20D"}

VERDICT_ADOPT = "ADOPT"  # pinned equal to execution.rule_study_read.VERDICT_ADOPT by a test
SLEEVE_STATUS_FROZEN = "frozen"  # likewise SLEEVE_STATUS_FROZEN

#: Waiting runs (sleeve read not frozen) before the one "still waiting" alert.
WAITING_ALERT_AFTER_RUNS = 5
#: An ``applying`` row younger than this is a run in flight, not a crash:
#: a later run leaves it alone (an apply takes seconds).
RECOVERY_MIN_AGE_SECONDS = 600

_TOL = 1e-9
ACTOR_PREFIX = "rule_study_promotion"
#: Appended to every "applied" alert and result reason.
APPLIES_NOTE = "applies at the daemon's next wake (runtime-flags refresh)"

# Result statuses. The first six are recorded in the audit table.
S_APPLIED = "applied"
S_ROLLED_BACK = "rolled_back"
S_DEFERRED = "deferred"
S_WAITING = "waiting_sleeve_read"
S_REFUSED = "refused"
S_FAILED = "failed"
S_SKIPPED = "skipped"  # nothing to act on (no frozen read, not ADOPT, already promoted)
S_DISABLED = "disabled"  # RULE_STUDY_AUTO_ADOPT_ENABLED off: decided, nothing written
S_WOULD_APPLY = "would_apply"  # dry run
S_WOULD_RECOVER = "would_recover"  # dry run, an interrupted apply to recover
S_WOULD_ROLLBACK = "would_rollback"  # dry run
#: Statuses the CLI reports with exit code 2.
BAD_STATUSES = frozenset({S_REFUSED, S_FAILED})


@dataclass
class PromotionResult:
    """One structured decision. ``wrote`` is True only if a setting changed
    (and stayed changed) in this run."""

    study_id: str
    status: str
    reason: str
    arm: Optional[str] = None
    key: Optional[str] = None
    value_before: Any = None
    value_after: Any = None
    promotion_id: Optional[int] = None
    wrote: bool = False
    dry_run: bool = False
    attempts: Optional[int] = None

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Change:
    """The one setting an arm changes versus the control arm."""

    key: str
    value: Any  # what the arm wants
    control_value: Any  # what the control arm (the live setting) has


@dataclass
class _Decision:
    action: str  # skip | wait | defer | refuse | apply | recover | busy
    reason: str
    status: str = S_SKIPPED  # result status when the action is not apply
    arm: Optional[str] = None
    change: Optional[Change] = None
    value_before: Any = None
    read_path: Optional[str] = None
    read_sha256: Optional[str] = None
    sleeve_sha256: Optional[str] = None
    alert: bool = False  # alert when this decision is first recorded
    intent: Optional[Dict[str, Any]] = None  # the applying row (recover)


# ---------------------------------------------------------------------------
# Value helpers
# ---------------------------------------------------------------------------


def _enc(value: Any) -> str:
    return json.dumps(value)


def _dec(text: Optional[str]) -> Any:
    return None if text is None else json.loads(text)


def _num(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def _values_equal(a: Any, b: Any) -> bool:
    """Equality of two setting values; None / non-finite never equals anything."""
    if a is None or b is None:
        return False
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    na, nb = _num(a), _num(b)
    return na is not None and nb is not None and abs(na - nb) <= _TOL


def _live_value(key: str, settings_obj: Any) -> Any:
    """The effective value of an allowlisted key on ``settings_obj`` (None =
    unavailable).

    The regime floor is the effective paper floor (the paper setting, else
    HMM_BEAR_MIN_SIZE_MULTIPLIER); a cap's None/0 both mean off and read as 0.
    """
    if key == PAPER_REGIME_FLOOR_KEY:
        return paper_regime_floor(settings_obj)
    raw = getattr(settings_obj, key, None)
    if key in _BOOL_KEYS:
        return raw if isinstance(raw, bool) else None
    if key in _OFF_IS_ZERO_KEYS and raw is None:
        return 0
    return raw if _num(raw) is not None else None


def _off_zero(key: str, value: Any) -> Any:
    """A profile's cap value in the written form: None (off) -> 0, int caps int."""
    if value is None:
        return 0 if key in _INT_CAP_KEYS else 0.0
    return int(value) if key in _INT_CAP_KEYS else float(value)


def control_keys(study: RuleStudy) -> FrozenSet[str]:
    """Every setting ``study``'s control check (:func:`pause_reason`) reads:
    its exit rule, and for an entry study the entry caps, the paper regime
    floor and the regime handling."""
    keys = {study.control_setting}
    if study.kind == KIND_ENTRY:
        keys |= {k for k, _ in ENTRY_CONTROL_SETTINGS}
        keys |= {PAPER_REGIME_VETO_KEY, SKIP_REGIME_GATES_KEY, REGIME_GATE_MODE_KEY}
    return frozenset(keys)


# ---------------------------------------------------------------------------
# Derivation of the one change
# ---------------------------------------------------------------------------


def derive_change(study: RuleStudy, arm: str) -> Tuple[Optional[Change], Optional[str]]:
    """The ONE setting ``arm`` changes versus the study's control arm.

    Returns ``(change, None)``, or ``(None, reason)`` when the registry does
    not describe exactly one allowlisted change
    (``registry_arm_not_single_change``). An entry arm's ``regime_veto``
    maps to ``PAPER_PIPELINE_REGIME_VETO_ENABLED`` (True = the full veto the
    arm measured; it works in size_down mode, unlike re-enabling the regime
    gates, which would only restore the macro veto there).
    """
    try:
        if arm not in study.arms or arm == study.control_arm:
            return None, f"registry_arm_not_single_change: {arm!r} is not a treatment arm"
        changes: List[Change] = []
        if study.kind == KIND_EXIT:
            value, control = float(study.arms[arm]), float(study.control_value)
            if abs(value - control) > _TOL:
                changes.append(Change(study.control_setting, value, control))
        elif study.kind == KIND_ENTRY:
            prof = study.entry_profiles[arm]
            ctl = study.entry_profiles[study.control_arm]
            for key, attr in ENTRY_CONTROL_SETTINGS:
                a, c = getattr(prof, attr), getattr(ctl, attr)
                if key == PAPER_REGIME_FLOOR_KEY:
                    a, c = float(a), float(c)
                else:
                    a, c = _off_zero(key, a), _off_zero(key, c)
                if abs(float(a) - float(c)) > _TOL:
                    changes.append(Change(key, a, c))
            if prof.regime_veto != ctl.regime_veto:
                changes.append(Change(PAPER_REGIME_VETO_KEY, bool(prof.regime_veto), bool(ctl.regime_veto)))
        else:
            return None, f"registry_arm_not_single_change: unknown study kind {study.kind!r}"
    except Exception as exc:  # noqa: BLE001 -- fail closed
        return None, f"registry_arm_not_single_change: registry unreadable ({type(exc).__name__})"
    if len(changes) != 1:
        keys = ",".join(c.key for c in changes) or "none"
        return None, f"registry_arm_not_single_change: {len(changes)} differing keys ({keys})"
    if changes[0].key not in ALLOWED_KEYS:
        return None, f"registry_arm_not_single_change: key {changes[0].key} is not allowlisted"
    return changes[0], None


# ---------------------------------------------------------------------------
# Frozen reads
# ---------------------------------------------------------------------------


def _load_json_file(path: Path) -> Tuple[Optional[Any], Optional[str], Optional[str]]:
    """``(parsed, sha256, error)`` of a JSON file; never raises."""
    try:
        raw = path.read_bytes()
    except Exception as exc:  # noqa: BLE001
        return None, None, f"unreadable ({type(exc).__name__})"
    sha = hashlib.sha256(raw).hexdigest()
    try:
        return json.loads(raw.decode("utf-8")), sha, None
    except Exception as exc:  # noqa: BLE001
        return None, sha, f"unparseable ({type(exc).__name__})"


def _read_paths(study: RuleStudy) -> Tuple[Path, Path]:
    from execution import rule_study_read as _read  # noqa: PLC0415

    return _read.frozen_read_path(study), _read.sleeve_read_path(study)


def _frozen_shadow_read(study: RuleStudy, path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str], str]:
    """``(read, sha, skip_reason)``: a usable frozen read, or why not."""
    if not path.exists():
        return None, None, "no_frozen_read"
    rd, sha, err = _load_json_file(path)
    if err:
        return None, sha, f"read_{err}"
    if not isinstance(rd, dict):
        return None, sha, "read_unparseable (not an object)"
    if rd.get("study_id") != study.study_id:
        return None, sha, f"read_study_mismatch ({rd.get('study_id')!r})"
    for bad in ("read_pending", "frozen_read_error", "data_unavailable"):
        if rd.get(bad):
            return None, sha, f"read_not_frozen ({bad})"
    return rd, sha, ""


def _sleeve_state(study: RuleStudy, path: Path, arm: str) -> Tuple[str, Optional[str], str]:
    """``(state, sha, detail)``; state is ``waiting``, ``veto`` or ``ok``.

    Anything but a parsed, study-matching, frozen read is ``waiting`` (fail
    closed). Only ``sleeve_contradicts is True`` vetoes.
    """
    if not path.exists():
        return "waiting", None, "sleeve read not frozen yet (no file)"
    sl, sha, err = _load_json_file(path)
    if err:
        return "waiting", sha, f"sleeve read {err}"
    if not isinstance(sl, dict) or sl.get("study_id") != study.study_id:
        return "waiting", sha, "sleeve read does not match the study"
    if sl.get("status") != SLEEVE_STATUS_FROZEN:
        return "waiting", sha, f"sleeve read status is {sl.get('status')!r}, not frozen"
    arms = sl.get("arms")
    entry = arms.get(arm) if isinstance(arms, dict) else None
    if not isinstance(entry, dict):
        return "waiting", sha, f"sleeve read has no entry for arm {arm}"
    if entry.get("sleeve_contradicts") is True:
        return "veto", sha, "the paper sleeve contradicts the shadow read"
    return "ok", sha, ""


# ---------------------------------------------------------------------------
# Settings / flags helpers
# ---------------------------------------------------------------------------


def _settings() -> Any:
    from settings import settings  # noqa: PLC0415

    return settings


def _copy_with(settings_obj: Any, key: str, value: Any) -> Any:
    """A copy of the settings with ``key`` set to ``value`` (never the live object)."""
    try:
        return settings_obj.model_copy(update={key: value})
    except AttributeError:
        clone = copy.copy(settings_obj)
        setattr(clone, key, value)
        return clone


def _fresh_live(key: str, settings_obj: Any, flags_path: Optional[Any]) -> Any:
    """The effective value of ``key`` re-read NOW: the runtime-flags store as
    it is on disk, layered (with the read path's own precedence: env-pinned
    keys keep their shell value) onto a copy of this process's settings. A
    process whose settings were loaded before another writer changed the
    store sees that change here. None = unavailable (store unreadable or the
    value unusable)."""
    import runtime_flags  # noqa: PLC0415

    try:
        fresh = settings_obj.model_copy()
    except AttributeError:
        fresh = copy.copy(settings_obj)
    try:
        report = runtime_flags.apply_overrides(fresh, path=flags_path)
    except Exception:  # noqa: BLE001 -- fail closed
        return None
    if getattr(report, "error", None):
        return None
    return _live_value(key, fresh)


def _override_before(key: str, flags_path: Optional[Any]) -> Tuple[bool, Optional[str], Optional[str]]:
    """``(ok, override_json_or_None, error)``: the runtime-flags store's raw
    override for ``key`` (None = the store has none)."""
    import runtime_flags  # noqa: PLC0415

    try:
        flags, err = runtime_flags.load_store(flags_path)
    except Exception as exc:  # noqa: BLE001
        return False, None, f"runtime-flags store unreadable ({type(exc).__name__})"
    if err:
        return False, None, "runtime-flags store unreadable"
    if key in flags:
        return True, _enc(flags[key]), None
    return True, None, None


def _override_effective(key: str, override_json: str, settings_obj: Any) -> Any:
    """The effective value a stored override would give (same None/0 rules)."""
    return _live_value(key, _copy_with(settings_obj, key, _dec(override_json)))


def _undo_write(key: str, override_before: Optional[str], actor: str, flags_path: Optional[Any]) -> bool:
    """Put the store back as it was before this run's write: restore the
    previous override, or delete ours when there was none. True when the
    store write succeeded. Never raises."""
    import runtime_flags_writer as rfw  # noqa: PLC0415

    try:
        if override_before is None:
            res = rfw.delete_override(key, actor=f"{actor}:undo", path=flags_path)
        else:
            res = rfw.write_override(key, _dec(override_before), actor=f"{actor}:undo", path=flags_path)
        return bool(res.ok)
    except Exception:  # noqa: BLE001
        logger.critical("rule_study_promotion: undoing the write of %s failed", key, exc_info=True)
        return False


def _send_alert(title: str, message: str, priority: str = "default") -> None:
    """Push an alert; never raises."""
    try:
        import alerting  # noqa: PLC0415

        alerting.notify(title, message, priority)
    except Exception:  # noqa: BLE001
        logger.warning("rule_study_promotion: alert failed", exc_info=True)


def _open_store() -> Any:
    try:
        from data.rule_study_promotion_store import RuleStudyPromotionStore  # noqa: PLC0415

        return RuleStudyPromotionStore()
    except Exception:  # noqa: BLE001
        logger.error("rule_study_promotion: audit store unavailable", exc_info=True)
        return None


def _actor(study_id: str, arm: str) -> str:
    return f"{ACTOR_PREFIX}:{study_id}:{arm}"


def _row_age_seconds(row: Dict[str, Any]) -> Optional[float]:
    try:
        ts = datetime.fromisoformat(str(row.get("updated_at")))
    except (TypeError, ValueError):
        return None
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return (now - ts).total_seconds()


def _combined_note(study: RuleStudy, store: Any) -> str:
    """" combined with <study>:<arm> (<key>) ..." for every OTHER study whose
    promotion is applied (live), else ""."""
    parts: List[str] = []
    for other in RULE_STUDIES:
        if other.study_id == study.study_id:
            continue
        try:
            row = store.terminal_row(other.study_id)
        except Exception:  # noqa: BLE001
            row = None
        if row is not None and row.get("status") == S_APPLIED:
            parts.append(f"{other.study_id}:{row.get('arm')} ({row.get('key')})")
    if not parts:
        return ""
    return f" Combined with {', '.join(parts)} — the combination was not measured."


def _adopted_alert(study: RuleStudy, store: Any, arm: str, key: str, before: Any, after: Any,
                   row_id: Optional[int], extra: str = "") -> None:
    hint = (f"python scripts/rule_study_promotion.py --rollback {row_id}" if row_id is not None
            else f"restore {key} by hand (runtime-flags store)")
    _send_alert(
        f"Rule study {study.study_id}: arm {arm} adopted",
        f"{key}: {before!r} -> {after!r} (paper only); {APPLIES_NOTE}.{extra}"
        f"{_combined_note(study, store)} Roll back: {hint}",
        "high",
    )


# ---------------------------------------------------------------------------
# The decision (read-only: never writes)
# ---------------------------------------------------------------------------


def _cross_study_block(study: RuleStudy, change: Change, store: Any, settings_obj: Any) -> Optional[str]:
    """The other active study that has not settled and reads ``change.key``
    as one of its own control settings (applying it would pause or bias
    that study), with why; None when none. "Not settled" = its read is not
    frozen (paused or not: a temporary pause must not let this study strand
    it), or its read is frozen but its own promotion is still pending (no
    terminal row, and its own decision would wait, apply or recover)."""
    for other in active_studies():
        if other.study_id == study.study_id:
            continue
        try:
            if change.key not in control_keys(other):
                continue
            rd, _, why = _frozen_shadow_read(other, _read_paths(other)[0])
            if rd is None:
                return f"{other.study_id} (its read is not frozen: {why})"
            if store is not None and store.terminal_row(other.study_id) is not None:
                continue  # settled: promoted or rolled back
            od = _decide(other, store, settings_obj, nested=True)
            if od.action in ("wait", "apply", "recover", "busy"):
                return f"{other.study_id} (its own promotion is pending: {od.action}, {od.reason})"
        except Exception as exc:  # noqa: BLE001 -- fail closed: treat as unsettled
            return f"{other.study_id} (unreadable: {type(exc).__name__})"
    return None


def _baseline_reason(study: RuleStudy, change: Change, settings_obj: Any) -> Optional[str]:
    """Entry studies: why the rest of arm A's baseline no longer holds (None
    when it does). The study's own exit rule (``control_setting``, which an
    exit study's adoption may have moved) and the changed key itself are set
    to their control values first, so only the OTHER entry rules count."""
    if study.kind != KIND_ENTRY:
        return None
    probe = _copy_with(settings_obj, study.control_setting, study.control_value)
    probe = _copy_with(probe, change.key, change.control_value)
    return pause_reason(study, probe)


def _decide(study: RuleStudy, store: Any, settings_obj: Any, *, nested: bool = False) -> _Decision:
    """The study's decision. Read-only. ``nested`` (another study's
    cross-study check asking) skips this study's own cross-study check."""
    ing = store.applying_row(study.study_id) if store is not None else None
    if ing is not None:
        change, why = derive_change(study, str(ing.get("arm")))
        base_i = dict(arm=ing.get("arm"), read_path=ing.get("read_path"), read_sha256=ing.get("read_sha256"),
                      sleeve_sha256=ing.get("sleeve_read_sha256"), intent=ing)
        if change is None or change.key != ing.get("key"):
            return _Decision("refuse", f"interrupted_apply_unrecognised (row {ing['id']}): {why or 'key mismatch'}",
                             status=S_REFUSED, alert=True, **base_i)
        age = _row_age_seconds(ing)
        if age is None or age < RECOVERY_MIN_AGE_SECONDS:
            return _Decision("busy", f"apply_in_flight (row {ing['id']})", change=change, **base_i)
        return _Decision("recover", f"interrupted_apply (row {ing['id']})", change=change,
                         value_before=_dec(ing.get("value_before")), **base_i)
    term = store.terminal_row(study.study_id) if store is not None else None
    if term is not None:
        return _Decision("skip", f"already_promoted (row {term['id']}, {term['status']})")
    frozen_path, sleeve_path = _read_paths(study)
    rd, sha, why = _frozen_shadow_read(study, frozen_path)
    if rd is None:
        return _Decision("skip", why, read_path=str(frozen_path), read_sha256=sha)
    arm = rd.get("recommended_arm")
    base = dict(read_path=str(frozen_path), read_sha256=sha)
    if not isinstance(arm, str) or not arm:
        return _Decision("skip", "no_recommended_arm", **base)
    results = rd.get("results")
    verdict = (results.get(arm) or {}).get("verdict") if isinstance(results, dict) else None
    if verdict != VERDICT_ADOPT:
        return _Decision("skip", f"recommended_arm_not_adopt (verdict {verdict!r})", arm=arm, **base)
    change, why = derive_change(study, arm)
    if change is None:
        return _Decision("refuse", why or "registry_arm_not_single_change", status=S_REFUSED, arm=arm, **base)
    sleeve_sha: Optional[str] = None
    if study.kind == KIND_ENTRY:
        state, sleeve_sha, detail = _sleeve_state(study, sleeve_path, arm)
        if state == "waiting":
            return _Decision("wait", detail, status=S_WAITING, arm=arm, change=change,
                             sleeve_sha256=sleeve_sha, **base)
        if state == "veto":
            return _Decision("refuse", f"sleeve_contradicts: {detail}", status=S_REFUSED, arm=arm,
                             change=change, sleeve_sha256=sleeve_sha, alert=True, **base)
    extra = dict(arm=arm, change=change, sleeve_sha256=sleeve_sha, **base)
    live = _live_value(change.key, settings_obj)
    if live is None:
        return _Decision("refuse", f"live_unavailable: {change.key} cannot be read", status=S_REFUSED, **extra)
    if not _values_equal(live, change.control_value):
        return _Decision(
            "refuse",
            f"live_changed: {change.key}={live!r} != control arm {study.control_arm} {change.control_value!r}",
            status=S_REFUSED, value_before=live, alert=True, **extra,
        )
    baseline = _baseline_reason(study, change, settings_obj)
    if baseline is not None:
        return _Decision("refuse", f"baseline_changed:{baseline}", status=S_REFUSED, value_before=live,
                         alert=True, **extra)
    if not nested:
        blocked = _cross_study_block(study, change, store, settings_obj)
        if blocked is not None:
            return _Decision("defer", f"other_study_unsettled:{blocked}", status=S_DEFERRED,
                             value_before=live, alert=True, **extra)
    from runtime_flags_writer import _is_env_pinned  # noqa: PLC0415

    if _is_env_pinned(change.key):
        return _Decision("refuse", f"env_pinned: {change.key} is set in the shell environment",
                         status=S_REFUSED, value_before=live, alert=True, **extra)
    return _Decision("apply", "all conditions hold", value_before=live, **extra)


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------


def run_study(study: RuleStudy, *, dry_run: bool = False, flags_path: Optional[Any] = None) -> PromotionResult:
    """Decide (and, when allowed, apply) one study's promotion. Never raises."""
    try:
        return _run_study_inner(study, dry_run=dry_run, flags_path=flags_path)
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.error("rule_study_promotion: %s failed unexpectedly", study.study_id, exc_info=True)
        return PromotionResult(study.study_id, S_FAILED, f"unexpected:{type(exc).__name__}", dry_run=dry_run)


def _run_study_inner(study: RuleStudy, *, dry_run: bool, flags_path: Optional[Any]) -> PromotionResult:
    settings_obj = _settings()
    store = _open_store()
    enabled = bool(getattr(settings_obj, "RULE_STUDY_AUTO_ADOPT_ENABLED", False))
    d = _decide(study, store, settings_obj)

    def result_for(dd: _Decision) -> Any:
        key = dd.change.key if dd.change else None
        value_after = dd.change.value if dd.change else None

        def result(status: str, reason: str, **kw: Any) -> PromotionResult:
            kw.setdefault("value_before", dd.value_before)
            return PromotionResult(study.study_id, status, reason, arm=dd.arm, key=key,
                                   value_after=value_after, dry_run=dry_run, **kw)
        return result

    result = result_for(d)
    if not enabled:
        return result(S_DISABLED, f"RULE_STUDY_AUTO_ADOPT_ENABLED is off; decision: {d.action} ({d.reason})")
    if d.action in ("skip", "busy"):
        return result(S_SKIPPED, d.reason)
    if dry_run:
        status = {"apply": S_WOULD_APPLY, "recover": S_WOULD_RECOVER}.get(d.action, d.status)
        return result(status, d.reason)
    if store is None:
        return result(S_FAILED, "audit_store_unavailable: nothing written")
    if d.action == "recover":
        recovered = _recover(study, store, d, settings_obj, flags_path, result)
        if recovered is not None:
            return recovered
        # The interrupted run's write never landed: decide afresh.
        d = _decide(study, store, settings_obj)
        result = result_for(d)
        if d.action in ("skip", "busy", "recover"):
            return result(S_SKIPPED, d.reason)
    if d.action != "apply":
        return _record_open(study, store, d, result)
    return _apply(study, store, d, settings_obj, flags_path, result)


def _alert_text(d: _Decision) -> str:
    """The body of a refused / deferred alert, accurate about what changed."""
    key = d.change.key if d.change else None
    if d.status == S_DEFERRED:
        return (f"arm {d.arm}, key {key}: {d.reason}. Retried every run; this run wrote nothing.")
    if d.reason.startswith("live_changed"):
        return (f"arm {d.arm}, key {key}: {d.reason}. The live value no longer equals the control the "
                "study measured (it was changed outside this promotion); this run wrote nothing.")
    if d.reason.startswith("env_pinned"):
        return (f"arm {d.arm}, key {key}: {d.reason}. The shell value wins, so the promotion was not "
                "applied; any override this run stored was put back.")
    if d.reason.startswith("interrupted_apply"):
        return (f"arm {d.arm}, key {key}: {d.reason}. An earlier run may have written {key} before it "
                "stopped. Check the runtime-flags store and the audit table.")
    return f"arm {d.arm}, key {key}: {d.reason}. This run wrote nothing."


def _record_open(study: RuleStudy, store: Any, d: _Decision, result: Any) -> PromotionResult:
    """Persist a non-apply decision (deferred / waiting / refused) and alert once."""
    key = d.change.key if d.change else None
    try:
        rec = store.record_decision(
            study_id=study.study_id, status=d.status, reason=d.reason, arm=d.arm, key=key,
            value_before=_enc(d.value_before) if d.value_before is not None else None,
            value_after=_enc(d.change.value) if d.change else None,
            read_path=d.read_path, read_sha256=d.read_sha256, sleeve_read_sha256=d.sleeve_sha256,
            actor=_actor(study.study_id, d.arm or "?"),
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("rule_study_promotion: could not record decision", exc_info=True)
        return result(S_FAILED, f"audit_store_write_failed ({type(exc).__name__}); decision was {d.status}: {d.reason}")
    if d.alert:
        if d.status == S_DEFERRED:
            first = rec.get("prev_status") != S_DEFERRED  # once, when it first becomes deferred
            if first:
                _send_alert(f"Rule study {study.study_id}: promotion deferred", _alert_text(d))
        elif rec["changed"]:
            _send_alert(f"Rule study {study.study_id}: promotion refused", _alert_text(d), "high")
    if d.status == S_WAITING and rec["attempts"] == WAITING_ALERT_AFTER_RUNS:
        _send_alert(
            f"Rule study {study.study_id}: still waiting on the sleeve read",
            f"arm {d.arm} is ADOPT on the shadow read but the frozen paper-sleeve read has been "
            f"unavailable for {rec['attempts']} runs: {d.reason}.",
        )
    return result(d.status, d.reason, promotion_id=rec["id"], attempts=rec["attempts"])


def _fail(study: RuleStudy, store: Any, d: _Decision, reason: str, result: Any,
          *, still_changed: bool = False) -> PromotionResult:
    """Record a failure as the study's open decision and alert (deduped on
    the reason). ``still_changed``: the setting could not be put back."""
    key = d.change.key if d.change else None
    attempts, row_id, changed = None, None, True
    try:
        rec = store.record_decision(
            study_id=study.study_id, status=S_FAILED, reason=reason, arm=d.arm, key=key,
            value_before=_enc(d.value_before) if d.value_before is not None else None,
            value_after=_enc(d.change.value) if d.change else None,
            read_path=d.read_path, read_sha256=d.read_sha256, sleeve_read_sha256=d.sleeve_sha256,
            actor=_actor(study.study_id, d.arm or "?"),
        )
        attempts, row_id, changed = rec["attempts"], rec["id"], rec["changed"]
    except Exception:  # noqa: BLE001
        logger.error("rule_study_promotion: could not record failure", exc_info=True)
    if changed or still_changed:
        _send_alert(
            f"Rule study {study.study_id}: promotion FAILED",
            f"arm {d.arm}, key {key}: {reason}. Check the runtime-flags store.",
            "urgent",
        )
    return result(S_FAILED, reason, promotion_id=row_id, attempts=attempts, wrote=still_changed)


def _release(study: RuleStudy, store: Any, d: _Decision, pid: int, token: str, status: str,
             reason: str, result: Any, *, alert: bool = True, still_changed: bool = False,
             value_before: Any = None) -> PromotionResult:
    """Give the slot back (``applying`` -> ``status``) after a run that did
    not apply; alert. If the row cannot be released it stays ``applying``
    and a later run recovers it from the live value."""
    key = d.change.key if d.change else None
    released = False
    try:
        released = bool(store.release(pid, status, reason, token=token))
    except Exception:  # noqa: BLE001
        logger.error("rule_study_promotion: could not release the promotion slot", exc_info=True)
    note = "" if released else " (the audit row could not be released; a later run recovers it)"
    if status == S_FAILED or still_changed:
        _send_alert(f"Rule study {study.study_id}: promotion FAILED",
                    f"arm {d.arm}, key {key}: {reason}{note}. Check the runtime-flags store.", "urgent")
    elif alert:
        body = _alert_text(_Decision("refuse", reason, status=status, arm=d.arm, change=d.change))
        _send_alert(f"Rule study {study.study_id}: promotion refused", body + note, "high")
    kw: Dict[str, Any] = {"promotion_id": pid, "wrote": still_changed}
    if value_before is not None:
        kw["value_before"] = value_before
    return result(status, reason + note, **kw)


def _apply(study: RuleStudy, store: Any, d: _Decision, settings_obj: Any, flags_path: Optional[Any],
           result: Any) -> PromotionResult:
    import runtime_flags_writer as rfw  # noqa: PLC0415

    assert d.change is not None and d.arm is not None
    key, value, control = d.change.key, d.change.value, d.change.control_value
    actor = _actor(study.study_id, d.arm)
    # The audit row must be writable BEFORE the setting changes.
    try:
        store.ensure_table()
    except Exception as exc:  # noqa: BLE001
        return _fail(study, store, d, f"audit_store_unavailable ({type(exc).__name__}); nothing written", result)
    ok, override_before, err = _override_before(key, flags_path)
    if not ok:
        return _fail(study, store, d, f"{err}; nothing written", result)
    # 1. Take the study's one promotion slot (an ``applying`` intent row the
    #    unique index covers) BEFORE writing anything.
    token = uuid.uuid4().hex
    try:
        pid = store.claim_slot(
            study_id=study.study_id, token=token, arm=d.arm, key=key, value_before=_enc(d.value_before),
            override_before=override_before, value_after=_enc(value), read_path=d.read_path,
            read_sha256=d.read_sha256, sleeve_read_sha256=d.sleeve_sha256, actor=actor,
        )
    except Exception as exc:  # noqa: BLE001
        return _fail(study, store, d, f"audit_store_write_failed ({type(exc).__name__}); nothing written", result)
    if pid is None:
        return result(S_SKIPPED, "slot_taken: another run holds or used this study's promotion; nothing written")
    # 2. Slot held: re-read the store and the effective value NOW (this
    #    process's settings may predate another writer).
    ok2, override_now, err2 = _override_before(key, flags_path)
    if not ok2:
        return _release(study, store, d, pid, token, S_FAILED, f"{err2}; nothing written", result)
    if override_now != override_before:
        return _release(study, store, d, pid, token, S_REFUSED,
                        f"live_changed: the runtime-flags store's {key} override changed during this run",
                        result)
    if override_now is not None:
        stored = _override_effective(key, override_now, settings_obj)
        if not _values_equal(stored, control):
            return _release(study, store, d, pid, token, S_REFUSED,
                            f"live_changed: the runtime-flags store holds {key}={_dec(override_now)!r} "
                            f"!= control arm {study.control_arm} {control!r}", result, value_before=stored)
    live = _fresh_live(key, settings_obj, flags_path)
    if live is None:
        return _release(study, store, d, pid, token, S_REFUSED,
                        f"live_unavailable: {key} cannot be re-read", result)
    if not _values_equal(live, control):
        return _release(study, store, d, pid, token, S_REFUSED,
                        f"live_changed: {key}={live!r} != control arm {study.control_arm} {control!r}",
                        result, value_before=live)
    # 3. Write.
    res = rfw.write_override(key, value, actor=actor, path=flags_path)
    if res.applies == rfw.APPLIES_ENV_PINNED:
        undone = _undo_write(key, override_before, actor, flags_path)
        reason = f"env_pinned: {key} is set in the shell environment"
        if not undone:
            reason += f"; undoing the stored override FAILED: restore {key} by hand"
        return _release(study, store, d, pid, token, S_REFUSED, reason, result, still_changed=not undone)
    good = res.ok and res.persisted and res.applies in (rfw.APPLIES_IMMEDIATELY, rfw.APPLIES_NEXT_DAEMON_RESTART)
    if not good:
        # A refused or unpersisted write leaves the store as it was.
        return _release(study, store, d, pid, token, S_FAILED,
                        f"write_failed: {res.reason or res.applies}; nothing written", result)
    # 4. Record it. A failure here undoes the write, so the audit table and
    #    the store never disagree.
    try:
        finished = bool(store.finish_applied(pid, token=token, reason=f"applied; {APPLIES_NOTE}"))
        why = "" if finished else "the audit row is no longer this run's applying row"
    except Exception as exc:  # noqa: BLE001
        finished, why = False, f"the audit row failed ({type(exc).__name__})"
    if not finished:
        logger.critical("rule_study_promotion: %s wrote %s but %s; undoing", study.study_id, key, why)
        undone = _undo_write(key, override_before, actor, flags_path)
        if undone:
            reason = f"audit_failed_after_write: {why}; the write was undone"
        else:
            reason = (f"audit_failed_after_write: {why}; undoing the write FAILED: {key}={value!r} stays "
                      "in the runtime-flags store, restore it by hand")
        return _release(study, store, d, pid, token, S_FAILED, reason, result, still_changed=not undone)
    _adopted_alert(study, store, d.arm, key, d.value_before, value, pid)
    return result(S_APPLIED, f"applied; {APPLIES_NOTE}", promotion_id=pid, wrote=True)


def _recover(study: RuleStudy, store: Any, d: _Decision, settings_obj: Any, flags_path: Optional[Any],
             result: Any) -> Optional[PromotionResult]:
    """An ``applying`` row older than :data:`RECOVERY_MIN_AGE_SECONDS`: a run
    died between taking the slot and finishing. The live value says what
    happened. Equal to the promoted value: the write landed, so the row
    becomes ``applied`` (and the adopted alert goes out). Equal to the
    control: it never landed, the row becomes ``failed`` and None is
    returned (the caller decides afresh). Anything else: refused, alerted."""
    assert d.change is not None and d.intent is not None
    row = d.intent
    pid, key = int(row["id"]), d.change.key
    value_after, control = _dec(row.get("value_after")), d.change.control_value
    live = _fresh_live(key, settings_obj, flags_path)
    try:
        if live is not None and _values_equal(live, value_after):
            if not store.finish_applied(pid, reason=f"applied (recovered after an interrupted run); {APPLIES_NOTE}"):
                return result(S_SKIPPED, f"recovery_raced (row {pid})")
            _adopted_alert(study, store, str(d.arm), key, d.value_before, value_after, pid,
                           extra=" Recovered: an earlier run wrote it but stopped before its audit row.")
            return result(S_APPLIED, f"recovered_applied: the interrupted run's write landed; {APPLIES_NOTE}",
                          promotion_id=pid, value_before=d.value_before)
        if live is not None and _values_equal(live, control):
            store.release(pid, S_FAILED, "interrupted_apply: the write never landed (live = control); retried")
            return None
        reason = (f"interrupted_apply: live {key}={live!r} is neither the control {control!r} nor the "
                  f"promoted value {value_after!r}")
        if not store.release(pid, S_REFUSED, reason):
            return result(S_SKIPPED, f"recovery_raced (row {pid})")
    except Exception as exc:  # noqa: BLE001
        logger.error("rule_study_promotion: recovery of row %s failed", pid, exc_info=True)
        _send_alert(f"Rule study {study.study_id}: promotion recovery FAILED",
                    f"row {pid}, key {key}: audit store error ({type(exc).__name__}). An earlier run may "
                    "have written the setting. Check the runtime-flags store.", "urgent")
        return result(S_FAILED, f"recovery_failed ({type(exc).__name__})", promotion_id=pid)
    _send_alert(f"Rule study {study.study_id}: promotion refused",
                _alert_text(_Decision("refuse", reason, status=S_REFUSED, arm=d.arm, change=d.change)), "high")
    return result(S_REFUSED, reason, promotion_id=pid, value_before=live)


def run_all(*, dry_run: bool = False, flags_path: Optional[Any] = None) -> List[PromotionResult]:
    """Run every active study (the daily timer's entry point). Never raises."""
    out: List[PromotionResult] = []
    for study in active_studies():
        out.append(run_study(study, dry_run=dry_run, flags_path=flags_path))
    return out


# ---------------------------------------------------------------------------
# Rollback and status
# ---------------------------------------------------------------------------


def rollback(promotion_id: int, *, dry_run: bool = False, flags_path: Optional[Any] = None) -> PromotionResult:
    """Undo one applied promotion. Never raises; refuses unless the live value
    (re-read now) still equals the value the promotion wrote (someone else
    changed it), or when the restore would be a no-op."""
    try:
        return _rollback_inner(int(promotion_id), dry_run=dry_run, flags_path=flags_path)
    except Exception as exc:  # noqa: BLE001
        logger.error("rule_study_promotion: rollback failed unexpectedly", exc_info=True)
        return PromotionResult(f"promotion:{promotion_id}", S_FAILED, f"unexpected:{type(exc).__name__}", dry_run=dry_run)


def _rollback_inner(promotion_id: int, *, dry_run: bool, flags_path: Optional[Any]) -> PromotionResult:
    import runtime_flags_writer as rfw  # noqa: PLC0415

    store = _open_store()
    row = store.get(promotion_id) if store is not None else None
    if row is None:
        return PromotionResult(f"promotion:{promotion_id}", S_REFUSED, "not_found", dry_run=dry_run)
    sid, arm, key = row["study_id"], row["arm"], row["key"]
    value_after = _dec(row["value_after"])
    base = dict(arm=arm, key=key, value_after=value_after, promotion_id=promotion_id, dry_run=dry_run)
    if row["status"] != "applied":
        return PromotionResult(sid, S_REFUSED, f"not_applied (status {row['status']})", **base)
    if key not in ALLOWED_KEYS:
        return PromotionResult(sid, S_REFUSED, f"key_not_allowlisted: {key}", **base)
    settings_obj = _settings()
    prior = row["override_before"]
    if prior is not None and _values_equal(_override_effective(key, prior, settings_obj), value_after):
        return PromotionResult(
            sid, S_REFUSED,
            f"noop_restore: the recorded previous override {key}={_dec(prior)!r} equals the value written "
            f"{value_after!r}; restoring it would change nothing. Roll back by hand", **base)
    live = _fresh_live(key, settings_obj, flags_path)
    if not _values_equal(live, value_after):
        return PromotionResult(
            sid, S_REFUSED,
            f"live_changed_since_apply: {key}={live!r} != value written {value_after!r}; roll back by hand",
            value_before=live, **base)
    if dry_run:
        return PromotionResult(sid, S_WOULD_ROLLBACK, "live value still equals the promoted value",
                               value_before=live, **base)
    actor = f"{ACTOR_PREFIX}_rollback:{sid}:{promotion_id}"
    if prior is None:
        res = rfw.delete_override(key, actor=actor, path=flags_path)
    else:
        res = rfw.write_override(key, _dec(prior), actor=actor, path=flags_path)
    if not res.ok or res.applies == rfw.APPLIES_ENV_PINNED:
        reason = f"rollback_write_failed: {res.reason or res.applies}"
        _send_alert(f"Rule study {sid}: rollback FAILED", f"{key}: {reason}", "urgent")
        return PromotionResult(sid, S_FAILED, reason, value_before=live, **base)
    restored = "override restored" if prior is not None else "override removed (back to .env/default)"
    # Say so when the restored effective value is not the one recorded
    # before the promotion (e.g. .env was edited since): never claim a
    # clean undo that did not happen.
    before = _dec(row["value_before"]) if row.get("value_before") is not None else None
    after_rb = _fresh_live(key, settings_obj, flags_path)
    if before is not None and not _values_equal(after_rb, before):
        restored += f"; {key} is now {after_rb!r}, not the recorded value before the promotion {before!r}"
    note = restored
    try:
        if not store.mark_rolled_back(promotion_id, f"rolled back: {restored}"):
            note = f"{restored}; audit row was not in 'applied' state"
    except Exception as exc:  # noqa: BLE001
        logger.error("rule_study_promotion: could not mark rolled_back", exc_info=True)
        note = f"{restored}; audit row update failed ({type(exc).__name__})"
    _send_alert(f"Rule study {sid}: promotion rolled back",
                f"{key}: {value_after!r} undone ({restored}); {APPLIES_NOTE}. The study is not re-armed.",
                "high")
    return PromotionResult(sid, S_ROLLED_BACK, note, value_before=live, wrote=True, **base)


def status_rows(limit: int = 100) -> List[Dict[str, Any]]:
    """The audit table, newest first ([] when unreadable)."""
    store = _open_store()
    return store.list_rows(limit) if store is not None else []


__all__ = [
    "ALLOWED_KEYS", "BAD_STATUSES", "Change", "PromotionResult", "control_keys", "derive_change",
    "rollback", "run_all", "run_study", "status_rows",
]
