"""Stage 3: paper-only auto-adoption of a rule study's frozen winner.

Plan: ``.claude/rule_study_promotion_implementation_plan.md``. When a
pre-registered rule study's single FROZEN shadow read recommends an arm with
verdict ADOPT (and, for an entry study, its frozen paper-sleeve read does not
contradict the shadow), the arm's ONE rule is written to the paper pipeline
through the runtime-flags store (``runtime_flags_writer.write_override``),
with an audit row (``data/rule_study_promotion_store.py``), a push alert and a
one-step rollback (:func:`rollback`).

Safety properties (each pinned by ``tests/test_rule_study_promotion.py``):

* The module can only ever write :data:`ALLOWED_KEYS`, nine paper-only
  ``PAPER_PIPELINE_*`` settings. Never PAPER_TRADING, ADVISORY_ONLY, a
  Robinhood, queue-mode, notional-cap, secret or bootstrap key.
* The change is DERIVED from the registry (``execution/rule_studies.py``), not
  hard-coded: exactly one key may differ between the arm and the control arm,
  else ``registry_arm_not_single_change`` and nothing is written. S3's arm F
  (``regime_veto``) writes ``PAPER_PIPELINE_REGIME_VETO_ENABLED``, the rule
  the arm measured.
* A deferral study (S4) has no setting to write: its ADOPT is report-only
  (``manual_adoption``, nothing written, no audit row; :func:`derive_change`).
* A sizing study's (S6) arm B writes ``PAPER_PIPELINE_FLAT_PROBE_SIZING=True``
  (every main_pipeline paper BUY sized at the probe; paper only, never the
  advisory path or the Robinhood queue), only while the probe weight and the
  probe-floor flag still equal the values in force at activation
  (``baseline_changed`` otherwise), and never while S3 is unsettled (the key
  is one of every entry study's :func:`control_keys`).
* An exit-rules study's (S5) arm B writes
  ``PAPER_PIPELINE_TRAILING_STOP_ENABLED=True`` and arm C
  ``PAPER_PIPELINE_TIME_STOP_SESSIONS=<its sessions>`` (main_pipeline's live
  paper exits; never the advisory path or the Robinhood queue), only while the
  live ATR multiple still equals the one in force at activation (k_act) and
  the OTHER S5 key is still at its control value (B and C combined was not
  tested; ``baseline_changed`` otherwise), and never while any other study is
  unsettled (both keys are in every kind's :func:`control_keys`; the ATR
  multiple is not in S5's own, so S5 never blocks S2's adoption, operator
  2026-11-30: an S2 adoption pauses S5 and S5's ADOPT is then refused as
  ``baseline_changed``). Its ADOPT
  alert lists the open positions the rule's first cycle would close
  (operator answer N2).
* It acts on a frozen read only, on its ``recommended_arm`` only (no fallback
  to another ADOPT arm), once per study, only while the live value still
  equals the control arm's (an entry study: while the rest of arm A's
  baseline holds too, :func:`pause_reason` apart from the shared exit rule),
  and never while another active study that reads the key as one of its own
  control settings (:func:`control_keys`, the study's ``baseline_settings``
  included) has not settled (its read not frozen, or its own promotion still
  pending), paused or not.
* A frozen ADOPT read older than :data:`PROMOTION_MAX_READ_AGE_SESSIONS` ET
  sessions (from its ``today_et``) is never applied: the study settles as a
  terminal ``expired`` row with one alert ("stale read, decide by hand"),
  including when it was waiting, deferred or refused until then.
* One promotion slot per study (the store's partial unique index): a run
  takes it with an ``applying`` intent row carrying a claim token BEFORE
  writing, then re-reads the runtime-flags store and the effective value
  from a fresh view (a new ``Settings()`` plus the store as it is on disk,
  :func:`_fresh_view`), so an overlapping run or an outside change, made or
  removed by another process, can never be overwritten with a stale
  "before" value. A run that dies between its write and its audit row is
  recovered by a later run (:func:`_recover`), which first re-claims the row
  under a new token so two recoveries, or a recovery and the slow original
  run, never both act. A run whose audit row fails after the write undoes the
  write, but only while the store still holds that run's own write, and never
  when a recovery already recorded it as applied (``recovered_by_other_run``).
* Fail closed, never raise (CONSTRAINT #6): every decision returns a
  :class:`PromotionResult` with a reason; a failed write is recorded and
  alerted, never swallowed. Alert failures never propagate. An audit table
  that cannot be read is ``failed: audit_store_unreadable`` with no row and
  no alert (it is never mistaken for "not promoted yet").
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
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from data.rule_study_promotion_store import PromotionStoreReadError, claim_token
from execution.rule_studies import (
    ENTRY_CONTROL_SETTINGS,
    EXIT_RULES_MULTIPLE_KEY,
    EXIT_RULES_TIME_STOP_KEY,
    EXIT_RULES_TRAILING_KEY,
    KIND_DEFERRAL,
    KIND_ENTRY,
    KIND_EXIT,
    KIND_EXIT_RULES,
    KIND_SIZING,
    PAPER_REGIME_FLOOR_KEY,
    PAPER_REGIME_VETO_KEY,
    RULE_STUDIES,
    SIZING_PROBE_KEY,
    RuleStudy,
    active_studies,
    hard_stop_date,
    paper_regime_floor,
    pause_reason,
)

logger = logging.getLogger(__name__)

#: S6's adoption key (operator answer 4): True sizes every main_pipeline
#: paper BUY at the probe as live applies it (main_orchestrator, paper only).
FLAT_PROBE_SIZING_KEY = "PAPER_PIPELINE_FLAT_PROBE_SIZING"
#: The probe-floor flag S6 records; its adoption refuses when it moved.
PROBE_FLOOR_KEY = "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY"
#: S5's adoption keys (operator answer 6; plan section 5.1): arm B's trailing
#: stop (True) and arm C's time stop (its session count; 0 = off), both on
#: main_pipeline's live paper exits only (main_orchestrator).
TRAILING_STOP_KEY = EXIT_RULES_TRAILING_KEY
TIME_STOP_KEY = EXIT_RULES_TIME_STOP_KEY
#: Both S5 keys: every kind's control keys (an S5 adoption defers while any
#: other study is unsettled; operator N1, 2026-11-29: adoption only, no pause).
EXIT_RULE_KEYS = frozenset({TRAILING_STOP_KEY, TIME_STOP_KEY})

#: The only settings this module may write (all paper-only; see module doc).
ALLOWED_KEYS = frozenset({
    "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY",
    "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR",
    "PAPER_PIPELINE_MAX_RUNUP_20D",
    "PAPER_PIPELINE_ATR_STOP_MULTIPLE",
    PAPER_REGIME_FLOOR_KEY,
    PAPER_REGIME_VETO_KEY,
    FLAT_PROBE_SIZING_KEY,
    TRAILING_STOP_KEY,
    TIME_STOP_KEY,
})

#: Keys an arm may vary whose adoption is the operator's manual call: this
#: module never writes them, and an ADOPT on such an arm is reported, not
#: applied (S3 arm H, the earnings blackout, amendment 8).
MANUAL_ADOPTION_KEYS = frozenset({"PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS"})
MANUAL_ADOPTION_REASON = "manual_adoption_only"

#: Read (never written) by an entry study's control check.
SKIP_REGIME_GATES_KEY = "PAPER_PIPELINE_SKIP_REGIME_GATES"
REGIME_GATE_MODE_KEY = "HMM_REGIME_GATE_MODE"
#: Boolean allowlisted keys.
_BOOL_KEYS = frozenset({PAPER_REGIME_VETO_KEY, FLAT_PROBE_SIZING_KEY, TRAILING_STOP_KEY})
#: Cap-style keys where None and 0 both mean "rule off".
_INT_CAP_KEYS = frozenset({
    "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY",
    "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR",
    "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS",  # read only (arm H is report-only)
    TIME_STOP_KEY,  # 0 = off (S5 arm C writes its session count)
})
_OFF_IS_ZERO_KEYS = _INT_CAP_KEYS | {"PAPER_PIPELINE_MAX_RUNUP_20D"}

VERDICT_ADOPT = "ADOPT"  # pinned equal to execution.rule_study_read.VERDICT_ADOPT by a test
SLEEVE_STATUS_FROZEN = "frozen"  # likewise SLEEVE_STATUS_FROZEN
SLEEVE_NOT_RUN_SIZING_ONLY = "not_run_sizing_only"  # likewise SLEEVE_NOT_RUN_SIZING_ONLY

#: A stuck ``waiting_sleeve_read`` / ``deferred`` decision alerts (again)
#: once this many runs, or :data:`STUCK_REALERT_DAYS` days, have passed since
#: its last alert (since it entered the status, before the first one). A
#: ``deferred`` decision also alerts once when it is first recorded.
WAITING_ALERT_AFTER_RUNS = 5
STUCK_REALERT_DAYS = 7
#: A frozen ADOPT read older than this many ET sessions (counted from its
#: ``today_et``, NYSE holidays skipped when the calendar is importable) is
#: never applied: the study becomes ``expired`` (decide by hand).
PROMOTION_MAX_READ_AGE_SESSIONS = 30
#: An ``applying`` row younger than this is a run in flight, not a crash:
#: a later run leaves it alone (an apply takes seconds).
RECOVERY_MIN_AGE_SECONDS = 600

_TOL = 1e-9
ACTOR_PREFIX = "rule_study_promotion"
ADOPTION_LEDGER = "docs/experiments/README.md"

# Result statuses. The first seven are recorded in the audit table.
S_APPLIED = "applied"
S_ROLLED_BACK = "rolled_back"
S_EXPIRED = "expired"
S_DEFERRED = "deferred"
S_WAITING = "waiting_sleeve_read"
S_REFUSED = "refused"
S_FAILED = "failed"
S_SKIPPED = "skipped"  # nothing to act on (no frozen read, not ADOPT, already settled)
S_DISABLED = "disabled"  # RULE_STUDY_AUTO_ADOPT_ENABLED off: decided, nothing written
S_WOULD_APPLY = "would_apply"  # dry run
S_MANUAL = "manual_adoption"  # an ADOPT on a report-only arm: nothing written, adopt by hand
S_WOULD_RECOVER = "would_recover"  # dry run, an interrupted apply to recover
S_WOULD_EXPIRE = "would_expire"  # dry run, a stale read to settle as expired
S_WOULD_ROLLBACK = "would_rollback"  # dry run
#: Statuses the CLI reports with exit code 2.
BAD_STATUSES = frozenset({S_REFUSED, S_FAILED, S_EXPIRED})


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
    action: str  # skip | wait | defer | refuse | apply | recover | busy | expire | unreadable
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
    #: Entry studies: what the sleeve check found ("sleeve: agreed" or "no
    #: sleeve (sizing-only arm)"; an undecided sleeve refuses instead).
    sleeve_note: Optional[str] = None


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
    floor, the regime handling and its registered ``baseline_settings``
    (so another study's adoption that would move one of them defers while
    this study is unsettled).

    Every kind also lists S5's two adoption keys (:data:`EXIT_RULE_KEYS`):
    every study's arm-A legs model only the signal exit and the fixed stop,
    so a live trailing or time stop would bias it, and an S5 adoption defers
    while any other study is unsettled. They are a pause input for S5 only
    (``rule_studies.exit_rule_key_pause``), never for S2, S3, S4 or S6
    (operator N1, 2026-11-29: a key set by hand while one of them collects
    is unguarded; RUNBOOK §3.31).

    S5 (``KIND_EXIT_RULES``) lists :data:`EXIT_RULE_KEYS` only, not the ATR
    multiple (operator, 2026-11-30): S2's adoption is never deferred by S5,
    and S5 adopts only after S2, S3, S4 and S6 settle."""
    if getattr(study, "kind", None) == KIND_DEFERRAL:
        # S4 never pauses on, and never blocks another study's adoption of,
        # the ATR multiple: both its arms run at the live one (D1 operator
        # answer 2). Its pause inputs are not adoption targets.
        return EXIT_RULE_KEYS
    if getattr(study, "kind", None) == KIND_SIZING:
        # S6 pauses on the probe weight only. Never the ATR multiple (both its
        # arms run at the live one, D1 operator answer 2), so it never blocks
        # S2's adoption of it. The probe-floor flag is recorded, not paused on.
        return frozenset({SIZING_PROBE_KEY}) | EXIT_RULE_KEYS
    if getattr(study, "kind", None) == KIND_EXIT_RULES:
        # S5 lists the exit-rule keys only. The ATR multiple stays its pause
        # input (rule_studies.pause_reason -> control_setting_changed) and its
        # baseline check (_exit_rules_baseline_reason), but by the operator's
        # 2026-11-30 decision it no longer blocks S2's adoption of it: with S2
        # and S5 both listing it, each deferred while the other was unsettled
        # (a mutual-deferral deadlock once S5 stopped waiting for S2).
        return EXIT_RULE_KEYS
    keys = {study.control_setting} | set(EXIT_RULE_KEYS)
    if study.kind == KIND_ENTRY:
        keys |= {k for k, _ in ENTRY_CONTROL_SETTINGS}
        keys |= {PAPER_REGIME_VETO_KEY, SKIP_REGIME_GATES_KEY, REGIME_GATE_MODE_KEY}
        # Flat probe sizing (S6's adoption) changes every arm's paper sizing
        # basis, so an S6 adoption defers while an entry study is unsettled.
        # It is never a pause input (pause_reason does not read it).
        keys.add(FLAT_PROBE_SIZING_KEY)
    keys |= set(study.baseline_settings)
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
        if study.kind == KIND_DEFERRAL:
            # S4: no paper setting turns extended BUYs off, and none is in
            # ALLOWED_KEYS. An ADOPT is a recommendation the operator applies
            # (the S3 arm H rule): S_MANUAL, nothing written, no audit row.
            return None, (f"{MANUAL_ADOPTION_REASON}: arm {arm} defers extended-session BUYs to the next "
                          "regular open; no paper setting switches that, so auto-adoption never writes it; "
                          "the verdict is report-only and adopting it is the operator's call (a code PR "
                          "adding one paper-only PAPER_PIPELINE_* key)")
        if study.kind == KIND_SIZING:
            # S6: arm B is the flat probe weight; its one rule is the
            # paper-only flat-sizing switch (operator answer 4). The control
            # (arm A, today's live sizing) is the key off.
            return Change(FLAT_PROBE_SIZING_KEY, True, False), None
        changes: List[Change] = []
        if study.kind == KIND_EXIT_RULES:
            # S5: the arms share k_act and differ in one exit rule each
            # (validated at import): B's trailing stop, C's time stop. Each is
            # its paper-only key; the control (arm A, the live exits) is off.
            profiles = study.exit_profiles or {}
            prof, ctl = profiles[arm], profiles[study.control_arm]
            if bool(prof.trailing) != bool(ctl.trailing):
                changes.append(Change(TRAILING_STOP_KEY, bool(prof.trailing), bool(ctl.trailing)))
            a = _off_zero(TIME_STOP_KEY, prof.time_stop_sessions)
            c = _off_zero(TIME_STOP_KEY, ctl.time_stop_sessions)
            if a != c:
                changes.append(Change(TIME_STOP_KEY, a, c))
            if abs(float(study.arms[arm]) - float(study.arms[study.control_arm])) > _TOL:
                changes.append(Change(study.control_setting, float(study.arms[arm]),
                                      float(study.arms[study.control_arm])))
        elif study.kind == KIND_EXIT:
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
    if changes[0].key in MANUAL_ADOPTION_KEYS:
        ch = changes[0]
        return None, (f"{MANUAL_ADOPTION_REASON}: arm {arm} changes {ch.key} "
                      f"({ch.control_value!r} -> {ch.value!r}), which auto-adoption never writes; "
                      "the verdict is report-only and adopting it is the operator's call")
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
    from execution import rule_study_read as _read  # noqa: PLC0415

    stale = _read._frozen_is_stale(study, rd)
    if stale is not None:
        # Frozen for an older definition of the study (e.g. before a re-base):
        # never adopt on it; the next report retires it and freezes anew.
        return None, sha, f"read_stale ({stale} changed)"
    for bad in ("read_pending", "frozen_read_error", "data_unavailable"):
        if rd.get(bad):
            return None, sha, f"read_not_frozen ({bad})"
    return rd, sha, ""


