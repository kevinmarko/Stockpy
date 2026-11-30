"""Registry of the pre-registered rule studies run by the shadow ledger.

A rule study compares main_pipeline's live paper rule (arm A, the control)
with one or more alternative values of ONE rule, without capital: every new
main_pipeline paper entry opens one virtual leg per arm in
``rule_shadow_legs`` (``data/rule_shadow_store.py``), and each leg exits on
the same dashboard rows (``execution/rule_shadow.py``). The pre-registration
(question, arms, n, decision rule) lives in each study's ``doc_path``;
``scripts/rule_study_report.py`` reads the ledger against it.

Five kinds of study exist:

* ``kind="exit"`` (S2): arms differ in the ATR-stop multiple; every new
  main_pipeline paper entry opens one leg per arm.
* ``kind="entry"`` (S3): arms differ in the ENTRY rules (daily/sector caps,
  run-up cap, regime sizing floor, regime veto), described by
  :class:`EntryArmProfile`. Each arm decides its own entries from the cycle's
  BUY candidates (the entry-decision recorder) and its legs open at the
  recorded decision price with a sizing ``weight``; all arms share one exit
  rule (``arms`` holds the same ATR multiple for every arm).
* ``kind="deferral"`` (S4, study automation D2,
  ``.claude/study_automation_d2_s4_implementation_plan.md``): main_pipeline's
  extended-session entries. Arm A mirrors the real pre/post fill; arm B is the
  same entry deferred to the first usable regular-session cycle, opened only
  if that cycle's ``Action Signal`` is still BUY / STRONG BUY. Both arms share
  the LIVE exit rule (the ATR multiple is read each cycle, never paused on).
  Collection (D2 PR 1), the read and the report-only adoption (D2 PR 2) are
  built; its registered definition is ``STUDY_QUEUE[0].definition`` and it
  activates from the queue when a slot frees. An ADOPT is report-only (no
  paper setting switches extended BUYs off): ``rule_study_promotion`` records
  it as ``manual_adoption`` and writes nothing.
* ``kind="sizing"`` (S6, ``.claude/study_automation_d2_s6_implementation_plan.md``):
  every main_pipeline paper entry, in its own session, gets two legs at the
  real fill and the real qty (so both have the same return); arm A carries the
  live weight from the entry-decision log (Kelly where positive, else the
  probe), arm B the probe as live applies it, both recorded in
  ``rule_shadow_sizing``. Both arms share the LIVE exit rule. It pauses on a
  probe-weight change against the value in force at activation. Collection
  (D2 S6 PR 1), the read and the adoption key (PR 2) are built; its
  registered definition is ``STUDY_QUEUE[1].definition`` and it activates
  from the queue after S4, when a slot frees (cap 5 since 2026-11-30). Its ADOPT writes the paper-only
  ``PAPER_PIPELINE_FLAT_PROBE_SIZING`` (``rule_study_promotion``).
* ``kind="exit_rules"`` (S5, ``.claude/study_automation_d2_s5_implementation_plan.md``):
  S2's exit machinery (legs from main_pipeline's entries, one per arm), but the
  arms differ in the exit RULE, not the multiple: :class:`ExitArmProfile` adds a
  trailing stop (high-water mark - k x ATR) or a time stop (N NYSE sessions)
  to the signal exit and the fixed stop. All arms share one multiple, the live
  ``PAPER_PIPELINE_ATR_STOP_MULTIPLE`` in force at activation (operator answer
  1, 2026-11-29: ``multiple_at_activation``; :func:`resolve_queued` replaces
  the nominal arms with it). Collection (D2 S5 PR 1) and the read (PR 2) are
  built; its registered definition is ``STUDY_QUEUE[2].definition`` and it
  activates from the queue after S6 when a slot frees (since 2026-11-30 it no
  longer waits for S2 to settle: the cap is 5 and S2..S6 run concurrently)
  (never while the live multiple is unusable: ``rule_study_queue``'s
  ``control_unavailable``). Its ADOPT writes one paper-only key (D2 S5 PR 3,
  ``rule_study_promotion``): arm B ``PAPER_PIPELINE_TRAILING_STOP_ENABLED``,
  arm C ``PAPER_PIPELINE_TIME_STOP_SESSIONS``; it pauses while either is on
  (:func:`exit_rule_key_pause`).

A study
**pauses** (no NEW legs; existing legs still run to exit) while the live
control setting no longer equals arm A's value, because pairs opened under a
different live rule would not be comparable.

**The queue** (study automation D1 PR 2,
``.claude/study_automation_d1_implementation_plan.md`` Part 2). Studies
registered after the cap was full wait in :data:`STUDY_QUEUE`, in
registration order. A queued study becomes active when
``execution/rule_study_queue.py::activate_due`` (the daily rule-evidence timer)
writes its write-once activation record
``OUTPUT_DIR/rule_studies/<study>_activation.json``; its ``start_date`` comes
from that record. :func:`active_studies`, :func:`registered_studies` and
:func:`get_study` read the records at call time, so every runner picks an
activation up on its next cycle. A queued study whose collection code is not
built (``definition`` None, or a kind outside :data:`SUPPORTED_KINDS`) is never
activated. The import-time check still counts only ``RULE_STUDIES``' active
studies; the runtime slot count (a study holds a slot until its shadow read
freezes) is ``rule_study_queue.slot_holders``.

Stdlib + ``settings`` only, so it is cheap to import.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Tuple

from execution.rule_arm_ids import rule_arm_id
from execution.rule_arm_voids import S3_REBASE_CUTOFF_UTC

logger = logging.getLogger(__name__)

#: Hard ceiling on concurrently active studies (checked at import and by a test).
#: 5 since 2026-11-30 (operator): S2..S6 run concurrently; shadow legs use no
#: capital, so the entry rate is unaffected.
MAX_ACTIVE_STUDIES = 5

KIND_EXIT = "exit"
KIND_ENTRY = "entry"
#: S4: defer an extended-session entry to the next regular open (arms A/B).
KIND_DEFERRAL = "deferral"
#: S6: the live (Kelly-where-positive) weight against the flat probe weight on
#: the same entries (arms A/B; study automation D2, S6 plan section 2.1).
KIND_SIZING = "sizing"
#: S5: the live exits (signal + fixed k x ATR stop) against a trailing stop and
#: a time stop added to them (arms A/B/C, :class:`ExitArmProfile`; study
#: automation D2, S5 plan section 2.1). A new kind, not ``exit`` with an
#: optional field, so a path that does not know ``exit_profiles`` skips it
#: rather than running B or C as copies of A.
KIND_EXIT_RULES = "exit_rules"

STATUS_ACTIVE = "active"
STATUS_CLOSED = "closed"
#: A study in :data:`STUDY_QUEUE`: registered, not collecting until activated.
STATUS_QUEUED = "queued"

#: Kinds whose collection (rule_shadow), report (rule_study_read) and
#: promotion code exist. Every runner skips any other kind, and the queue never
#: activates one (it would otherwise run as an exit study). D2 adds a kind here
#: in the same PR as its code (``deferral``: D2 PR 2, with the read;
#: ``sizing``: D2 S6 PR 2, with the read and the adoption key;
#: ``exit_rules``: D2 S5 PR 2, with the read).
SUPPORTED_KINDS = frozenset({KIND_EXIT, KIND_ENTRY, KIND_DEFERRAL, KIND_SIZING, KIND_EXIT_RULES})

#: Queue entry states (:func:`resolved_queue`).
QSTATE_QUEUED = "queued"
QSTATE_ACTIVE = "active"
#: An activation record that cannot be read, no longer matches the registered
#: definition, or names a study with no definition: the study collects
#: nothing, but it still holds its slot (fail closed: the cap is never
#: exceeded because a file was unreadable). The queue never writes over it.
QSTATE_UNREADABLE = "activation_unreadable"
QSTATE_STALE = "activation_stale"
QSTATE_ORPHAN = "activation_orphan"
SLOT_HOLDING_BAD_STATES = frozenset({QSTATE_UNREADABLE, QSTATE_STALE, QSTATE_ORPHAN})

ACTIVATION_SUFFIX = "_activation.json"

PAUSE_CONTROL_UNAVAILABLE = "control_setting_unavailable"
PAUSE_CONTROL_MISMATCH = "control_setting_changed"
PAUSE_ENTRY_CONTROL_MISMATCH = "entry_control_changed"
PAUSE_ENTRY_CONTROL_UNAVAILABLE = "entry_control_unavailable"
PAUSE_ENTRY_DECISION_LOG_OFF = "entry_decision_log_off"
#: A sizing study (S6): the live probe weight is missing, non-finite or <= 0,
#: so arm B has no weight (the study opens no legs).
PAUSE_PROBE_WEIGHT_OFF = "probe_weight_off"
#: A sizing study (S6): ``PAPER_PIPELINE_FLAT_PROBE_SIZING`` (its own ADOPT
#: key) is on, so every new paper entry logs ``sizing_source="flat_probe"``
#: and arm A's live Kelly sizing no longer exists to pair (batch review 11:
#: without this the study kept showing active while skipping every entry as
#: ``sizing_source_unavailable``).
PAUSE_FLAT_PROBE_SIZING_ON = "flat_probe_sizing_on"

#: The live exit rule a deferral study's legs read each cycle (D1 operator
#: answer 2 / D2 operator answer 1): recorded per leg at open, never paused on.
DEFERRAL_LIVE_MULTIPLE_KEY = "PAPER_PIPELINE_ATR_STOP_MULTIPLE"
#: A sizing study's control setting: arm B's flat weight. Paused on a change
#: against the value in force at activation (S6 operator answer 2).
SIZING_PROBE_KEY = "PAPER_PIPELINE_PROBE_WEIGHT"

#: An exit-rules study (S5) with ``multiple_at_activation``: the activation
#: record's ``controls_in_force`` value of the ATR multiple that every arm
#: takes (operator answer 1, 2026-11-29). Missing or unusable -> the entry
#: resolves ``activation_unreadable`` (holds a slot, collects nothing).
EXIT_RULES_MULTIPLE_KEY = "PAPER_PIPELINE_ATR_STOP_MULTIPLE"
#: S5 arm C's time stop, in NYSE sessions after the entry session: a
#: registered design constant (docs/experiments/s5_exit_rules.md, "Why these
#: numbers"), not a tunable. The definition's profile and its arm label both
#: take it from here.
S5_TIME_STOP_SESSIONS = 20
#: S5's two paper-only adoption keys (D2 S5 PR 3; plan section 5.1): arm B's
#: trailing stop and arm C's time stop on main_pipeline's live paper exits.
EXIT_RULES_TRAILING_KEY = "PAPER_PIPELINE_TRAILING_STOP_ENABLED"
EXIT_RULES_TIME_STOP_KEY = "PAPER_PIPELINE_TIME_STOP_SESSIONS"
#: An exit-rules study (S5) while either adoption key is on: arm A (the
#: signal exit and the fixed stop) no longer replicates live, so no new legs
#: (``exit_rule_key_on:<KEY>``; the #1552 ``flat_probe_sizing_on`` pattern).
#: S4 and S6 are NOT paused on these keys (operator, N1, 2026-11-29).
PAUSE_EXIT_RULE_KEY_ON = "exit_rule_key_on"

_CONTROL_TOL = 1e-9


@dataclass(frozen=True)
class ExitArmProfile:
    """One exit-rules arm's exit rules (``kind="exit_rules"`` studies only).

    Every arm keeps the signal exit and the fixed stop at entry - k x ATR.
    ``trailing`` adds a trailing stop at high-water mark - k x ATR (the same
    k and ATR choice as the fixed stop); ``time_stop_sessions`` adds a time
    stop on the first cycle on or after the Nth NYSE session after the entry
    session (session 0). ``(False, None)`` is the live rule (the control)."""

    trailing: bool = False
    time_stop_sessions: Optional[int] = None


@dataclass(frozen=True)
class EntryArmProfile:
    """One entry-study arm's entry rules (``kind="entry"`` studies only).

    ``None`` for a cap means that rule is OFF for this arm. Rules the arms do
    not vary (stop re-entry cooldown, the kill switch, risk-gate checks other
    than the regime ones) apply to every arm exactly as they did live.
    """

    #: Max new entries per ET session (live: PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY).
    max_new_entries_per_day: Optional[int]
    #: Max open positions per sector (live: PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR).
    max_positions_per_sector: Optional[int]
    #: Max 20-day run-up of a new entry (live: PAPER_PIPELINE_MAX_RUNUP_20D).
    max_runup_20d: Optional[float]
    #: Regime sizing multiplier = max(floor, HMM risk-on probability); 1.0 =
    #: no regime sizing (live: HMM_BEAR_MIN_SIZE_MULTIPLIER in size_down mode).
    regime_size_floor: float
    #: True = a BUY the regime vetoes would have blocked (macro kill switch,
    #: or HMM risk-off above HMM_RISK_OFF_BLOCK_THRESHOLD) opens no leg
    #: (live paper skips them: PAPER_PIPELINE_SKIP_REGIME_GATES=True).
    regime_veto: bool
    #: Earnings blackout window in days (live: PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS);
    #: None = off. The arm reads the entry-decision log's ``rule_earnings``
    #: verdict, which live computes at this window while its own rule is off
    #: (:func:`earnings_observation_days`). S3 amendment 8, arm H.
    earnings_blackout_days: Optional[int] = None


#: The live paper settings an entry study's control arm must equal, as
#: ``(settings field, EntryArmProfile attribute)``; ``None`` in the profile
#: matches a live 0 ("off"). ``regime_veto`` is checked separately against
#: PAPER_PIPELINE_SKIP_REGIME_GATES / HMM_REGIME_GATE_MODE.
#: The paper-only regime size floor (Stage 3). Its live value is
#: :func:`paper_regime_floor` (the setting when set, else
#: HMM_BEAR_MIN_SIZE_MULTIPLIER), never the raw field.
PAPER_REGIME_FLOOR_KEY = "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER"
#: The paper-only full regime veto (Stage 3): what S3's arm F measures.
PAPER_REGIME_VETO_KEY = "PAPER_PIPELINE_REGIME_VETO_ENABLED"

ENTRY_CONTROL_SETTINGS: Tuple[Tuple[str, str], ...] = (
    ("PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", "max_new_entries_per_day"),
    ("PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", "max_positions_per_sector"),
    ("PAPER_PIPELINE_MAX_RUNUP_20D", "max_runup_20d"),
    (PAPER_REGIME_FLOOR_KEY, "regime_size_floor"),
    ("PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", "earnings_blackout_days"),
)


def paper_regime_floor(settings_obj: Any = None) -> Optional[float]:
    """The regime size floor main_pipeline's paper BUYs use:
    ``PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER`` when set, else
    ``HMM_BEAR_MIN_SIZE_MULTIPLIER`` (the floor the dashboard's
    ``Regime_Multiplier`` already carries). None when the value in use is
    missing, non-numeric or not finite (callers fail closed)."""
    if settings_obj is None:
        from settings import settings as settings_obj  # noqa: PLC0415
    raw = getattr(settings_obj, PAPER_REGIME_FLOOR_KEY, None)
    if raw is None:
        raw = getattr(settings_obj, "HMM_BEAR_MIN_SIZE_MULTIPLIER", None)
    if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    v = float(raw)
    return v if math.isfinite(v) else None


@dataclass(frozen=True)
class RuleStudy:
    """One pre-registered rule study. ``arms`` maps arm letter -> ATR multiple."""

    study_id: str
    title: str
    doc_path: str
    #: None only for a queued definition (``status="queued"``): its start
    #: date comes from its activation record (:func:`resolved_queue`).
    start_date: Optional[date]
    arms: Mapping[str, float]
    control_arm: str = "A"
    control_setting: str = "PAPER_PIPELINE_ATR_STOP_MULTIPLE"
    #: Exit studies' read point (entries). Entry studies read on
    #: ``planned_days`` / ``min_divergent_weeks`` instead and ignore these.
    planned_entries: int = 100
    min_divergent: int = 25
    hard_stop_weeks: int = 26
    #: Minimum share of comparable A-shadow closes whose close family
    #: (signal vs stop_atr) and ET exit date match the real main_pipeline
    #: close; below it every verdict is SHADOW_INVALID.
    min_shadow_agreement: float = 0.90
    #: Fewer comparable closes than this -> agreement unavailable, no verdict.
    min_comparable_closes: int = 10
    status: str = STATUS_ACTIVE
    #: Seed and draw count of the report's sign-flip cluster bootstrap.
    bootstrap_seed: int = 20261124
    bootstrap_draws: int = 10_000
    #: One-sided level of the per-arm lower bound. S2: Bonferroni over its 2
    #: treatment arms. Entry studies (S3): the family-wise level of Holm's
    #: step-down across all treatment arms.
    one_sided_alpha: float = 0.025
    extra: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    #: ``"exit"`` (arms = ATR multiples) or ``"entry"`` (arms = the shared
    #: ATR multiple; ``entry_profiles`` = each arm's entry rules).
    kind: str = KIND_EXIT
    entry_profiles: Mapping[str, EntryArmProfile] = field(default_factory=lambda: MappingProxyType({}))
    #: Entry studies read on OBSERVED ET sessions, not entries (same-day
    #: entries are correlated): the read point is ``planned_days`` sessions in
    #: ``RuleShadowStore.observed_sessions`` (the study ran unpaused), or the
    #: hard stop. None for exit studies.
    planned_days: Optional[int] = None
    #: Entry studies, PER ARM: an arm is NOT_MEASURED unless at least this many
    #: ET ISO weeks of observed sessions are divergent for it (some session in
    #: the week where its (symbol, weight) entry set differs from the
    #: control's). Replaces the old study-wide ``min_divergent_days``.
    min_divergent_weeks: Optional[int] = None
    #: Entry studies: live ``taken`` entries in observed sessions needed before
    #: the A-shadow agreement is measured (exit studies use
    #: ``min_comparable_closes``).
    min_agreement_entries: Optional[int] = None
    #: Entry studies: an arm (or the control) whose row_lost share of legs is
    #: above this cannot be ADOPT; it becomes KEEP with that reason.
    max_row_lost_share: Optional[float] = None
    #: Entry studies: every leg is market-adjusted (beta 1) by this symbol's
    #: stored daily-close return over the leg's own holding window.
    benchmark_symbol: Optional[str] = None
    #: Entry studies: other live settings the arms' rules depend on (not
    #: varied by any arm) with the value they were registered under; the
    #: study pauses while any differs, so an adopted arm (Stage 3) does what
    #: was measured. S3: the HMM veto threshold and the macro gate (arm F's
    #: veto) and the position cap (D/E's clamp).
    baseline_settings: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    #: A re-based study (S3 amendment 8): the instant (aware UTC) inside the
    #: ``start_date`` session at which it starts under its current arms.
    #: Entries, shadow legs, run markers, capacity rows and live decisions
    #: stamped before it belong to the earlier arm definitions: never in either
    #: read, never an arm's state, and the sleeves' entries before it are voided
    #: (``rule_arm_voids.is_rebase_voided``). None = starts at 00:00 ET of
    #: ``start_date``. Ignored (midnight ET) when not inside that session, so a
    #: fixture that moves ``start_date`` keeps the old behaviour.
    rebased_at: Optional[datetime] = None
    #: Deferral studies (S4) only: the floor of usable pairs for a verdict
    #: (fewer at the read is UNDERPOWERED) and the minimum mean effect in
    #: ``net_ret`` units (a fraction: S4's "+0.5 points" is 0.005). None for
    #: every other kind.
    min_usable_pairs: Optional[int] = None
    min_effect: Optional[float] = None
    #: Sizing studies (S6) only: the fixed reference equity of the dollar
    #: metric (d_i = reference_equity * (w_B - w_A) * r_i) and the
    #: comparability guard (sum w_B <= max_weight_ratio * sum w_A). None for
    #: every other kind.
    reference_equity: Optional[float] = None
    max_weight_ratio: Optional[float] = None
    #: The activation record's ``controls_in_force`` (``resolve_queued``
    #: fills it for a sizing study; empty otherwise). Not part of the
    #: identity: it is what the study pauses against, not what it measures.
    activation_controls: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    #: Display only: what each arm does, in words, for a kind whose ``arms``
    #: values are not what the arms vary (a deferral or sizing study's arms
    #: are one shared exit rule). Read by the Rule Tests detail
    #: (``pilots/rule_study_lab.py``); never part of the identity, the read or
    #: any runner. Empty = no labels (exit and entry studies describe their
    #: arms from ``arms`` / ``entry_profiles``). Left out of equality too
    #: (``compare=False``): two studies that measure the same thing are equal.
    arm_labels: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}), compare=False)
    #: Exit-rules studies (S5) only: each arm's exit rules (empty for every
    #: other kind; :data:`EXIT_RULES_ONLY_FIELDS`).
    exit_profiles: Mapping[str, ExitArmProfile] = field(default_factory=lambda: MappingProxyType({}))
    #: Exit-rules studies (S5) only: every arm's multiple is the live
    #: ``PAPER_PIPELINE_ATR_STOP_MULTIPLE`` in force at activation, not the
    #: nominal ``arms`` value (:func:`resolve_queued`; operator answer 1).
    multiple_at_activation: bool = False

    def __post_init__(self) -> None:
        # Freeze the mappings so the frozen dataclass is genuinely immutable.
        object.__setattr__(self, "arms", MappingProxyType(dict(self.arms)))
        object.__setattr__(self, "entry_profiles", MappingProxyType(dict(self.entry_profiles)))
        object.__setattr__(self, "baseline_settings", MappingProxyType(dict(self.baseline_settings)))
        object.__setattr__(self, "activation_controls", MappingProxyType(dict(self.activation_controls)))
        object.__setattr__(self, "arm_labels", MappingProxyType(dict(self.arm_labels)))
        object.__setattr__(self, "exit_profiles", MappingProxyType(dict(self.exit_profiles)))

    @property
    def control_value(self) -> float:
        return float(self.arms[self.control_arm])

    @property
    def treatment_arms(self) -> Tuple[str, ...]:
        return tuple(a for a in sorted(self.arms) if a != self.control_arm)

    @property
    def arm_ids(self) -> Tuple[str, ...]:
        return tuple(sorted(self.arms))


RULE_STUDIES: Tuple[RuleStudy, ...] = (
    RuleStudy(
        study_id="s2_atr_stop",
        title="S2: the ATR stop multiple (2.0 / 2.5 / 3.5)",
        doc_path="docs/experiments/s2_atr_stop.md",
        start_date=date(2026, 11, 24),
        arms={"A": 2.5, "B": 2.0, "C": 3.5},
        control_arm="A",
        control_setting="PAPER_PIPELINE_ATR_STOP_MULTIPLE",
        planned_entries=100,
        min_divergent=25,
        hard_stop_weeks=26,
        min_shadow_agreement=0.90,
    ),
    RuleStudy(
        study_id="s3_entry_rules",
        title="S3: entry caps and regime levels (one change per arm vs live)",
        doc_path="docs/experiments/s3_entry_rules.md",
        # Amendment 8 (2026-11-25, operator: "no caps"): re-based. The study
        # starts at execution.rule_arm_voids.S3_REBASE_CUTOFF_UTC inside this
        # session (study_starts_at); everything before it ran under the old
        # arm definitions and is voided / left out of both reads.
        start_date=date(2026, 11, 25),
        rebased_at=S3_REBASE_CUTOFF_UTC,
        kind=KIND_ENTRY,
        # One shared exit rule (the live 2.5x ATR stop + signal exits).
        arms={a: 2.5 for a in "ABCDEFGH"},
        # Arm A = the live paper control with NO entry caps (daily, sector and
        # run-up caps all off; regime floor 0.25; regime vetoes skipped on
        # paper). Each other arm puts back ONE rule, and that rule is the only
        # thing (besides the shared exits, the kill switch and the account's
        # own risk-gate checks) that may stop one of its buys.
        entry_profiles={
            "A": EntryArmProfile(None, None, None, 0.25, False),  # control: live, no caps
            "B": EntryArmProfile(None, 2, None, 0.25, False),     # sector cap 2 back on
            "C": EntryArmProfile(None, None, 0.10, 0.25, False),  # run-up cap 0.10 back on
            "D": EntryArmProfile(None, None, None, 0.50, False),  # regime floor 0.50
            "E": EntryArmProfile(None, None, None, 1.00, False),  # no regime sizing
            "F": EntryArmProfile(None, None, None, 0.25, True),   # regime veto applied
            "G": EntryArmProfile(3, None, None, 0.25, False),     # daily cap 3 back on
            # Added at pre-registration, before the re-base instant (operator,
            # 2026-11-25: "we need to do a study for that"): the 5-day
            # earnings blackout back on. Report-only: auto-adoption never
            # writes PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS.
            "H": EntryArmProfile(None, None, None, 0.25, False, earnings_blackout_days=5),
        },
        control_arm="A",
        control_setting="PAPER_PIPELINE_ATR_STOP_MULTIPLE",
        planned_entries=100,
        min_divergent=25,
        planned_days=60,
        min_divergent_weeks=8,
        min_agreement_entries=30,
        max_row_lost_share=0.10,
        benchmark_symbol="SPY",
        hard_stop_weeks=26,
        min_shadow_agreement=0.90,
        # Family-wise one-sided level across the 7 treatment arms; the report
        # applies Holm's step-down to the arms' bounds.
        one_sided_alpha=0.05,
        # Amendment 2026-11-24 (before the start): what arm F's veto and the
        # D/E weight clamp depend on, as deployed. The operator runs with the
        # macro gate off (.env), so F's macro veto is the gate-off rule:
        # missing macro data or a RECESSION / CREDIT EVENT regime only.
        baseline_settings={
            "HMM_RISK_OFF_BLOCK_THRESHOLD": 0.8,
            "MACRO_REGIME_GATE_ENABLED": False,
            "MAX_POSITION_WEIGHT": 1.0,
        },
    ),
)


@dataclass(frozen=True)
class QueuedStudy:
    """A registered study waiting for a slot under ``MAX_ACTIVE_STUDIES``.

    ``definition`` is its :class:`RuleStudy` (``status="queued"``,
    ``start_date=None``), supplied by the PR that builds its collection code;
    None until then, and a study without one is never activated
    (``collection_not_built``). ``waits_for``: studies that must have SETTLED
    (shadow read frozen, and their promotion terminal or nothing to adopt)
    before this one may activate, even with a free slot."""

    study_id: str
    title: str
    doc_path: str
    position: int
    registered_on: date
    waits_for: Tuple[str, ...] = ()
    definition: Optional[RuleStudy] = None


#: The queue, in registration order (docs/experiments/README.md; each study
#: file's "Queue" section). Ids are the stems of the frozen-read paths each file
#: registers (``OUTPUT_DIR/rule_studies/<id>_read.json``). Strict order: a head
#: that cannot activate holds the queue (operator answer 1, 2026-11-27).
STUDY_QUEUE: Tuple[QueuedStudy, ...] = (
    QueuedStudy(
        study_id="s4_extended_hours_entries",
        title="S4: defer extended-hours BUYs to the next regular open",
        doc_path="docs/experiments/s4_extended_hours_entries.md",
        position=1,
        registered_on=date(2026, 11, 27),
        # The registered definition (docs/experiments/s4_extended_hours_entries.md,
        # the 2026-11-28 D2 note; .claude/study_automation_d2_s4_implementation_plan.md
        # section 2.1). The arms are one shared exit rule kept for the identity
        # and stale checks: both legs stop at the LIVE multiple each cycle
        # (operator answer 1), and the study never pauses on it.
        definition=RuleStudy(
            study_id="s4_extended_hours_entries",
            title="S4: defer extended-hours BUYs to the next regular open",
            doc_path="docs/experiments/s4_extended_hours_entries.md",
            start_date=None,
            status=STATUS_QUEUED,
            kind=KIND_DEFERRAL,
            arms={"A": 2.5, "B": 2.5},
            control_arm="A",
            control_setting="PAPER_PIPELINE_ATR_STOP_MULTIPLE",
            planned_entries=80,
            hard_stop_weeks=40,
            # Unused by this kind (the validator requires > 0).
            min_divergent=1,
            min_shadow_agreement=0.90,
            min_comparable_closes=10,
            one_sided_alpha=0.05,
            bootstrap_draws=10_000,
            bootstrap_seed=20261127,
            # "+0.5 points" in percent is 0.005 in net_ret units (reading 1).
            min_usable_pairs=40,
            min_effect=0.005,
            extra=MappingProxyType({"record_settings": ("ENTRY_DECISION_LOG_ENABLED",), "report_only": True}),
            # The doc's Arms table, in words (display only; not in the identity).
            arm_labels={"A": "enter at the extended-hours fill", "B": "defer to the regular session"},
        ),
    ),
    QueuedStudy(
        study_id="s6_sizing",
        title="S6: Kelly lower-bound weight against the flat probe weight",
        doc_path="docs/experiments/s6_sizing.md",
        position=2,
        registered_on=date(2026, 11, 27),
        # The registered definition (docs/experiments/s6_sizing.md, the
        # 2026-11-28 D2 notes; .claude/study_automation_d2_s6_implementation_plan.md
        # section 2.1). The arms are one shared exit rule kept for the identity
        # only: both legs stop at the LIVE multiple each cycle (D1 operator
        # answer 2); arm A's weight is the logged live weight, arm B's the probe
        # as live applies it. ``activation_controls`` comes from the activation
        # record (resolve_queued), never from here.
        definition=RuleStudy(
            study_id="s6_sizing",
            title="S6: Kelly lower-bound weight against the flat probe weight",
            doc_path="docs/experiments/s6_sizing.md",
            start_date=None,
            status=STATUS_QUEUED,
            kind=KIND_SIZING,
            arms={"A": 2.5, "B": 2.5},
            control_arm="A",
            control_setting=SIZING_PROBE_KEY,
            planned_entries=100,
            min_divergent=25,
            hard_stop_weeks=26,
            min_shadow_agreement=0.90,
            min_comparable_closes=10,
            one_sided_alpha=0.05,
            bootstrap_draws=10_000,
            bootstrap_seed=20261127,
            reference_equity=100_000.0,
            max_weight_ratio=1.25,
            extra=MappingProxyType({"record_settings": (
                "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY", "ENTRY_DECISION_LOG_ENABLED",
                "PAPER_PIPELINE_ATR_STOP_MULTIPLE", "KELLY_SAMPLE_START_DATE")}),
            # The doc's Arms table, in words (display only; not in the identity).
            arm_labels={"A": "Kelly weight", "B": "flat paper probe"},
        ),
    ),
    QueuedStudy(
        study_id="s5_exit_rules",
        title="S5: trailing stop and time stop against the 2.5x ATR stop",
        doc_path="docs/experiments/s5_exit_rules.md",
        position=3,
        registered_on=date(2026, 11, 27),
        # No waits_for since 2026-11-30 (operator): S5 runs alongside S2 at the
        # live multiple in force at activation; an S2 adoption of a different
        # multiple pauses it (control_setting_changed).
        # The registered definition (docs/experiments/s5_exit_rules.md and its
        # 2026-11-29 notes; .claude/study_automation_d2_s5_implementation_plan.md
        # section 2.2). ``arms`` hold the registration's nominal 2.5 for the
        # identity only: with ``multiple_at_activation`` every arm takes k_act,
        # the live PAPER_PIPELINE_ATR_STOP_MULTIPLE the activation record saw
        # (resolve_queued; operator answer 1). ``activation_controls`` comes
        # from that record, never from here.
        definition=RuleStudy(
            study_id="s5_exit_rules",
            title="S5: trailing stop and time stop against the 2.5x ATR stop",
            doc_path="docs/experiments/s5_exit_rules.md",
            start_date=None,
            status=STATUS_QUEUED,
            kind=KIND_EXIT_RULES,
            arms={"A": 2.5, "B": 2.5, "C": 2.5},
            multiple_at_activation=True,
            exit_profiles={
                "A": ExitArmProfile(),                                          # control: the live exits
                "B": ExitArmProfile(trailing=True),                             # + trailing stop
                "C": ExitArmProfile(time_stop_sessions=S5_TIME_STOP_SESSIONS),  # + time stop
            },
            control_arm="A",
            control_setting=EXIT_RULES_MULTIPLE_KEY,
            planned_entries=120,
            min_divergent=25,
            hard_stop_weeks=30,
            min_shadow_agreement=0.90,
            min_comparable_closes=10,
            # Bonferroni over the two treatment arms (registration line 96).
            one_sided_alpha=0.025,
            bootstrap_draws=10_000,
            # The registration date (reading 9); independent of k_act.
            bootstrap_seed=20261127,
            extra=MappingProxyType({"record_settings": (
                "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", "RULE_STUDY_MAX_UNIVERSE_SYMBOLS",
                "PAPER_PIPELINE_TRAILING_STOP_ENABLED", "PAPER_PIPELINE_TIME_STOP_SESSIONS")}),
            # The doc's Arms table, in words, with no multiple in the text: every
            # arm's multiple is k_act, shown from the payload (display only; not
            # in the identity).
            arm_labels={
                "A": "fixed ATR stop",
                "B": "fixed ATR stop + trailing stop",
                "C": f"fixed ATR stop + {S5_TIME_STOP_SESSIONS}-session time stop",
            },
        ),
    ),
)


#: RuleStudy fields only an entry study may set (None on exit studies).
ENTRY_ONLY_FIELDS: Tuple[str, ...] = (
    "planned_days", "min_divergent_weeks", "min_agreement_entries",
    "max_row_lost_share", "benchmark_symbol",
)

#: RuleStudy fields only a deferral study may set (None on the other kinds).
DEFERRAL_ONLY_FIELDS: Tuple[str, ...] = ("min_usable_pairs", "min_effect")

#: RuleStudy fields only a sizing study may set (None on the other kinds).
SIZING_ONLY_FIELDS: Tuple[str, ...] = ("reference_equity", "max_weight_ratio")

#: RuleStudy fields only an exit-rules study may set (empty / False on the
#: other kinds).
EXIT_RULES_ONLY_FIELDS: Tuple[str, ...] = ("exit_profiles", "multiple_at_activation")


#: Memo of the ET conversions below, keyed on what they depend on (the study
#: dataclass is not hashable; ``replace(..., rebased_at=...)`` in tests changes
#: the key, so a stale value is never served).
_START_CACHE: Dict[Tuple[Any, Any, Any], Tuple[Optional[datetime], datetime]] = {}


def _start_pair(study: Any) -> Tuple[Optional[datetime], datetime]:
    """``(re-base instant or None, start instant)`` for ``study``, memoised."""
    key = (getattr(study, "study_id", None), getattr(study, "rebased_at", None),
           getattr(study, "start_date", None))
    hit = _START_CACHE.get(key)
    if hit is not None:
        return hit
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    et = ZoneInfo("America/New_York")
    cut = getattr(study, "rebased_at", None)
    rebased: Optional[datetime] = None
    if isinstance(cut, datetime) and cut.tzinfo is not None \
            and cut.astimezone(et).date() == study.start_date:
        rebased = cut.astimezone(timezone.utc)
    start = rebased if rebased is not None else datetime.combine(
        study.start_date, time(0, 0), tzinfo=et).astimezone(timezone.utc)
    pair = (rebased, start)
    if len(_START_CACHE) > 256:
        _START_CACHE.clear()
    _START_CACHE[key] = pair
    return pair


def study_starts_at(study: Any) -> datetime:
    """The instant (aware UTC) the study starts: its re-base instant
    (``RuleStudy.rebased_at``, :func:`study_rebased_at`) when it has one inside
    its ``start_date`` session, else 00:00 ET of ``start_date``.

    Everything stamped before it (entries, shadow legs, run markers,
    capacity rows, live decisions) belongs to the study's earlier arm
    definitions, or to no study at all."""
    return _start_pair(study)[1]


def study_rebased_at(study: Any) -> Optional[datetime]:
    """The study's re-base instant (aware UTC) when it has one inside its
    ``start_date`` ET session (``RuleStudy.rebased_at``), else None."""
    return _start_pair(study)[0]


def is_on_or_after_start(study: Any, ts: Any) -> Optional[bool]:
    """Whether the instant ``ts`` (aware, or naive = UTC) is at or after
    :func:`study_starts_at`; None when ``ts`` is not a datetime."""
    if ts is None:
        return None
    if hasattr(ts, "to_pydatetime"):
        ts = ts.to_pydatetime()
    if not isinstance(ts, datetime):
        return None
    t = ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)
    return t >= study_starts_at(study)


def validate_registry(studies: Tuple[RuleStudy, ...] = RULE_STUDIES,
                      queue: Optional[Tuple["QueuedStudy", ...]] = None) -> None:
    """Raise ``ValueError`` on a malformed registry (developer error).

    ``studies`` (``RULE_STUDIES``): every study is ``active`` or ``closed``
    with a start date, and at most ``MAX_ACTIVE_STUDIES`` are active.
    ``queue`` (default: :data:`STUDY_QUEUE` when ``studies`` is ``RULE_STUDIES``,
    else none; ``()`` skips it): ids unique across
    both, positions 1..n, known ``waits_for`` ids, and each definition queued
    (``status="queued"``, ``start_date=None``, no re-base) and well-formed.
    Queued entries never count toward the cap."""
    seen = set()
    n_active = 0
    for st in studies:
        if st.study_id in seen:
            raise ValueError(f"duplicate rule study id {st.study_id!r}")
        seen.add(st.study_id)
        if st.status not in (STATUS_ACTIVE, STATUS_CLOSED):
            raise ValueError(f"{st.study_id}: RULE_STUDIES holds active or closed studies "
                             f"(status {st.status!r}); a queued study belongs in STUDY_QUEUE")
        if not isinstance(st.start_date, date):
            raise ValueError(f"{st.study_id}: an active or closed study needs a start_date")
        _validate_study(st)
        if st.status == STATUS_ACTIVE:
            n_active += 1

    if n_active > MAX_ACTIVE_STUDIES:
        raise ValueError(f"{n_active} active rule studies > MAX_ACTIVE_STUDIES={MAX_ACTIVE_STUDIES}")
    if queue is None:
        # The queue is checked against the real registry only: a caller
        # validating its own tuple of studies is not judged on the queue's waits_for.
        queue = STUDY_QUEUE if studies is RULE_STUDIES else ()
    _validate_queue(queue, seen)


def _validate_queue(queue: Tuple["QueuedStudy", ...], taken: set) -> None:
    ids = set(taken)
    positions = []
    for q in queue:
        if q.study_id in ids:
            raise ValueError(f"duplicate rule study id {q.study_id!r} (queue)")
        ids.add(q.study_id)
        positions.append(q.position)
    if sorted(positions) != list(range(1, len(queue) + 1)):
        raise ValueError(f"queue positions must be 1..{len(queue)} with no repeats: {positions}")
    for q in queue:
        for w in q.waits_for:
            if w not in ids or w == q.study_id:
                raise ValueError(f"{q.study_id}: waits_for names an unknown study {w!r}")
        d = q.definition
        if d is None:
            continue
        if d.study_id != q.study_id:
            raise ValueError(f"{q.study_id}: definition has study_id {d.study_id!r}")
        if d.status != STATUS_QUEUED:
            raise ValueError(f"{q.study_id}: a queued definition has status 'queued' (got {d.status!r})")
        if d.start_date is not None:
            raise ValueError(f"{q.study_id}: a queued definition has no start_date (it comes from activation)")
        if d.rebased_at is not None:
            raise ValueError(f"{q.study_id}: a queued definition cannot be re-based")
        if d.kind in SUPPORTED_KINDS:  # an unbuilt kind stays queued, unvalidated
            _validate_study(dataclasses.replace(d, start_date=date(2000, 1, 3), status=STATUS_ACTIVE))


def _validate_study(st: RuleStudy) -> None:
    """One study's own checks (arms, n, kind, re-base, kind-specific fields)."""
    if st.control_arm not in st.arms:
        raise ValueError(f"{st.study_id}: control arm {st.control_arm!r} not in arms")
    if len(st.arms) < 2:
        raise ValueError(f"{st.study_id}: needs a control and at least one treatment arm")
    for arm, mult in st.arms.items():
        rule_arm_id(st.study_id, arm)  # validates the id grammar
        m = float(mult)
        if not (math.isfinite(m) and m > 0):
            raise ValueError(f"{st.study_id}/{arm}: multiple must be finite and > 0")
    if st.planned_entries <= 0 or st.min_divergent <= 0 or st.hard_stop_weeks <= 0:
        raise ValueError(f"{st.study_id}: planned_entries/min_divergent/hard_stop_weeks must be > 0")
    if not (0.0 < st.min_shadow_agreement <= 1.0):
        raise ValueError(f"{st.study_id}: min_shadow_agreement must be in (0, 1]")
    if st.kind not in SUPPORTED_KINDS:
        raise ValueError(f"{st.study_id}: unknown kind {st.kind!r}")
    for arm, label in dict(st.arm_labels).items():
        if arm not in st.arms or not isinstance(label, str) or not label.strip():
            raise ValueError(f"{st.study_id}: arm_labels must name its arms with non-empty text ({arm!r})")
    if st.rebased_at is not None and study_rebased_at(st) is None:
        raise ValueError(f"{st.study_id}: rebased_at must be timezone-aware and inside "
                         f"the start_date ET session")
    if st.kind != KIND_DEFERRAL:
        for name in DEFERRAL_ONLY_FIELDS:
            if getattr(st, name) is not None:
                raise ValueError(f"{st.study_id}: {name} only applies to kind='deferral'")
    if st.kind != KIND_SIZING:
        for name in SIZING_ONLY_FIELDS:
            if getattr(st, name) is not None:
                raise ValueError(f"{st.study_id}: {name} only applies to kind='sizing'")
    if st.kind != KIND_EXIT_RULES:
        if st.exit_profiles:
            raise ValueError(f"{st.study_id}: exit_profiles only apply to kind='exit_rules'")
        if st.multiple_at_activation is not False:
            raise ValueError(f"{st.study_id}: multiple_at_activation only applies to kind='exit_rules'")
    if st.kind == KIND_ENTRY:
        _validate_entry_study(st)
    else:
        if st.entry_profiles:
            raise ValueError(f"{st.study_id}: entry_profiles only apply to kind='entry'")
        if st.baseline_settings:
            raise ValueError(f"{st.study_id}: baseline_settings only apply to kind='entry'")
        for name in ENTRY_ONLY_FIELDS:
            if getattr(st, name) is not None:
                raise ValueError(f"{st.study_id}: {name} only applies to kind='entry'")
        if st.kind == KIND_DEFERRAL:
            _validate_deferral_study(st)
        elif st.kind == KIND_SIZING:
            _validate_sizing_study(st)
        elif st.kind == KIND_EXIT_RULES:
            _validate_exit_rules_study(st)


