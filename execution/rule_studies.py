"""Registry of the pre-registered rule studies run by the shadow ledger.

A rule study compares main_pipeline's live paper rule (arm A, the control)
with one or more alternative values of ONE rule, without capital: every new
main_pipeline paper entry opens one virtual leg per arm in
``rule_shadow_legs`` (``data/rule_shadow_store.py``), and each leg exits on
the same dashboard rows (``execution/rule_shadow.py``). The pre-registration
(question, arms, n, decision rule) lives in each study's ``doc_path``;
``scripts/rule_study_report.py`` reads the ledger against it.

Two kinds of study exist:

* ``kind="exit"`` (S2): arms differ in the ATR-stop multiple; every new
  main_pipeline paper entry opens one leg per arm.
* ``kind="entry"`` (S3): arms differ in the ENTRY rules (daily/sector caps,
  run-up cap, regime sizing floor, regime veto), described by
  :class:`EntryArmProfile`. Each arm decides its own entries from the cycle's
  BUY candidates (the entry-decision recorder) and its legs open at the
  recorded decision price with a sizing ``weight``; all arms share one exit
  rule (``arms`` holds the same ATR multiple for every arm).

A study
**pauses** (no NEW legs; existing legs still run to exit) while the live
control setting no longer equals arm A's value, because pairs opened under a
different live rule would not be comparable.

Stdlib + ``settings`` only, so it is cheap to import.
"""
from __future__ import annotations

import dataclasses
import logging
import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from types import MappingProxyType
from typing import Any, Dict, Mapping, Optional, Tuple

from execution.rule_arm_ids import rule_arm_id
from execution.rule_arm_voids import S3_REBASE_CUTOFF_UTC

logger = logging.getLogger(__name__)

#: Hard ceiling on concurrently active studies (checked at import and by a test).
MAX_ACTIVE_STUDIES = 2

KIND_EXIT = "exit"
KIND_ENTRY = "entry"

STATUS_ACTIVE = "active"
STATUS_CLOSED = "closed"

PAUSE_CONTROL_UNAVAILABLE = "control_setting_unavailable"
PAUSE_CONTROL_MISMATCH = "control_setting_changed"
PAUSE_ENTRY_CONTROL_MISMATCH = "entry_control_changed"
PAUSE_ENTRY_CONTROL_UNAVAILABLE = "entry_control_unavailable"
PAUSE_ENTRY_DECISION_LOG_OFF = "entry_decision_log_off"

_CONTROL_TOL = 1e-9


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
    start_date: date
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

    def __post_init__(self) -> None:
        # Freeze the mappings so the frozen dataclass is genuinely immutable.
        object.__setattr__(self, "arms", MappingProxyType(dict(self.arms)))
        object.__setattr__(self, "entry_profiles", MappingProxyType(dict(self.entry_profiles)))
        object.__setattr__(self, "baseline_settings", MappingProxyType(dict(self.baseline_settings)))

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


#: RuleStudy fields only an entry study may set (None on exit studies).
ENTRY_ONLY_FIELDS: Tuple[str, ...] = (
    "planned_days", "min_divergent_weeks", "min_agreement_entries",
    "max_row_lost_share", "benchmark_symbol",
)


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


def validate_registry(studies: Tuple[RuleStudy, ...] = RULE_STUDIES) -> None:
    """Raise ``ValueError`` on a malformed registry (developer error)."""
    seen = set()
    n_active = 0
    for st in studies:
        if st.study_id in seen:
            raise ValueError(f"duplicate rule study id {st.study_id!r}")
        seen.add(st.study_id)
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
        if st.kind not in (KIND_EXIT, KIND_ENTRY):
            raise ValueError(f"{st.study_id}: unknown kind {st.kind!r}")
        if st.rebased_at is not None and study_rebased_at(st) is None:
            raise ValueError(f"{st.study_id}: rebased_at must be timezone-aware and inside "
                             f"the start_date ET session")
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
        if st.status == STATUS_ACTIVE:
            n_active += 1

    if n_active > MAX_ACTIVE_STUDIES:
        raise ValueError(f"{n_active} active rule studies > MAX_ACTIVE_STUDIES={MAX_ACTIVE_STUDIES}")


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
    """Registered studies with status ``active`` (paused ones included)."""
    src = RULE_STUDIES if studies is None else studies
    return tuple(s for s in src if s.status == STATUS_ACTIVE)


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
    for s in RULE_STUDIES:
        if s.study_id == study_id:
            return s
    return None


def pause_reason(study: RuleStudy, settings_obj: Any = None) -> Optional[str]:
    """Why the study opens no NEW legs right now, or None when it may.

    Paused when the live control setting is missing, non-finite, <= 0 or
    differs from arm A's registered value; for an entry study also while any
    live entry rule or the regime handling differs from arm A's profile
    (:func:`_entry_pause_reason`). Fails closed (paused) on any read error.
    Existing legs keep running either way.
    """
    try:
        if settings_obj is None:
            from settings import settings as settings_obj  # noqa: PLW0127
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
        return None
    except Exception:  # noqa: BLE001 -- fail closed
        return PAUSE_CONTROL_UNAVAILABLE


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