def _registry_sizing_only(study: RuleStudy, arm: str) -> Optional[bool]:
    """Whether the REGISTRY says ``arm`` is a sizing-only arm (no sleeve):
    True / False, or None when the check itself fails (never raises)."""
    try:
        from execution.rule_arm_sleeves import sizing_only_arms  # noqa: PLC0415

        return arm in sizing_only_arms(study)
    except Exception:  # noqa: BLE001 -- unknown: the caller fails closed
        logger.warning("rule_study_promotion: sizing-only arm check failed", exc_info=True)
        return None


def _sleeve_state(study: RuleStudy, path: Path, arm: str) -> Tuple[str, Optional[str], str]:
    """``(state, sha, detail)``; state is ``waiting``, ``veto``, ``undecided``
    or ``ok``.

    Anything but a parsed, study-matching, frozen read is ``waiting`` (fail
    closed). ``sleeve_contradicts is True`` vetoes. A frozen read that could
    not decide (``sleeve_contradicts`` is not a bool: None with its
    ``contradicts_reason``, or anything else) is ``undecided``, which BLOCKS
    adoption (fail closed; execution sweep P8 / backlog F2,
    ``docs/known_issues/rule_study_adoption_sleeve_undecided_2026_11.md``).
    The one ``ok`` without a sleeve verdict is a sizing-only arm (D/E: the
    runner never runs their sleeve), and only when the registry
    (:func:`execution.rule_arm_sleeves.sizing_only_arms`) confirms the read's
    claim; a claim the registry does not confirm, or cannot check, is
    ``undecided``. On ``ok`` the detail says what the check found, for the
    audit reason and the applied alert: ``sleeve: agreed`` (False) or ``no
    sleeve (sizing-only arm)``.
    """
    if not path.exists():
        return "waiting", None, "sleeve read not frozen yet (no file)"
    sl, sha, err = _load_json_file(path)
    if err:
        return "waiting", sha, f"sleeve read {err}"
    if not isinstance(sl, dict) or sl.get("study_id") != study.study_id:
        return "waiting", sha, "sleeve read does not match the study"
    from execution import rule_study_read as _read  # noqa: PLC0415

    stale = _read._sleeve_frozen_is_stale(study, sl)
    if stale is not None:
        return "waiting", sha, f"sleeve read is stale ({stale} changed)"
    if sl.get("status") != SLEEVE_STATUS_FROZEN:
        return "waiting", sha, f"sleeve read status is {sl.get('status')!r}, not frozen"
    arms = sl.get("arms")
    entry = arms.get(arm) if isinstance(arms, dict) else None
    if not isinstance(entry, dict):
        return "waiting", sha, f"sleeve read has no entry for arm {arm}"
    contradicts = entry.get("sleeve_contradicts")
    if contradicts is True:
        return "veto", sha, "the paper sleeve contradicts the shadow read"
    if contradicts is False:
        return "ok", sha, "sleeve: agreed"
    why = entry.get("contradicts_reason")
    if entry.get("not_run") == SLEEVE_NOT_RUN_SIZING_ONLY or why == SLEEVE_NOT_RUN_SIZING_ONLY:
        sizing_only = _registry_sizing_only(study, arm)
        if sizing_only is True:
            return "ok", sha, "no sleeve (sizing-only arm)"
        if sizing_only is None:
            return "undecided", sha, (f"the sleeve read says arm {arm} has no sleeve (sizing-only) and "
                                      "the registry check failed")
        return "undecided", sha, (f"the sleeve read says arm {arm} has no sleeve (sizing-only), but the "
                                  "registry says it is not a sizing-only arm")
    if contradicts is not None:
        return "undecided", sha, (f"sleeve_contradicts is {contradicts!r}, not a bool"
                                  f" ({why or 'no reason given'})")
    return "undecided", sha, f"the paper sleeve could not decide ({why or 'no reason given'})"