def _validate_exit_rules_study(st: RuleStudy) -> None:
    """An exit-rules study (S5): exactly arms A (the control), B and C with
    one shared multiple, the ATR multiple as the control setting, a profile
    per arm with A's the live rule ``(False, None)`` and each treatment
    differing from A's in exactly one field, ``time_stop_sessions`` None or
    an int > 0, and ``multiple_at_activation`` a bool. The generic checks
    already refuse entry profiles, baseline settings and the entry,
    deferral and sizing fields."""
    if set(st.arms) != {"A", "B", "C"} or st.control_arm != "A":
        raise ValueError(f"{st.study_id}: an exit-rules study has exactly arms A (control), B and C")
    if st.control_setting != EXIT_RULES_MULTIPLE_KEY:
        raise ValueError(f"{st.study_id}: an exit-rules study's control setting is {EXIT_RULES_MULTIPLE_KEY}")
    if len({float(v) for v in st.arms.values()}) != 1:
        raise ValueError(f"{st.study_id}: exit-rules arms share one multiple (equal multiples)")
    if set(st.exit_profiles) != set(st.arms):
        raise ValueError(f"{st.study_id}: exit_profiles must cover exactly the arms")
    if not isinstance(st.multiple_at_activation, bool):
        raise ValueError(f"{st.study_id}: multiple_at_activation must be a bool")
    for arm, prof in st.exit_profiles.items():
        if not isinstance(prof, ExitArmProfile):
            raise ValueError(f"{st.study_id}/{arm}: an exit profile is an ExitArmProfile")
        if not isinstance(prof.trailing, bool):
            raise ValueError(f"{st.study_id}/{arm}: trailing must be a bool")
        n = prof.time_stop_sessions
        if n is not None and (isinstance(n, bool) or not isinstance(n, int) or n <= 0):
            raise ValueError(f"{st.study_id}/{arm}: time_stop_sessions is None (off) or an integer > 0")
    control = st.exit_profiles[st.control_arm]
    if control != ExitArmProfile():
        raise ValueError(f"{st.study_id}: the control arm's exit profile is the live rule (no trailing, "
                         f"no time stop)")
    for arm in st.treatment_arms:
        prof = st.exit_profiles[arm]
        changed = int(prof.trailing != control.trailing) + int(prof.time_stop_sessions != control.time_stop_sessions)
        if changed != 1:
            raise ValueError(f"{st.study_id}/{arm}: a treatment arm changes exactly one exit rule from the control")