def _today_et() -> date:
    """Today's ET calendar date."""
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    return datetime.now(timezone.utc).astimezone(ZoneInfo("America/New_York")).date()


def _read_age_sessions(rd: Dict[str, Any]) -> Tuple[Optional[int], str]:
    """``(sessions, detail)``: the ET sessions after the frozen read's
    ``today_et`` up to and including today (``rule_study_read.session_days``:
    NYSE holidays skipped when the calendar is importable, else weekdays).
    ``(None, why)`` when the date is missing, unparseable or in the future
    (fail closed: an undatable read is never applied)."""
    raw = rd.get("today_et")
    try:
        read_day = date.fromisoformat(str(raw)[:10])
    except (TypeError, ValueError):
        return None, f"the frozen read has no usable today_et ({raw!r})"
    today = _today_et()
    if read_day > today:
        return None, f"the frozen read's today_et {read_day} is after today {today}"
    from execution.rule_study_read import session_days  # noqa: PLC0415

    return len(session_days(read_day + timedelta(days=1), today + timedelta(days=1))), read_day.isoformat()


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


def _baseline_settings(settings_obj: Any) -> Any:
    """A NEW settings object of ``settings_obj``'s class: real shell env >
    ``.env`` > field defaults, the runtime-flags store NOT consulted (the
    baseline ``runtime_flags_writer.restore_baselines`` uses). Never this
    process's singleton, which keeps an override another process has since
    deleted from the store. A seam for tests."""
    return type(settings_obj)()


def _fresh_view(settings_obj: Any, flags_path: Optional[Any]) -> Any:
    """The settings as a process started NOW would see them: a fresh
    baseline (:func:`_baseline_settings`) with the runtime-flags store, as it
    is on disk, applied by the read path (``runtime_flags.apply_overrides``:
    env-pinned keys keep their shell value). An override another process
    added, changed OR removed since this process loaded its settings shows
    here. None = unavailable (baseline unbuildable or store unreadable)."""
    import runtime_flags  # noqa: PLC0415

    try:
        fresh = _baseline_settings(settings_obj)
        report = runtime_flags.apply_overrides(fresh, path=flags_path)
    except Exception:  # noqa: BLE001 -- fail closed
        logger.warning("rule_study_promotion: could not build a fresh settings view", exc_info=True)
        return None
    if getattr(report, "error", None):
        return None
    return fresh


def _fresh_live(key: str, settings_obj: Any, flags_path: Optional[Any]) -> Any:
    """The effective value of ``key`` re-read NOW from :func:`_fresh_view`.
    None = unavailable (view unbuildable or the value unusable)."""
    fresh = _fresh_view(settings_obj, flags_path)
    return None if fresh is None else _live_value(key, fresh)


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


def _store_entry(key: str, flags_path: Optional[Any]) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """``(ok, entry)``: the runtime-flags store's raw envelope for ``key``
    (``{"value", "updated_by", "updated_at"}``; None when absent). ``ok`` is
    False when the store cannot be read. Never raises."""
    import runtime_flags  # noqa: PLC0415

    try:
        flags, err = runtime_flags.load_store(flags_path)
        if err:
            return False, None
        if key not in flags:
            return True, None
        raw = json.loads(runtime_flags.store_path(flags_path).read_text(encoding="utf-8"))
        entry = raw.get("flags", {}).get(key)
        return True, (entry if isinstance(entry, dict) else None)
    except Exception:  # noqa: BLE001
        return False, None


def _write_actor(actor: str, token: str) -> str:
    """The ``updated_by`` this run stamps on its store write: the audit actor
    plus its claim token, so an undo can tell its own write from an
    identical value another run wrote."""
    return f"{actor}:{token}"


UNDO_DONE = "undone"
UNDO_SUPERSEDED = "superseded"
UNDO_FAILED = "failed"


def _undo_write(key: str, override_before: Optional[str], write_actor: str, value: Any,
                flags_path: Optional[Any]) -> str:
    """Put the store back as it was before this run's write (restore the
    previous override, or delete ours when there was none), but ONLY while
    the store still holds this run's own write (its value and its
    ``write_actor``): another writer's later change, even to the same value,
    is never undone. Returns :data:`UNDO_DONE`, :data:`UNDO_SUPERSEDED` (not
    ours any more; left as is) or :data:`UNDO_FAILED` (store unreadable or the
    restore failed). Never raises."""
    import runtime_flags_writer as rfw  # noqa: PLC0415

    ok, entry = _store_entry(key, flags_path)
    if not ok:
        logger.critical("rule_study_promotion: cannot read the store to undo %s", key)
        return UNDO_FAILED
    if entry is None or entry.get("updated_by") != write_actor or not _values_equal(entry.get("value"), value):
        logger.warning("rule_study_promotion: %s is no longer this run's write; not undone", key)
        return UNDO_SUPERSEDED
    try:
        if override_before is None:
            res = rfw.delete_override(key, actor=f"{write_actor}:undo", path=flags_path)
        else:
            res = rfw.write_override(key, _dec(override_before), actor=f"{write_actor}:undo", path=flags_path)
        return UNDO_DONE if res.ok else UNDO_FAILED
    except Exception:  # noqa: BLE001
        logger.critical("rule_study_promotion: undoing the write of %s failed", key, exc_info=True)
        return UNDO_FAILED


def _undo_reason(outcome: str, key: str, value: Any) -> str:
    if outcome == UNDO_DONE:
        return "the write was undone"
    if outcome == UNDO_SUPERSEDED:
        return (f"not undone: the store's {key} is no longer this run's write (another writer changed it "
                "since); left as is, check it")
    return f"undoing the write FAILED: {key}={value!r} stays in the runtime-flags store, restore it by hand"


def _timing_note(applies: Optional[str]) -> str:
    """When the daemon picks a store change up: from the write's ``applies``
    (this process) and ``RUNTIME_FLAGS_REFRESH_ENABLED`` (the daemon)."""
    import runtime_flags_writer as rfw  # noqa: PLC0415

    if bool(getattr(_settings(), "RUNTIME_FLAGS_REFRESH_ENABLED", False)):
        daemon = "the daemon applies it at its next wake (runtime-flags refresh)"
    else:
        daemon = "RUNTIME_FLAGS_REFRESH_ENABLED is off, so the daemon applies it at its next restart"
    if applies == rfw.APPLIES_NEXT_DAEMON_RESTART:
        return f"stored, not live in this process; {daemon}"
    return f"stored; {daemon}"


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
    from execution.rule_studies import registered_studies  # noqa: PLC0415

    for other in registered_studies():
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


#: How many symbols the first-cycle note names before "and N more".
_FIRST_CYCLE_MAX_NAMES = 25


def _first_cycle_note(study: RuleStudy, key: str, value: Any, *, now: Optional[datetime] = None,
                      positions: Optional[Dict[Any, Any]] = None) -> str:
    """" First cycle: ..." for an S5 adoption's ADOPT alert (operator answer
    N2: the rule applies to every open main_pipeline paper position, as
    measured; the alert names the positions its first cycle would close).

    * Trailing stop: none on the trailing stop alone while every stored mark
      is at its entry price (a new mark starts there, so the first trailing
      level equals the fixed ATR stop). Exit-state rows kept from a period
      when the time-stop key was on carry a raised mark (the mark rises while
      either key is on): those positions are named, since their first
      trailing level is off that stored mark (:func:`_first_cycle_trailing_note`).
    * Time stop: every open main_pipeline position whose due date
      (``paper_entry_rules.time_stop_due(entry_ts, value)``) is on or before
      today's ET session date, closed at a usable, guard-passing price (one
      with no usable price waits for a later cycle). A position with no
      recorded entry time, or an unknown calendar, is named as never time
      stopped / unknown.

    ``positions`` (tests) is ``{(strategy_id, SYMBOL): entry_ts}``; None
    reads the paper ledger (read-only). "" for any other study or key.
    Never raises: an unreadable ledger says so (check the positions by hand)."""
    try:
        if getattr(study, "kind", None) != KIND_EXIT_RULES:
            return ""
        if key == TRAILING_STOP_KEY:
            return _first_cycle_trailing_note()
        if key != TIME_STOP_KEY:
            return ""
        from execution.paper_entry_rules import time_stop_due  # noqa: PLC0415
        from shared.market_hours import et_session_date  # noqa: PLC0415

        sessions = int(value) if isinstance(value, int) and not isinstance(value, bool) else None
        if not sessions or sessions <= 0:
            return ""
        if positions is None:
            from data.paper_account_store import PaperAccountStore  # noqa: PLC0415

            store = PaperAccountStore(readonly=True)
            try:
                positions = store.open_position_entry_ts_by_strategy(["main_pipeline"])
            finally:
                store.release()
        today = et_session_date(now or datetime.now(timezone.utc))
        due_now: List[str] = []
        legacy: List[str] = []
        unknown: List[str] = []
        for (sid, sym), ts in sorted((positions or {}).items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1]))):
            if str(sid) != "main_pipeline":
                continue
            if ts is None:
                legacy.append(str(sym))
                continue
            due = time_stop_due(ts, sessions)
            if due is None:
                unknown.append(str(sym))
            elif today >= due:
                due_now.append(f"{sym} (due {due.isoformat()})")

        def _names(xs: List[str]) -> str:
            head = ", ".join(xs[:_FIRST_CYCLE_MAX_NAMES])
            more = len(xs) - _FIRST_CYCLE_MAX_NAMES
            return head + (f" and {more} more" if more > 0 else "")

        parts = [f" First cycle (as of {today.isoformat()} ET): "
                 + (f"{len(due_now)} open main_pipeline paper position(s) past their {sessions}-session due "
                    f"date would close on the time stop at a usable, guard-passing price: {_names(due_now)}."
                    if due_now else f"no open main_pipeline paper position is past its {sessions}-session due "
                                    "date.")]
        if legacy:
            parts.append(f" Never time-stopped (no recorded entry time): {_names(legacy)}.")
        if unknown:
            parts.append(f" Due date unknown (NYSE calendar unavailable), no time stop yet: {_names(unknown)}.")
        return "".join(parts)
    except Exception as exc:  # noqa: BLE001 -- an alert detail never fails the promotion
        return (f" First cycle: the open main_pipeline positions could not be read ({type(exc).__name__}); "
                "check which are past their due date by hand.")