def _validate_sizing_study(st: RuleStudy) -> None:
    """A sizing study (S6): exactly arms A (control) and B with one shared
    exit rule (equal multiples, kept for the identity only; the legs stop at
    the LIVE multiple), the probe weight as its control setting, and its two
    read fields set. The generic checks already refuse entry profiles,
    baseline settings and the entry / deferral fields."""
    if set(st.arms) != {"A", "B"} or st.control_arm != "A":
        raise ValueError(f"{st.study_id}: a sizing study has exactly arms A (control) and B")
    if st.control_setting != SIZING_PROBE_KEY:
        raise ValueError(f"{st.study_id}: a sizing study's control setting is {SIZING_PROBE_KEY}")
    if abs(float(st.arms["A"]) - float(st.arms["B"])) > _CONTROL_TOL:
        raise ValueError(f"{st.study_id}: sizing arms share one exit rule (equal multiples)")
    for name, lo, strict in (("reference_equity", 0.0, True), ("max_weight_ratio", 1.0, False)):
        v = getattr(st, name)
        ok = (v is not None and not isinstance(v, bool) and isinstance(v, (int, float))
              and math.isfinite(float(v)) and (float(v) > lo if strict else float(v) >= lo))
        if not ok:
            raise ValueError(f"{st.study_id}: a sizing study needs {name} finite and "
                             f"{'>' if strict else '>='} {lo:g}")