def _first_cycle_trailing_note(exit_states: Optional[Dict[str, Dict[str, Any]]] = None) -> str:
    """The trailing-stop adoption's " First cycle: ..." sentence. Reads
    main_pipeline's exit-state rows read-only (``exit_states`` = tests): a
    row whose stored mark is above its position's entry price (kept from a
    period when the time-stop key was on) makes that position's first
    trailing level the stored mark minus the multiple x ATR, which may already
    be above the current price, so those positions are named (up to
    :data:`_FIRST_CYCLE_MAX_NAMES`). Never raises: an unreadable ledger says
    so."""
    try:
        if exit_states is None:
            from data.paper_account_store import PaperAccountStore  # noqa: PLC0415

            store = PaperAccountStore(readonly=True)
            try:
                exit_states = store.exit_state("main_pipeline")
            finally:
                store.release()
        raised: List[str] = []
        for sym, info in sorted((exit_states or {}).items()):
            st = (info or {}).get("state") or {}
            try:
                mark, entry = float(st.get("high_water_price")), float(info.get("avg_entry_price"))
            except (TypeError, ValueError):
                continue
            if math.isfinite(mark) and math.isfinite(entry) and entry > 0 and mark > entry + 1e-12:
                raised.append(f"{sym} (mark {mark:.4g} vs entry {entry:.4g})")
    except Exception as exc:  # noqa: BLE001 -- an alert detail never fails the promotion
        return (f" First cycle: the main_pipeline exit-state marks could not be read ({type(exc).__name__}); "
                "a position whose stored mark is above its entry may close on the trailing stop at once, "
                "check them by hand.")
    if not raised:
        return (" First cycle: no position closes on the trailing stop alone (each open main_pipeline "
                "paper position's mark starts at its entry price, so its first trailing level is its "
                "fixed ATR stop; the mark then rises from each later evaluated price).")
    head = ", ".join(raised[:_FIRST_CYCLE_MAX_NAMES])
    more = len(raised) - _FIRST_CYCLE_MAX_NAMES
    return (f" First cycle: {len(raised)} open main_pipeline paper position(s) already have a stored mark "
            "above their entry (kept from while the time-stop key was on), so their first trailing level "
            "is that stored mark minus the multiple x ATR and may close them at once: "
            + head + (f" and {more} more" if more > 0 else "") + ". Every other position's mark is at its "
            "entry price (first trailing level = its fixed ATR stop).")


def _applied_reason(timing: str, sleeve_note: Optional[str], prefix: str = "applied") -> str:
    """The audit reason of an applied row (and the result reason)."""
    return "; ".join(p for p in (prefix, sleeve_note, timing) if p)


def _pauses_note(study: RuleStudy, key: str, before: Any, after: Any, settings_obj: Any) -> str:
    """" Pauses <id> (<why>): no new legs; reads at its hard stop <date>." for
    every OTHER active, unfrozen study that this adoption pauses (its
    :func:`pause_reason` is None with ``key`` at ``before`` and set with
    ``key`` at ``after``); "" when none. Fail-soft (2026-11-30): on any error
    nothing is appended and the error is logged."""
    if settings_obj is None:
        return ""
    try:
        was = _copy_with(settings_obj, key, before)
        now = _copy_with(settings_obj, key, after)
        parts: List[str] = []
        for other in active_studies():
            if other.study_id == study.study_id:
                continue
            try:
                rd, _, _why = _frozen_shadow_read(other, _read_paths(other)[0])
                if rd is not None:
                    continue  # frozen: nothing more to collect, nothing to pause
                if pause_reason(other, was) is not None:
                    continue  # already paused before this change
                why = pause_reason(other, now)
                if why is None:
                    continue
                stop = hard_stop_date(other)
                parts.append(f" Pauses {other.study_id} ({why}): no new legs; reads at its hard stop "
                             f"{stop.isoformat() if stop else 'date unknown'}.")
            except Exception:  # noqa: BLE001 -- per-study; never blocks the alert
                logger.warning("rule_study_promotion: pause note for %s failed", other.study_id, exc_info=True)
        return "".join(parts)
    except Exception:  # noqa: BLE001 -- fail soft: the alert goes out without it
        logger.warning("rule_study_promotion: pause note failed", exc_info=True)
        return ""


def _adopted_alert(study: RuleStudy, store: Any, arm: str, key: str, before: Any, after: Any,
                   row_id: Optional[int], *, timing: str, sleeve_note: Optional[str] = None,
                   extra: str = "", settings_obj: Any = None) -> None:
    hint = (f"python scripts/rule_study_promotion.py --rollback {row_id}" if row_id is not None
            else f"restore {key} by hand (runtime-flags store)")
    sleeve = f" {sleeve_note[:1].upper()}{sleeve_note[1:]}." if sleeve_note else ""
    first = _first_cycle_note(study, key, after)
    first += _pauses_note(study, key, before, after, settings_obj)
    _send_alert(
        f"Rule study {study.study_id}: arm {arm} adopted",
        f"{key}: {before!r} -> {after!r} (paper only); {timing}.{sleeve}{extra}{first}"
        f"{_combined_note(study, store)} Record it in {ADOPTION_LEDGER}'s adoption ledger."
        f" Roll back: {hint}",
        "high",
    )


def _elapsed(since: Optional[datetime]) -> str:
    """``"<d>d <h>h since <UTC timestamp>"`` (naive UTC in), or "time unknown"."""
    if not isinstance(since, datetime):
        return "time unknown"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    secs = max(0.0, (now - since).total_seconds())
    return f"{int(secs // 86400)}d {int(secs % 86400 // 3600)}h since {since:%Y-%m-%d %H:%M} UTC"


def _stuck_alert_due(rec: Dict[str, Any]) -> bool:
    """A stuck waiting/deferred decision is due a (re-)alert: at least
    :data:`WAITING_ALERT_AFTER_RUNS` runs or :data:`STUCK_REALERT_DAYS` days
    since its last alert (since it entered the status, before the first)."""
    runs = int(rec.get("attempts") or 0) - int(rec.get("alert_attempts") or 0)
    if runs >= WAITING_ALERT_AFTER_RUNS:
        return True
    last = rec.get("alerted_at") or rec.get("status_since")
    if not isinstance(last, datetime):
        return False
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return now - last >= timedelta(days=STUCK_REALERT_DAYS)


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
        except PromotionStoreReadError:
            raise  # the audit table is unreadable: the whole decision is, too
        except Exception as exc:  # noqa: BLE001 -- fail closed: treat as unsettled
            return f"{other.study_id} (unreadable: {type(exc).__name__})"
    return None


def _baseline_reason(study: RuleStudy, change: Change, settings_obj: Any) -> Optional[str]:
    """Entry studies: why the rest of arm A's baseline no longer holds (None
    when it does). The study's own exit rule (``control_setting``, which an
    exit study's adoption may have moved) and the changed key itself are set
    to their control values first, so only the OTHER entry rules count.

    Sizing studies (S6): the live probe weight and the probe-floor flag must
    still equal the values in force at activation (``activation_controls``,
    from the activation record's ``controls_in_force``, which records the
    definition's ``record_settings`` too): the read measured the probe at
    that weight under that floor rule. A value missing on either side
    refuses (fail closed).

    Exit-rules studies (S5): :func:`_exit_rules_baseline_reason`."""
    if study.kind == KIND_SIZING:
        return _sizing_baseline_reason(study, settings_obj)
    if study.kind == KIND_EXIT_RULES:
        return _exit_rules_baseline_reason(study, change, settings_obj)
    if study.kind != KIND_ENTRY:
        return None
    probe = _copy_with(settings_obj, study.control_setting, study.control_value)
    probe = _copy_with(probe, change.key, change.control_value)
    return pause_reason(study, probe)