def _validate_deferral_study(st: RuleStudy) -> None:
    """A deferral study: exactly arms A (control) and B with one shared exit
    rule (equal multiples, kept for the identity and stale checks; the legs
    stop at the LIVE multiple), and its two read fields set."""
    if set(st.arms) != {"A", "B"} or st.control_arm != "A":
        raise ValueError(f"{st.study_id}: a deferral study has exactly arms A (control) and B")
    if st.control_setting != DEFERRAL_LIVE_MULTIPLE_KEY:
        raise ValueError(f"{st.study_id}: a deferral study records {DEFERRAL_LIVE_MULTIPLE_KEY} as its control setting")
    if abs(float(st.arms["A"]) - float(st.arms["B"])) > _CONTROL_TOL:
        raise ValueError(f"{st.study_id}: deferral arms share one exit rule (equal multiples)")
    n = st.min_usable_pairs
    if n is None or isinstance(n, bool) or not isinstance(n, int) or n <= 0:
        raise ValueError(f"{st.study_id}: a deferral study needs min_usable_pairs as an integer > 0")
    if n > st.planned_entries:
        raise ValueError(f"{st.study_id}: min_usable_pairs cannot exceed planned_entries")
    eff = st.min_effect
    if eff is None or isinstance(eff, bool) or not isinstance(eff, (int, float)) \
            or not (math.isfinite(float(eff)) and float(eff) > 0):
        raise ValueError(f"{st.study_id}: a deferral study needs min_effect finite and > 0 (a net_ret fraction)")


def _validate_entry_study(st: RuleStudy) -> None:
    if set(st.entry_profiles) != set(st.arms):
        raise ValueError(f"{st.study_id}: entry_profiles must cover exactly the arms")
    if len({float(v) for v in st.arms.values()}) != 1:
        raise ValueError(f"{st.study_id}: entry-study arms share one exit rule (one ATR multiple)")
    for name in ("planned_days", "min_divergent_weeks", "min_agreement_entries"):
        v = getattr(st, name)
        if v is None or isinstance(v, bool) or not isinstance(v, int) or v <= 0:
            raise ValueError(f"{st.study_id}: entry studies need {name} as an integer > 0")
    share = st.max_row_lost_share
    if share is None or isinstance(share, bool) or not (math.isfinite(float(share)) and 0.0 < float(share) <= 1.0):
        raise ValueError(f"{st.study_id}: entry studies need max_row_lost_share in (0, 1]")
    if not (isinstance(st.benchmark_symbol, str) and st.benchmark_symbol.strip()):
        raise ValueError(f"{st.study_id}: entry studies need a benchmark_symbol (market adjustment)")
    for arm, prof in st.entry_profiles.items():
        for cap in (prof.max_new_entries_per_day, prof.max_positions_per_sector):
            if cap is not None and (isinstance(cap, bool) or int(cap) != cap or cap <= 0):
                raise ValueError(f"{st.study_id}/{arm}: caps are None (off) or positive integers")
        if prof.max_runup_20d is not None:
            r = float(prof.max_runup_20d)
            if not (math.isfinite(r) and r > 0):
                raise ValueError(f"{st.study_id}/{arm}: max_runup_20d is None (off) or finite > 0")
        f = float(prof.regime_size_floor)
        if not (math.isfinite(f) and 0.0 <= f <= 1.0):
            raise ValueError(f"{st.study_id}/{arm}: regime_size_floor must be in [0, 1]")
        if not isinstance(prof.regime_veto, bool):
            raise ValueError(f"{st.study_id}/{arm}: regime_veto must be a bool")
        eb = prof.earnings_blackout_days
        if eb is not None and (isinstance(eb, bool) or not isinstance(eb, int) or eb <= 0):
            raise ValueError(f"{st.study_id}/{arm}: earnings_blackout_days is None (off) or an integer > 0")
    windows = {p.earnings_blackout_days for p in st.entry_profiles.values() if p.earnings_blackout_days}
    if len(windows) > 1:
        # Live logs ONE would-withhold verdict per candidate (at
        # earnings_observation_days); two windows could not both be priced.
        raise ValueError(f"{st.study_id}: at most one earnings_blackout_days window across the arms")