def _sizing_baseline_reason(study: RuleStudy, settings_obj: Any) -> Optional[str]:
    """The sizing branch of :func:`_baseline_reason` (S6)."""
    at = dict(getattr(study, "activation_controls", None) or {})
    want = _num(at.get(SIZING_PROBE_KEY))
    live = _num(getattr(settings_obj, SIZING_PROBE_KEY, None))
    if want is None or want <= 0:
        return f"{SIZING_PROBE_KEY} at activation unavailable"
    if live is None or live <= 0 or not _values_equal(live, want):
        return f"{SIZING_PROBE_KEY}={live!r} != activation {want!r}"
    f_want, f_live = at.get(PROBE_FLOOR_KEY), getattr(settings_obj, PROBE_FLOOR_KEY, None)
    if not isinstance(f_want, bool):
        return f"{PROBE_FLOOR_KEY} at activation unavailable"
    if not (isinstance(f_live, bool) and f_want == f_live):
        return f"{PROBE_FLOOR_KEY}={f_live!r} != activation {f_want!r}"
    return None


def _exit_rules_baseline_reason(study: RuleStudy, change: Change, settings_obj: Any) -> Optional[str]:
    """The exit-rules branch of :func:`_baseline_reason` (S5; plan section
    5.2). The arm was measured at k_act (the ATR multiple in force at
    activation, ``activation_controls``) and alone: the live multiple must
    still equal k_act (it is also B's trailing distance), and the OTHER S5
    key must still be at its control value (off), since B and C combined was
    not tested. A value missing or unusable on either side refuses (fail
    closed)."""
    at = dict(getattr(study, "activation_controls", None) or {})
    want = _num(at.get(EXIT_RULES_MULTIPLE_KEY))
    live = _num(getattr(settings_obj, EXIT_RULES_MULTIPLE_KEY, None))
    if want is None or want <= 0:
        return f"{EXIT_RULES_MULTIPLE_KEY} at activation unavailable"
    if live is None or live <= 0 or not _values_equal(live, want):
        return f"{EXIT_RULES_MULTIPLE_KEY}={live!r} != activation {want!r}"
    others = [k for k in (TRAILING_STOP_KEY, TIME_STOP_KEY) if k != change.key]
    if len(others) != 1:
        return f"{change.key} is not an exit-rules key"
    other = others[0]
    other_live = _live_value(other, settings_obj)
    other_control = False if other == TRAILING_STOP_KEY else 0
    if other_live is None:
        return f"{other} unavailable"
    if not _values_equal(other_live, other_control):
        return f"{other}={other_live!r} != control {other_control!r} (B and C combined was not tested)"
    return None


def _decide(study: RuleStudy, store: Any, settings_obj: Any, *, nested: bool = False) -> _Decision:
    """The study's decision. Read-only. ``nested`` (another study's
    cross-study check asking) skips this study's own cross-study check and
    lets an unreadable audit table propagate to the outer decision. An
    unreadable audit table is ``unreadable`` (never "no row": that would
    re-promote an applied study, or alert ``live_changed`` about its own
    adoption)."""
    if nested:
        return _decide_inner(study, store, settings_obj, nested=True)
    try:
        return _decide_inner(study, store, settings_obj, nested=False)
    except PromotionStoreReadError as exc:
        return _Decision("unreadable", f"audit_store_unreadable: {exc}; nothing written", status=S_FAILED)


def _decide_inner(study: RuleStudy, store: Any, settings_obj: Any, *, nested: bool) -> _Decision:
    ing = store.applying_row(study.study_id) if store is not None else None
    frozen_path, sleeve_path = _read_paths(study)
    if ing is not None:
        change, why = derive_change(study, str(ing.get("arm")))
        base_i = dict(arm=ing.get("arm"), read_path=ing.get("read_path"), read_sha256=ing.get("read_sha256"),
                      sleeve_sha256=ing.get("sleeve_read_sha256"), intent=ing)
        if change is None or change.key != ing.get("key"):
            return _Decision("refuse", f"interrupted_apply_unrecognised (row {ing['id']}): {why or 'key mismatch'}",
                             status=S_REFUSED, alert=True, **base_i)
        if claim_token(ing) is None:
            return _Decision("refuse", f"interrupted_apply_unrecognised (row {ing['id']}): no claim token",
                             status=S_REFUSED, alert=True, **base_i)
        age = _row_age_seconds(ing)
        if age is None or age < RECOVERY_MIN_AGE_SECONDS:
            return _Decision("busy", f"apply_in_flight (row {ing['id']})", change=change, **base_i)
        note = None
        if study.kind == KIND_ENTRY:
            state, _, detail = _sleeve_state(study, sleeve_path, str(ing.get("arm")))
            note = detail if state == "ok" else None
        return _Decision("recover", f"interrupted_apply (row {ing['id']})", change=change,
                         value_before=_dec(ing.get("value_before")), sleeve_note=note, **base_i)
    term = store.terminal_row(study.study_id) if store is not None else None
    if term is not None:
        if term["status"] == S_EXPIRED:
            return _Decision("skip", f"expired (row {term['id']}): the frozen read went stale; decide by hand")
        return _Decision("skip", f"already_promoted (row {term['id']}, {term['status']})")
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
    if change is None and (why or "").startswith(MANUAL_ADOPTION_REASON):
        # Report-only arm: nothing is recorded or written, every run says so.
        return _Decision("skip", why, status=S_MANUAL, arm=arm, **base)
    # A stale ADOPT is never applied, whatever it was waiting on until now.
    age, age_detail = _read_age_sessions(rd)
    if age is None:
        return _Decision("refuse", f"read_date_unavailable: {age_detail}", status=S_REFUSED, arm=arm,
                         change=change, alert=True, **base)
    if age > PROMOTION_MAX_READ_AGE_SESSIONS:
        return _Decision(
            "expire",
            f"expired: stale read ({age} ET sessions since its today_et {age_detail} > "
            f"{PROMOTION_MAX_READ_AGE_SESSIONS}); decide by hand",
            status=S_EXPIRED, arm=arm, change=change, alert=True, **base)
    if change is None:
        return _Decision("refuse", why or "registry_arm_not_single_change", status=S_REFUSED, arm=arm, **base)
    sleeve_sha: Optional[str] = None
    sleeve_note: Optional[str] = None
    if study.kind == KIND_ENTRY:
        state, sleeve_sha, detail = _sleeve_state(study, sleeve_path, arm)
        if state == "waiting":
            return _Decision("wait", detail, status=S_WAITING, arm=arm, change=change,
                             sleeve_sha256=sleeve_sha, **base)
        if state == "veto":
            return _Decision("refuse", f"sleeve_contradicts: {detail}", status=S_REFUSED, arm=arm,
                             change=change, sleeve_sha256=sleeve_sha, alert=True, **base)
        if state == "undecided":
            # Fail closed (backlog F2): a frozen sleeve read never changes, so
            # this stands until the read expires or the operator decides.
            logger.warning("rule_study_promotion: %s arm %s not adopted: sleeve undecided: %s",
                           study.study_id, arm, detail)
            return _Decision("refuse", f"sleeve_undecided: {detail}; decide by hand", status=S_REFUSED,
                             arm=arm, change=change, sleeve_sha256=sleeve_sha, alert=True, **base)
        sleeve_note = detail
    extra = dict(arm=arm, change=change, sleeve_sha256=sleeve_sha, sleeve_note=sleeve_note, **base)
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
        return result(S_MANUAL if d.status == S_MANUAL else S_SKIPPED, d.reason)
    if d.action == "unreadable":
        # Not alerted and nothing recorded: the table we would record in is
        # the one we cannot read. Exit code 2 surfaces it.
        return result(S_FAILED, d.reason)
    if dry_run:
        status = {"apply": S_WOULD_APPLY, "recover": S_WOULD_RECOVER,
                  "expire": S_WOULD_EXPIRE}.get(d.action, d.status)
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
        if d.action == "unreadable":
            return result(S_FAILED, d.reason)
    if d.action == "expire":
        return _expire(study, store, d, result)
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
        put_back = "" if "not undone" in d.reason else "; any override this run stored was put back"
        return (f"arm {d.arm}, key {key}: {d.reason}. The shell value wins, so the promotion was not "
                f"applied{put_back}.")
    if d.reason.startswith("interrupted_apply"):
        return (f"arm {d.arm}, key {key}: {d.reason}. An earlier run may have written {key} before it "
                "stopped. Check the runtime-flags store and the audit table.")
    return f"arm {d.arm}, key {key}: {d.reason}. This run wrote nothing."


def _record_open(study: RuleStudy, store: Any, d: _Decision, result: Any) -> PromotionResult:
    """Persist a non-apply decision (deferred / waiting / refused) and alert:
    a refusal once per distinct reason, a deferral once when it starts; a
    waiting or deferred decision that stays stuck alerts again (with how long)
    every :data:`WAITING_ALERT_AFTER_RUNS` runs or :data:`STUCK_REALERT_DAYS`
    days (:func:`_stuck_alert_due`)."""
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
    alerted = False
    if d.alert:
        if d.status == S_DEFERRED:
            if rec.get("prev_status") != S_DEFERRED:  # once, when it first becomes deferred
                _send_alert(f"Rule study {study.study_id}: promotion deferred", _alert_text(d))
                alerted = True
        elif rec["changed"]:
            _send_alert(f"Rule study {study.study_id}: promotion refused", _alert_text(d), "high")
    if not alerted and d.status in (S_WAITING, S_DEFERRED) and _stuck_alert_due(rec):
        stuck = f"{rec['attempts']} runs, {_elapsed(rec.get('status_since'))}"
        if d.status == S_WAITING:
            _send_alert(
                f"Rule study {study.study_id}: still waiting on the sleeve read",
                f"arm {d.arm} is ADOPT on the shadow read but the frozen paper-sleeve read has been "
                f"unavailable for {stuck}: {d.reason}. Retried every run; this run wrote nothing.",
            )
        else:
            _send_alert(
                f"Rule study {study.study_id}: promotion still deferred",
                f"arm {d.arm}, key {key}: deferred for {stuck}: {d.reason}. Retried every run; "
                "this run wrote nothing.",
            )
        alerted = True
    if alerted and d.status in (S_WAITING, S_DEFERRED):
        try:
            store.mark_alerted(rec["id"], rec["attempts"])
        except Exception:  # noqa: BLE001 -- the alert went out; only the re-alert clock is off
            logger.warning("rule_study_promotion: could not record the alert time", exc_info=True)
    return result(d.status, d.reason, promotion_id=rec["id"], attempts=rec["attempts"])