validate_registry()


def earnings_observation_days(studies: Optional[Tuple[RuleStudy, ...]] = None) -> int:
    """The earnings-blackout window an active entry study's arm tests (S3's
    arm H: 5), or 0 when none does. While live's own blackout is off, the
    paper loop computes and logs each BUY candidate's would-withhold verdict
    at this window (``rule_earnings``) without acting on it, so the arm
    prices the rule exactly as live would. Never raises (unreadable -> 0,
    and the arm then fails closed on a missing verdict)."""
    try:
        best = 0
        for st in active_studies(studies):
            if st.kind != KIND_ENTRY:
                continue
            for prof in (st.entry_profiles or {}).values():
                days = getattr(prof, "earnings_blackout_days", None)
                if isinstance(days, int) and not isinstance(days, bool) and days > best:
                    best = days
        return best
    except Exception:  # noqa: BLE001 -- observation only
        return 0


def active_studies(studies: Optional[Tuple[RuleStudy, ...]] = None) -> Tuple[RuleStudy, ...]:
    """Studies with status ``active`` (paused and read-frozen ones included).

    With ``studies`` None: ``RULE_STUDIES``' active studies, then every queued
    study that has a valid activation record (resolved with its activation
    start date), in queue order. A study whose read is frozen stays here: the
    report still prints it and the promotion still acts on it; it only stops
    holding a slot and opening new legs (``rule_study_queue``)."""
    if studies is not None:
        return tuple(s for s in studies if s.status == STATUS_ACTIVE)
    return tuple(s for s in RULE_STUDIES if s.status == STATUS_ACTIVE) + activated_studies()


def registered_studies() -> Tuple[RuleStudy, ...]:
    """Every study with data: ``RULE_STUDIES`` plus the activated queued
    studies (resolved). For loops that need start dates (cards, reports)."""
    return tuple(RULE_STUDIES) + activated_studies()


def is_supported_kind(study: Any) -> bool:
    """Whether the study's kind has collection, report and promotion code."""
    return getattr(study, "kind", None) in SUPPORTED_KINDS


def collection_ready(q: QueuedStudy) -> bool:
    """A queued study can be activated only once its collection code exists."""
    return q.definition is not None and is_supported_kind(q.definition)


# ---------------------------------------------------------------------------
# Activation records (written by execution/rule_study_queue.py, write-once)
# ---------------------------------------------------------------------------

def activation_path(study_id: str, output_dir: Any = None) -> Path:
    """``OUTPUT_DIR/rule_studies/<study>_activation.json`` (next to its read)."""
    if output_dir is None:
        from settings import settings  # noqa: PLC0415

        output_dir = settings.OUTPUT_DIR
    return Path(output_dir) / "rule_studies" / f"{study_id}{ACTIVATION_SUFFIX}"


def definition_identity(study: Any) -> Dict[str, Any]:
    """The registered parameters an activation is valid for (JSON-able). A
    record whose stored identity differs is stale: the study does not collect
    and the operator decides (``docs/RUNBOOK.md``). Title and doc path are
    left out (a dated note may be appended to the doc at any time)."""
    ident: Dict[str, Any] = {
        "kind": study.kind,
        "arms": {str(a): float(v) for a, v in dict(study.arms).items()},
        "control_arm": study.control_arm,
        "control_setting": study.control_setting,
        "planned_entries": study.planned_entries,
        "min_divergent": study.min_divergent,
        "hard_stop_weeks": study.hard_stop_weeks,
        "min_shadow_agreement": study.min_shadow_agreement,
        "min_comparable_closes": study.min_comparable_closes,
        "one_sided_alpha": study.one_sided_alpha,
        "bootstrap_seed": study.bootstrap_seed,
        "bootstrap_draws": study.bootstrap_draws,
        "entry_profiles": {str(a): dataclasses.asdict(p) for a, p in dict(study.entry_profiles).items()},
        "baseline_settings": dict(study.baseline_settings),
        "planned_days": study.planned_days,
        "min_divergent_weeks": study.min_divergent_weeks,
        "min_agreement_entries": study.min_agreement_entries,
        "max_row_lost_share": study.max_row_lost_share,
        "benchmark_symbol": study.benchmark_symbol,
    }
    if getattr(study, "kind", None) == KIND_DEFERRAL:
        # Deferral-only keys, added for that kind alone so no existing
        # study's identity (or activation record) changes.
        ident["min_usable_pairs"] = study.min_usable_pairs
        ident["min_effect"] = study.min_effect
    if getattr(study, "kind", None) == KIND_SIZING:
        # Sizing-only keys, for that kind alone (as above). The activation
        # controls are what it pauses against, never part of the identity.
        ident["reference_equity"] = study.reference_equity
        ident["max_weight_ratio"] = study.max_weight_ratio
    if getattr(study, "kind", None) == KIND_EXIT_RULES:
        # Exit-rules-only keys, for that kind alone (as above). The identity
        # comes from the UNRESOLVED definition (nominal arms), so it is the
        # same before and after activation; k_act is the activation's.
        ident["exit_profiles"] = {str(a): dataclasses.asdict(p) for a, p in dict(study.exit_profiles).items()}
        ident["multiple_at_activation"] = bool(study.multiple_at_activation)
    return json.loads(json.dumps(ident, default=str))


def read_activation(study_id: str, output_dir: Any = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """``(record, problem)``: ``(None, None)`` when there is no record,
    ``(None, why)`` when one exists but cannot be used as a record."""
    path = activation_path(study_id, output_dir)
    if not path.exists():
        return None, None
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return None, f"{path}: unreadable ({type(exc).__name__}: {exc})"
    if not isinstance(rec, dict) or rec.get("study_id") != study_id:
        return None, f"{path}: not an activation record of {study_id}"
    return rec, None


def resolve_queued(q: QueuedStudy, output_dir: Any = None) -> Dict[str, Any]:
    """One queue entry's state: ``{"queued", "state", "reason", "study",
    "activation"}``. ``study`` is the resolved, active :class:`RuleStudy` only
    in state ``active``. Never raises (an error is ``activation_unreadable``)."""
    out: Dict[str, Any] = {"queued": q, "state": QSTATE_QUEUED, "reason": None, "study": None, "activation": None}
    try:
        rec, problem = read_activation(q.study_id, output_dir)
        if rec is None and problem is None:
            if not collection_ready(q):
                out["reason"] = "collection_not_built"
            return out
        if problem is not None:
            out.update(state=QSTATE_UNREADABLE, reason=problem)
            return out
        out["activation"] = rec
        if q.definition is None:
            out.update(state=QSTATE_ORPHAN, reason="an activation record exists but the study has no definition")
            return out
        if not is_supported_kind(q.definition):
            out.update(state=QSTATE_STALE, reason=f"kind {q.definition.kind!r} has no collection code")
            return out
        if rec.get("definition_identity") != definition_identity(q.definition):
            out.update(state=QSTATE_STALE,
                       reason="the registered definition changed after activation (definition_identity differs)")
            return out
        try:
            start = date.fromisoformat(str(rec.get("start_date")))
        except (TypeError, ValueError):
            out.update(state=QSTATE_UNREADABLE, reason=f"start_date unreadable: {rec.get('start_date')!r}")
            return out
        resolved = dataclasses.replace(q.definition, status=STATUS_ACTIVE, start_date=start)
        if q.definition.kind == KIND_SIZING:
            # S6 pauses on a probe-weight change against the value in force
            # at activation (operator answer 2), so it carries that record.
            ctl = rec.get("controls_in_force")
            resolved = dataclasses.replace(resolved, activation_controls=dict(ctl) if isinstance(ctl, dict) else {})
        if q.definition.kind == KIND_EXIT_RULES:
            resolved, problem = _resolve_exit_rules(resolved, rec)
            if problem is not None:
                out.update(state=QSTATE_UNREADABLE, reason=problem)
                return out
        out.update(state=QSTATE_ACTIVE, study=resolved)
        return out
    except Exception as exc:  # noqa: BLE001 -- fail closed: holds its slot, collects nothing
        out.update(state=QSTATE_UNREADABLE, reason=f"{type(exc).__name__}: {exc}")
        return out


def _resolve_exit_rules(resolved: RuleStudy, rec: Mapping[str, Any]) -> Tuple[RuleStudy, Optional[str]]:
    """An exit-rules study (S5) at activation: ``activation_controls`` from
    the record's ``controls_in_force`` and, with ``multiple_at_activation``,
    every arm's multiple replaced by the recorded live multiple k_act
    (operator answer 1, 2026-11-29). ``(study, problem)``: a missing,
    non-numeric, non-finite or <= 0 k_act is a problem (the entry resolves
    ``activation_unreadable``: it holds a slot and collects nothing)."""
    ctl = rec.get("controls_in_force")
    controls = dict(ctl) if isinstance(ctl, dict) else {}
    out = dataclasses.replace(resolved, activation_controls=controls)
    if not resolved.multiple_at_activation:
        return out, None
    k_act = live_deferral_multiple(_Controls(controls))
    if k_act is None:
        return out, (f"controls_in_force {EXIT_RULES_MULTIPLE_KEY} unusable: "
                     f"{controls.get(EXIT_RULES_MULTIPLE_KEY)!r}")
    return dataclasses.replace(out, arms={a: k_act for a in resolved.arms}), None


def resolved_queue(output_dir: Any = None) -> List[Dict[str, Any]]:
    """:func:`resolve_queued` for every :data:`STUDY_QUEUE` entry, in order."""
    return [resolve_queued(q, output_dir) for q in sorted(STUDY_QUEUE, key=lambda x: x.position)]


def activated_studies(output_dir: Any = None) -> Tuple[RuleStudy, ...]:
    """The queued studies with a valid activation record, resolved, in queue
    order. Only entries with a definition are read (no file I/O otherwise).
    Never raises."""
    out: List[RuleStudy] = []
    try:
        for q in sorted(STUDY_QUEUE, key=lambda x: x.position):
            if q.definition is None:
                continue
            r = resolve_queued(q, output_dir)
            if r["state"] == QSTATE_ACTIVE:
                out.append(r["study"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("rule studies: activated queue studies unreadable (%s); none used", exc)
    return tuple(out)


def sizing_only_arms(study: Any) -> frozenset:
    """Arms whose entry profile differs from the control's ONLY in
    ``regime_size_floor``: same names as the control at a scaled size, so
    they get no sleeve. Never raises (unreadable -> none)."""
    try:
        profs = dict(getattr(study, "entry_profiles", {}) or {})
        ctrl = profs.get(study.control_arm)
        if ctrl is None:
            return frozenset()
        out = set()
        for arm, prof in profs.items():
            if arm == study.control_arm or prof == ctrl:
                continue
            if dataclasses.replace(prof, regime_size_floor=ctrl.regime_size_floor) == ctrl:
                out.add(arm)
        return frozenset(out)
    except Exception as exc:  # noqa: BLE001
        logger.warning("rule-arm sleeves: sizing-only arms unreadable (%s)", exc)
        return frozenset()


def get_study(study_id: str) -> Optional[RuleStudy]:
    """The study by id: a ``RULE_STUDIES`` entry, or an activated queued study
    (resolved with its activation start date); None for an unknown id or a
    queued study that is not active."""
    for s in RULE_STUDIES:
        if s.study_id == study_id:
            return s
    for s in activated_studies():
        if s.study_id == study_id:
            return s
    return None


def get_queued(study_id: str) -> Optional[QueuedStudy]:
    for q in STUDY_QUEUE:
        if q.study_id == study_id:
            return q
    return None


def pause_reason(study: RuleStudy, settings_obj: Any = None) -> Optional[str]:
    """Why the study opens no NEW legs right now, or None when it may.

    A deferral study (S4) pauses only on the entry decision log being off or
    the live ATR multiple being unusable (:func:`_deferral_pause_reason`).
    A sizing study (S6) pauses on the log being off, an unusable probe weight
    or one that differs from the value in force at activation, and an
    unusable ATR multiple (:func:`_sizing_pause_reason`).
    An exit-rules study (S5) takes the generic compare below against its
    RESOLVED arms, i.e. against k_act, the multiple in force at activation
    (operator answer 1, 2026-11-29); its open legs keep their stored k_act.
    It then pauses while either of its own adoption keys is on
    (:func:`exit_rule_key_pause`, D2 S5 PR 3).
    Otherwise paused when the live control setting is missing, non-finite, <= 0 or
    differs from arm A's registered value; for an entry study also while any
    live entry rule or the regime handling differs from arm A's profile
    (:func:`_entry_pause_reason`). Fails closed (paused) on any read error.
    Existing legs keep running either way.
    """
    try:
        if settings_obj is None:
            from settings import settings as settings_obj  # noqa: PLW0127
        if study.kind == KIND_DEFERRAL:
            # Before the generic compare: a deferral study never pauses on a
            # changed multiple (D1 operator answer 2).
            return _deferral_pause_reason(study, settings_obj)
        if study.kind == KIND_SIZING:
            # Before the generic compare: the probe is compared with the value
            # in force at activation, not arm A's multiple.
            return _sizing_pause_reason(study, settings_obj)
        raw = getattr(settings_obj, study.control_setting, None)
        if raw is None or isinstance(raw, bool):
            return PAUSE_CONTROL_UNAVAILABLE
        live = float(raw)
        if not math.isfinite(live) or live <= 0:
            return f"{PAUSE_CONTROL_MISMATCH}:{study.control_setting}={live}"
        if abs(live - study.control_value) > _CONTROL_TOL:
            return (
                f"{PAUSE_CONTROL_MISMATCH}:{study.control_setting}={live} "
                f"!= arm {study.control_arm} {study.control_value}"
            )
        if study.kind == KIND_ENTRY:
            return _entry_pause_reason(study, settings_obj)
        if study.kind == KIND_EXIT_RULES:
            return exit_rule_key_pause(settings_obj)
        return None
    except Exception:  # noqa: BLE001 -- fail closed
        return PAUSE_CONTROL_UNAVAILABLE


def exit_rule_key_pause(settings_obj: Any) -> Optional[str]:
    """An exit-rules study's (S5) pause on its own adoption keys, after the
    generic compare: ``exit_rule_key_on:<KEY>`` while
    ``PAPER_PIPELINE_TRAILING_STOP_ENABLED`` is True or
    ``PAPER_PIPELINE_TIME_STOP_SESSIONS`` is > 0 (set by hand mid-collection:
    an ADOPT freezes the read first, so the study is already settling when the
    key flips), and also while either reads as something other than its type
    (fail closed). A missing attribute reads as off. None otherwise."""
    trailing = getattr(settings_obj, EXIT_RULES_TRAILING_KEY, False)
    if trailing is True or not isinstance(trailing, bool):
        return f"{PAUSE_EXIT_RULE_KEY_ON}:{EXIT_RULES_TRAILING_KEY}"
    sessions = getattr(settings_obj, EXIT_RULES_TIME_STOP_KEY, 0)
    if isinstance(sessions, bool) or not isinstance(sessions, int) or sessions != 0:
        return f"{PAUSE_EXIT_RULE_KEY_ON}:{EXIT_RULES_TIME_STOP_KEY}"
    return None


def hard_stop_date(study: Any) -> Optional[date]:
    """The ET date the study's hard stop is reached: the first ``today`` with
    ``rule_study_read.weeks_elapsed(study, today) >= hard_stop_weeks``
    (``(today - start_date).days / 7 >= hard_stop_weeks``). None when the
    start date or the hard stop is unknown (a queued definition)."""
    start = getattr(study, "start_date", None)
    raw = getattr(study, "hard_stop_weeks", None)
    if not isinstance(start, date) or raw is None or isinstance(raw, bool):
        return None
    try:
        weeks = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(weeks) or weeks <= 0:
        return None
    if isinstance(start, datetime):
        start = start.date()
    return start + timedelta(days=math.ceil(7.0 * weeks))


def hard_stop_instant(study: Any) -> Optional[datetime]:
    """00:00 ET on :func:`hard_stop_date` (aware UTC): the instant the read's
    ``hard_stop`` turns true. An entry at or before it was made before the
    hard stop; one after it was not (S4/S6 cohorts at the hard stop, and
    the shadow stops opening their legs from it). None when unknown."""
    day = hard_stop_date(study)
    if day is None:
        return None
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    return datetime.combine(day, time(0, 0), tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)


def live_deferral_multiple(settings_obj: Any = None) -> Optional[float]:
    """The live ``PAPER_PIPELINE_ATR_STOP_MULTIPLE`` a deferral study's legs
    stop at, or None when it is missing, non-numeric, non-finite or <= 0
    (callers fail closed: no new legs, no stop check). Never raises."""
    try:
        if settings_obj is None:
            from settings import settings as settings_obj  # noqa: PLC0415
        raw = getattr(settings_obj, DEFERRAL_LIVE_MULTIPLE_KEY, None)
        if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        v = float(raw)
        return v if (math.isfinite(v) and v > 0) else None
    except Exception:  # noqa: BLE001 -- unreadable: unknown
        return None


def _deferral_pause_reason(study: RuleStudy, settings_obj: Any) -> Optional[str]:
    """Deferral-study half of :func:`pause_reason`. Paused while the entry
    decision log is off (the study identifies its entries from it) or the
    live ATR multiple is unusable; NEVER on a changed multiple (both arms run
    at the live one; D1 operator answer 2)."""
    if getattr(settings_obj, "ENTRY_DECISION_LOG_ENABLED", None) is not True:
        return PAUSE_ENTRY_DECISION_LOG_OFF
    if live_deferral_multiple(settings_obj) is None:
        return PAUSE_CONTROL_UNAVAILABLE
    return None


def live_probe_weight(settings_obj: Any = None) -> Optional[float]:
    """The live ``PAPER_PIPELINE_PROBE_WEIGHT`` (a sizing study's arm B
    weight before the regime scaling), or None when it is missing,
    non-numeric, non-finite or <= 0. Never raises."""
    try:
        if settings_obj is None:
            from settings import settings as settings_obj  # noqa: PLC0415
        raw = getattr(settings_obj, SIZING_PROBE_KEY, None)
        if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        v = float(raw)
        return v if (math.isfinite(v) and v > 0) else None
    except Exception:  # noqa: BLE001 -- unreadable: unknown
        return None


def _sizing_pause_reason(study: RuleStudy, settings_obj: Any) -> Optional[str]:
    """Sizing-study (S6) half of :func:`pause_reason`, in order: the entry
    decision log off (arm A's weight comes from it) -> ``entry_decision_log_off``;
    the live probe weight unusable -> ``probe_weight_off``; the probe weight
    in force at activation (``activation_controls``) missing or unusable ->
    ``control_setting_unavailable`` (fail closed); the live probe differs from
    it -> ``control_setting_changed:...`` (operator answer 2); the live ATR
    multiple unusable -> ``control_setting_unavailable``; the study's own
    adoption key ``PAPER_PIPELINE_FLAT_PROBE_SIZING`` on ->
    ``flat_probe_sizing_on`` (no Kelly-sized arm A to pair). NEVER on a
    changed ATR multiple (D1 operator answer 2) or the probe-floor flag."""
    if getattr(settings_obj, "ENTRY_DECISION_LOG_ENABLED", None) is not True:
        return PAUSE_ENTRY_DECISION_LOG_OFF
    live = live_probe_weight(settings_obj)
    if live is None:
        return PAUSE_PROBE_WEIGHT_OFF
    at_activation = live_probe_weight(_Controls(getattr(study, "activation_controls", None) or {}))
    if at_activation is None:
        return PAUSE_CONTROL_UNAVAILABLE
    if abs(live - at_activation) > _CONTROL_TOL:
        return f"{PAUSE_CONTROL_MISMATCH}:{SIZING_PROBE_KEY}={live} != activation {at_activation}"
    if live_deferral_multiple(settings_obj) is None:
        return PAUSE_CONTROL_UNAVAILABLE
    if getattr(settings_obj, "PAPER_PIPELINE_FLAT_PROBE_SIZING", False) is True:
        # Turned on by hand mid-collection (an ADOPT freezes the read first,
        # so the study is settling before the key flips): arm A is no longer
        # the live Kelly sizing, so no new pair can be formed.
        return PAUSE_FLAT_PROBE_SIZING_ON
    return None


class _Controls:
    """Attribute view of a ``controls_in_force`` mapping (for the live readers)."""

    def __init__(self, controls: Mapping[str, Any]) -> None:
        self.__dict__.update({str(k): v for k, v in dict(controls).items()})


def _entry_pause_reason(study: RuleStudy, settings_obj: Any) -> Optional[str]:
    """Entry-study half of :func:`pause_reason`: the live paper entry rules
    must equal arm A's profile, or arm A is not a faithful control and pairs
    opened under a different live rule would not be comparable.

    Checks, in order: each ``ENTRY_CONTROL_SETTINGS`` field against arm A's
    profile (``None`` in the profile matches a live ``None`` or 0 = off), then
    the regime handling (arm A ``regime_veto=False`` needs
    ``PAPER_PIPELINE_SKIP_REGIME_GATES`` on and ``HMM_REGIME_GATE_MODE ==
    "size_down"``; ``regime_veto=True`` needs the regime gates not skipped).
    A missing or non-numeric setting is "unavailable" (fail closed).
    """
    prof = study.entry_profiles.get(study.control_arm)
    if prof is None:
        return PAUSE_ENTRY_CONTROL_UNAVAILABLE
    # The arms are fed from the entry-decision recorder: with the log off no
    # candidates are published, so say the study is paused rather than let it
    # look like it is collecting.
    if getattr(settings_obj, "ENTRY_DECISION_LOG_ENABLED", None) is not True:
        return PAUSE_ENTRY_DECISION_LOG_OFF
    for field_name, attr in ENTRY_CONTROL_SETTINGS:
        want = getattr(prof, attr)
        if field_name == PAPER_REGIME_FLOOR_KEY:
            # The effective paper floor (the paper setting, else the shared one).
            raw = paper_regime_floor(settings_obj)
            if raw is None:
                return f"{PAUSE_ENTRY_CONTROL_UNAVAILABLE}:{field_name}"
        elif not hasattr(settings_obj, field_name):
            return f"{PAUSE_ENTRY_CONTROL_UNAVAILABLE}:{field_name}"
        else:
            raw = getattr(settings_obj, field_name)
        if raw is not None and (isinstance(raw, bool) or not isinstance(raw, (int, float))):
            return f"{PAUSE_ENTRY_CONTROL_UNAVAILABLE}:{field_name}"
        if raw is not None and not math.isfinite(float(raw)):
            return f"{PAUSE_ENTRY_CONTROL_UNAVAILABLE}:{field_name}"
        if want is None:
            if raw is None or abs(float(raw)) <= _CONTROL_TOL:
                continue
            return f"{PAUSE_ENTRY_CONTROL_MISMATCH}:{field_name}={raw} != arm {study.control_arm} off"
        if raw is None:
            return f"{PAUSE_ENTRY_CONTROL_MISMATCH}:{field_name}=off != arm {study.control_arm} {want}"
        if abs(float(raw) - float(want)) > _CONTROL_TOL:
            return f"{PAUSE_ENTRY_CONTROL_MISMATCH}:{field_name}={raw} != arm {study.control_arm} {want}"
    for name, want in study.baseline_settings.items():
        if not hasattr(settings_obj, name):
            return f"{PAUSE_ENTRY_CONTROL_UNAVAILABLE}:{name}"
        raw = getattr(settings_obj, name)
        if isinstance(want, bool) or isinstance(raw, bool):
            same = isinstance(raw, bool) and isinstance(want, bool) and raw == want
        else:
            try:
                same = math.isfinite(float(raw)) and abs(float(raw) - float(want)) <= _CONTROL_TOL
            except (TypeError, ValueError):
                return f"{PAUSE_ENTRY_CONTROL_UNAVAILABLE}:{name}"
        if not same:
            return f"{PAUSE_ENTRY_CONTROL_MISMATCH}:{name}={raw!r} != registered {want!r}"
    skip = getattr(settings_obj, "PAPER_PIPELINE_SKIP_REGIME_GATES", None)
    mode = getattr(settings_obj, "HMM_REGIME_GATE_MODE", None)
    veto = getattr(settings_obj, PAPER_REGIME_VETO_KEY, False)
    if not isinstance(skip, bool):
        return f"{PAUSE_ENTRY_CONTROL_UNAVAILABLE}:PAPER_PIPELINE_SKIP_REGIME_GATES"
    if not isinstance(veto, bool):
        return f"{PAUSE_ENTRY_CONTROL_UNAVAILABLE}:{PAPER_REGIME_VETO_KEY}"
    if prof.regime_veto:
        # The full veto: the paper-only switch (works in size_down mode), or
        # the regime gates not skipped in block mode.
        if not (veto or (not skip and mode == "block")):
            return f"{PAUSE_ENTRY_CONTROL_MISMATCH}:{PAPER_REGIME_VETO_KEY}=False != arm {study.control_arm} veto"
    else:
        if veto:
            return f"{PAUSE_ENTRY_CONTROL_MISMATCH}:{PAPER_REGIME_VETO_KEY}=True != arm {study.control_arm} no veto"
        if not skip:
            return f"{PAUSE_ENTRY_CONTROL_MISMATCH}:PAPER_PIPELINE_SKIP_REGIME_GATES=False != arm {study.control_arm} no veto"
        if mode != "size_down":
            return f"{PAUSE_ENTRY_CONTROL_MISMATCH}:HMM_REGIME_GATE_MODE={mode!r} != size_down"
    return None


def is_paused(study: RuleStudy, settings_obj: Any = None) -> bool:
    """True when the study must not open new legs (see :func:`pause_reason`)."""
    return pause_reason(study, settings_obj) is not None