def _expire(study: RuleStudy, store: Any, d: _Decision, result: Any) -> PromotionResult:
    """Settle a stale frozen ADOPT read: the study's row becomes a terminal
    ``expired`` row (one alert; later runs skip it, a rollback refuses it)."""
    key = d.change.key if d.change else None
    try:
        pid = store.mark_expired(
            study_id=study.study_id, reason=d.reason, arm=d.arm, key=key,
            value_after=_enc(d.change.value) if d.change else None,
            read_path=d.read_path, read_sha256=d.read_sha256, sleeve_read_sha256=d.sleeve_sha256,
            actor=_actor(study.study_id, d.arm or "?"),
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("rule_study_promotion: could not record the expiry", exc_info=True)
        return result(S_FAILED, f"audit_store_write_failed ({type(exc).__name__}); decision was expired: {d.reason}")
    if pid is None:
        return result(S_SKIPPED, "slot_taken: another run holds or used this study's promotion; nothing written")
    change = f", key {key} -> {d.change.value!r}" if d.change else ""
    _send_alert(
        f"Rule study {study.study_id}: ADOPT read expired",
        f"arm {d.arm}{change}: {d.reason}. A stale read is never applied automatically: decide by hand "
        f"(and record it in {ADOPTION_LEDGER}'s adoption ledger). Nothing was written; later runs do "
        "nothing for this study.",
        "high",
    )
    return result(S_EXPIRED, d.reason, promotion_id=pid)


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


def _safe_get(store: Any, pid: int) -> Optional[Dict[str, Any]]:
    try:
        return store.get(pid)
    except Exception:  # noqa: BLE001
        return None


def _unreleased_note(store: Any, pid: int, token: str) -> str:
    """Why a row could not be released, accurate about who holds it now."""
    cur = _safe_get(store, pid)
    if cur is None:
        return " (the audit row could not be released or re-read; check the audit table)"
    if cur.get("status") == "applying":
        if claim_token(cur) == token:
            return " (the audit row could not be released; it stays applying and a later run recovers it)"
        return " (another run took over the audit row and is recovering it)"
    return f" (the audit row is now {cur.get('status')}: another run settled it)"


def _release(study: RuleStudy, store: Any, d: _Decision, pid: int, token: str, status: str,
             reason: str, result: Any, *, alert: bool = True, still_changed: bool = False,
             value_before: Any = None) -> PromotionResult:
    """Give the slot back (``applying`` -> ``status``) after a run that did
    not apply; alert. If the row cannot be released the note says who holds
    it now (still this run's ``applying`` row: a later run recovers it)."""
    key = d.change.key if d.change else None
    released = False
    try:
        released = bool(store.release(pid, status, reason, token=token))
    except Exception:  # noqa: BLE001
        logger.error("rule_study_promotion: could not release the promotion slot", exc_info=True)
    note = "" if released else _unreleased_note(store, pid, token)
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
    # 2. Slot held: re-read the store and the effective value NOW, from a
    #    fresh view (this process's settings may predate another process's
    #    write OR deletion of an override).
    ok2, override_now, err2 = _override_before(key, flags_path)
    if not ok2:
        return _release(study, store, d, pid, token, S_FAILED, f"{err2}; nothing written", result)
    if override_now != override_before:
        return _release(study, store, d, pid, token, S_REFUSED,
                        f"live_changed: the runtime-flags store's {key} override changed during this run",
                        result)
    fresh = _fresh_view(settings_obj, flags_path)
    if fresh is None:
        return _release(study, store, d, pid, token, S_REFUSED,
                        f"live_unavailable: {key} cannot be re-read", result)
    if override_now is not None:
        stored = _override_effective(key, override_now, fresh)
        if not _values_equal(stored, control):
            return _release(study, store, d, pid, token, S_REFUSED,
                            f"live_changed: the runtime-flags store holds {key}={_dec(override_now)!r} "
                            f"!= control arm {study.control_arm} {control!r}", result, value_before=stored)
    live = _live_value(key, fresh)
    if live is None:
        return _release(study, store, d, pid, token, S_REFUSED,
                        f"live_unavailable: {key} cannot be re-read", result)
    if not _values_equal(live, control):
        return _release(study, store, d, pid, token, S_REFUSED,
                        f"live_changed: {key}={live!r} != control arm {study.control_arm} {control!r}",
                        result, value_before=live)
    # The rest of the baseline, re-checked on the fresh view too: _decide ran
    # it against this process's settings, which may predate another study's
    # adoption (e.g. S2 moving the ATR multiple under a pending S5 trailing
    # stop, which would then run at a multiple S5 never measured; batch
    # review 13, br017).
    baseline = _baseline_reason(study, d.change, fresh)
    if baseline is not None:
        return _release(study, store, d, pid, token, S_REFUSED, f"baseline_changed:{baseline}",
                        result, value_before=live)
    # Still this run's slot? A recovery may have re-claimed a slow run's row.
    cur = _safe_get(store, pid)
    if cur is None:
        return _release(study, store, d, pid, token, S_FAILED,
                        "audit_store_unreadable: the audit row could not be re-read before the write; "
                        "nothing written", result)
    if cur.get("status") != "applying" or claim_token(cur) != token:
        return result(S_SKIPPED, f"slot_reclaimed (row {pid}): another run took this apply over before it "
                      "wrote; nothing written", promotion_id=pid)
    # 3. Write (stamped with this run's token, so an undo can tell it apart).
    write_actor = _write_actor(actor, token)
    res = rfw.write_override(key, value, actor=write_actor, path=flags_path)
    if res.applies == rfw.APPLIES_ENV_PINNED:
        outcome = _undo_write(key, override_before, write_actor, value, flags_path)
        reason = f"env_pinned: {key} is set in the shell environment"
        if outcome != UNDO_DONE:
            reason += f"; {_undo_reason(outcome, key, value)}"
        return _release(study, store, d, pid, token, S_REFUSED, reason, result,
                        still_changed=outcome == UNDO_FAILED)
    good = res.ok and res.persisted and res.applies in (rfw.APPLIES_IMMEDIATELY, rfw.APPLIES_NEXT_DAEMON_RESTART)
    if not good:
        # A refused or unpersisted write leaves the store as it was.
        return _release(study, store, d, pid, token, S_FAILED,
                        f"write_failed: {res.reason or res.applies}; nothing written", result)
    # 4. Record it. A failure here undoes the write (only while the store
    #    still holds it), so the audit table and the store never disagree.
    timing = _timing_note(res.applies)
    applied_reason = _applied_reason(timing, d.sleeve_note)
    try:
        finished = bool(store.finish_applied(pid, token=token, reason=applied_reason))
        why = "" if finished else "the audit row is no longer this run's applying row"
    except Exception as exc:  # noqa: BLE001
        finished, why = False, f"the audit row failed ({type(exc).__name__})"
    if not finished:
        cur = _safe_get(store, pid)
        if (cur is not None and cur.get("status") == S_APPLIED
                and _values_equal(_dec(cur.get("value_after")), value)):
            # A recovery took the row over and found this run's write landed:
            # it recorded it applied and sent the adopted alert. Not undone.
            logger.warning("rule_study_promotion: %s row %s was recovered by another run", study.study_id, pid)
            return result(S_APPLIED, f"recovered_by_other_run (row {pid}): another run recorded this run's "
                          f"write as applied and sent the adopted alert; not undone; {timing}",
                          promotion_id=pid, wrote=True)
        logger.critical("rule_study_promotion: %s wrote %s but %s; undoing", study.study_id, key, why)
        outcome = _undo_write(key, override_before, write_actor, value, flags_path)
        reason = f"audit_failed_after_write: {why}; {_undo_reason(outcome, key, value)}"
        return _release(study, store, d, pid, token, S_FAILED, reason, result,
                        still_changed=outcome == UNDO_FAILED)
    _adopted_alert(study, store, d.arm, key, d.value_before, value, pid, timing=timing,
                   sleeve_note=d.sleeve_note, settings_obj=settings_obj)
    return result(S_APPLIED, applied_reason, promotion_id=pid, wrote=True)


def _recover(study: RuleStudy, store: Any, d: _Decision, settings_obj: Any, flags_path: Optional[Any],
             result: Any) -> Optional[PromotionResult]:
    """An ``applying`` row older than :data:`RECOVERY_MIN_AGE_SECONDS`: a run
    died (or is very slow) between taking the slot and finishing. First the
    row is re-claimed under a NEW token, conditional on the token it carries
    (another recovery that got there first wins; the original run's own
    finish / release no longer match). Then the fresh live value says what
    happened. Equal to the promoted value: the write landed, so the row
    becomes ``applied`` (and the adopted alert goes out). Equal to the
    control: it never landed, the row becomes ``failed`` and None is
    returned (the caller decides afresh). Anything else: refused, alerted."""
    assert d.change is not None and d.intent is not None
    row = d.intent
    pid, key = int(row["id"]), d.change.key
    value_after, control = _dec(row.get("value_after")), d.change.control_value
    old = claim_token(row)
    if old is None:  # _decide refuses a token-less row; never act on one here
        return result(S_SKIPPED, f"recovery_raced (row {pid}): the row carries no claim token")
    new = uuid.uuid4().hex
    try:
        if not store.reclaim(pid, old_token=old, new_token=new):
            return result(S_SKIPPED, f"recovery_raced (row {pid}): another run took the row first")
    except Exception as exc:  # noqa: BLE001 -- nothing done; the row is unchanged and retried
        logger.error("rule_study_promotion: could not re-claim row %s", pid, exc_info=True)
        return result(S_FAILED, f"recovery_failed ({type(exc).__name__}): row {pid} unchanged; retried",
                      promotion_id=pid)
    live = _fresh_live(key, settings_obj, flags_path)
    try:
        if live is not None and _values_equal(live, value_after):
            timing = _timing_note(None)
            reason = _applied_reason(timing, d.sleeve_note, prefix="applied (recovered after an interrupted run)")
            if not store.finish_applied(pid, token=new, reason=reason):
                return result(S_SKIPPED, f"recovery_raced (row {pid})")
            _adopted_alert(study, store, str(d.arm), key, d.value_before, value_after, pid, timing=timing,
                           sleeve_note=d.sleeve_note, settings_obj=settings_obj,
                           extra=" Recovered: an earlier run wrote it but did not record it.")
            return result(S_APPLIED, f"recovered_applied: the interrupted run's write landed; {timing}",
                          promotion_id=pid, value_before=d.value_before)
        if live is not None and _values_equal(live, control):
            if not store.release(pid, S_FAILED, "interrupted_apply: the write never landed (live = control); "
                                 "retried", token=new):
                return result(S_SKIPPED, f"recovery_raced (row {pid})")
            return None
        reason = (f"interrupted_apply: live {key}={live!r} is neither the control {control!r} nor the "
                  f"promoted value {value_after!r}")
        if not store.release(pid, S_REFUSED, reason, token=new):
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
    from execution.rule_studies import is_supported_kind  # noqa: PLC0415

    for study in active_studies():
        if not is_supported_kind(study):
            # No promotion code for this kind: never derived as an exit study.
            logger.warning("rule_study_promotion: %s skipped (kind %r has no promotion code)",
                           study.study_id, study.kind)
            continue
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
    # Everything below reads a fresh view (a new Settings() plus the store on
    # disk), never this process's possibly stale singleton.
    fresh = _fresh_view(settings_obj, flags_path)
    if fresh is None:
        return PromotionResult(sid, S_REFUSED, f"live_unavailable: {key} cannot be re-read; roll back by hand",
                               **base)
    prior = row["override_before"]
    if prior is not None and _values_equal(_override_effective(key, prior, fresh), value_after):
        return PromotionResult(
            sid, S_REFUSED,
            f"noop_restore: the recorded previous override {key}={_dec(prior)!r} equals the value written "
            f"{value_after!r}; restoring it would change nothing. Roll back by hand", **base)
    live = _live_value(key, fresh)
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
                f"{key}: {value_after!r} undone ({restored}); {_timing_note(res.applies)}. The study is not "
                f"re-armed. Record it in {ADOPTION_LEDGER}'s adoption ledger.",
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
