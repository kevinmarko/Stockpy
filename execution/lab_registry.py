"""Machine-readable registry of the paper-lab studies (stdlib only).

The lab's studies are pre-registered in ``docs/experiments/lab_README.md`` and
one file per study (``docs/experiments/l<N>_*.md``). This module COPIES the
facts those files state, so code (the Experiments screen,
``pilots/experiments.py``) can list every lab group and arm before it trades.
It decides nothing: every date, condition and planned sample here is the doc's
own wording. Where docs disagreed, the operator settled it by a dated note
(lab_README.md, 2026-11-27 "six places" note) and the registry carries the
settled wording: L5, L6 and L8 paper trade only if the treatment arm and
``lab/control/equal_weight`` both pass the gate (rule 4), stated in each of
their files' dated notes.

The docs are the source of truth. ``tests/test_lab_registry.py`` fails when
this file and the docs drift apart: a sleeve id, read date, condition or
planned sample that a doc does not state, a ``lab/<group>/<arm>`` id a doc
states that is not registered, or a ``docs/experiments/l<N>_*.md`` study with no
entry here. To add a lab study: write its doc, then add its ``LabStudy`` below.

Like ``execution/lab_sleeve_ids.py`` this is a leaf with no project imports.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from typing import List, Optional, Tuple

LAB_PREFIX = "lab/"
LAB_README = "docs/experiments/lab_README.md"

#: lab_README.md, shared schedule (the dated note that added L5-L9): when a
#: group's backtest read is late, its start and both reads move together.
DATES_MOVE_RULE = (
    "A group whose backtest read is not written into its file by then starts on the first "
    "trading day of the month after its read, and its fidelity and edge reads move by the same amount."
)

STATUS_REGISTERED = "registered"
STATUS_PROPOSED = "proposed"
STATUS_BACKTEST_ONLY = "backtest_only"

ROLE_TREATMENT = "treatment"
ROLE_CONTROL = "control"

EQUAL_WEIGHT_SLEEVE_ID = "lab/control/equal_weight"
RANDOM_CONTROL_SLEEVE_ID = "lab/control/random"
CONTROL_GROUP = "control"


@dataclass(frozen=True)
class LabArm:
    arm: str
    role: str  # ROLE_TREATMENT | ROLE_CONTROL


@dataclass(frozen=True)
class LabStudy:
    """One pre-registered lab study, as its doc states it."""

    study_id: str                      # "L1"
    group: str                         # sleeve group slug: lab/<group>/<arm>
    title: str                         # the doc's H1 after "L<N>: "
    doc_path: str
    status: str                        # registered | proposed | backtest_only
    registered_on: str                 # the doc's status date
    arms: Tuple[LabArm, ...]           # () for a backtest-only study
    #: The sleeve d_t is read against: the study's own control arm, a shared control, or another
    #: study's arm (L17 reads against L5's losers).
    primary_control: Optional[str]
    #: The doc's own words for when paper trading starts (None when it gives none).
    paper_condition: Optional[str]
    #: The doc's reason paper needs the operator's OK first, verbatim (None when it does not).
    needs_operator_ok: Optional[str]
    planned_start: Optional[str]       # ISO date
    fidelity_read: Optional[str]       # ISO date (planned; moves per DATES_MOVE_RULE)
    edge_read: Optional[str]           # ISO date
    planned_n: Optional[str]           # the doc's "Planned n" text, verbatim
    #: None: the group starts on ``planned_start`` (moved by ``DATES_MOVE_RULE``).
    #: ``START_AFTER_FREEZE_RULE``: it starts at its first fill after its read
    #: freezes and passes, and its reads move from the registered dates by the
    #: same amount (:func:`reads_from_start`); ``planned_start`` and the read
    #: dates are then None until the start is known.
    start_rule: Optional[str] = None

    def sleeve_ids(self) -> Tuple[str, ...]:
        return tuple(f"{LAB_PREFIX}{self.group}/{a.arm}" for a in self.arms)


@dataclass(frozen=True)
class SharedControl:
    sleeve_id: str
    description: str
    #: Studies whose primary d_t reads against it.
    primary_for: Tuple[str, ...]
    #: Studies that also report against it (secondary / sanity floor / baseline).
    secondary_for: Tuple[str, ...]


# Operator, 2026-11-30: the paper lab starts 2026-12-01 for the groups whose frozen backtest reads
# already passed (L1, L3, L5, L6 and the shared controls). Their fidelity and edge reads move by the
# same 34 calendar days (2027-04-01 -> 2027-02-26, 2028-01-03 -> 2027-11-30).
_PAPER_START = "2026-12-01"
_FIDELITY = "2027-02-26"
_EDGE = "2027-11-30"
# Groups whose reads are not frozen yet (L4 proposed, L7, L8) keep the dates registered on 2026-11-25;
# they move per DATES_MOVE_RULE when their reads freeze.
_REGISTERED_START = "2027-01-04"
_REGISTERED_FIDELITY = "2027-04-01"
_REGISTERED_EDGE = "2028-01-03"
# Operator, 2026-11-30 (later; l3_quality.md and lab_README.md dated notes): L3's fidelity and edge
# reads count from its first paper fill. L3 rebalances quarterly, so its first fill is 2027-01-04
# (signal day 2026-12-31) and its reads are the registered 2027-04-01 and 2028-01-03 again. It is
# still eligible from the lab's paper start (2026-12-01); it simply has no fill before January.
_L3_FIRST_FILL = "2027-01-04"
_L3_FIDELITY = _REGISTERED_FIDELITY
_L3_EDGE = _REGISTERED_EDGE


#: Operator decision 3, 2026-11-30 (L7 and L8; each study file's dated note of that day, later):
#: the group starts paper trading at its first fill after its backtest read freezes and passes,
#: as L1, L3, L5 and L6 did, and its fidelity and edge reads move from the registered
#: 2027-01-04 / 2027-04-01 / 2028-01-03 by the same amount as the actual start.
START_AFTER_FREEZE_RULE = (
    "starts paper trading at its first fill after its backtest read freezes and passes the gate; "
    "its fidelity and edge reads move from the registered dates by the same amount"
)


def reads_from_start(start: date) -> Tuple[str, str]:
    """``(fidelity_read, edge_read)`` for a group whose actual start is
    ``start``: the registered dates moved by ``start - 2027-01-04``
    (``DATES_MOVE_RULE``, applied from the actual start)."""
    off = start - date.fromisoformat(_REGISTERED_START)
    return ((date.fromisoformat(_REGISTERED_FIDELITY) + off).isoformat(),
            (date.fromisoformat(_REGISTERED_EDGE) + off).isoformat())


LAB_STUDIES: Tuple[LabStudy, ...] = (
    LabStudy(
        "L1", "l1_momentum", "risk-managed momentum", "docs/experiments/l1_momentum.md",
        STATUS_REGISTERED, "2026-11-25",
        (LabArm("raw", ROLE_CONTROL), LabArm("managed", ROLE_TREATMENT)),
        "lab/l1_momentum/raw", "if both arms pass the gate", None,
        _PAPER_START, _FIDELITY, _EDGE,
        "the full 2005 to 2026 backtest, and 12 months of paper days",
    ),
    LabStudy(
        # Operator OK of 2026-11-30 (the study file's dated note of that day): built; it paper trades only
        # if both arms pass the gate and the IC gate passes. Its start follows the default dates-move
        # rule (amendment of 2026-11-30, item 2); the reads below move with it, earlier or later.
        "L2", "l2_ml_ranker", "a gradient-boosted ranker on a stacked monthly panel",
        "docs/experiments/l2_ml_ranker.md", STATUS_REGISTERED, "2026-11-25",
        (LabArm("blend", ROLE_CONTROL), LabArm("gbm", ROLE_TREATMENT)),
        "lab/l2_ml_ranker/blend", "only if both arms pass the gate and the IC gate passes", None,
        "2027-02-01", "2027-05-03", "2028-02-01",
        "120 walk-forward months, and 12 months of paper days",
    ),
    LabStudy(
        "L3", "l3_quality", "a sector-neutral quality tilt", "docs/experiments/l3_quality.md",
        STATUS_REGISTERED, "2026-11-25",
        (LabArm("multifactor", ROLE_CONTROL), LabArm("quality", ROLE_TREATMENT)),
        "lab/l3_quality/multifactor", "if both arms pass the gate", None,
        _PAPER_START, _L3_FIDELITY, _L3_EDGE,
        "the 2010 to 2026 backtest, and 12 months of paper days",
    ),
    LabStudy(
        # Registered on the operator's OK of 2026-11-30 (the study file's dated note). Its start is
        # the session after its read freezes (second 2026-11-30 note;
        # lab_eligibility.DAY_AFTER_FREEZE_GROUPS); a December 2026 freeze gives the first fill
        # 2027-01-04 and the registered reads below. A later freeze moves them per DATES_MOVE_RULE
        # (the eligibility record carries the moved dates).
        "L4", "l4_etf_trend", "trend following across asset-class ETFs", "docs/experiments/l4_etf_trend.md",
        STATUS_REGISTERED, "2026-11-30",
        (LabArm("sixty_forty", ROLE_CONTROL), LabArm("trend", ROLE_TREATMENT)),
        "lab/l4_etf_trend/sixty_forty", "if both arms pass the gate", None,
        _REGISTERED_START, _REGISTERED_FIDELITY, _REGISTERED_EDGE,
        "the backtest from the first full month, and 12 months of paper days",
    ),
    LabStudy(
        "L5", "l5_short_term_reversal", "short-term reversal", "docs/experiments/l5_short_term_reversal.md",
        STATUS_REGISTERED, "2026-11-25",
        (LabArm("losers", ROLE_TREATMENT),),
        EQUAL_WEIGHT_SLEEVE_ID, "only if the treatment arm and lab/control/equal_weight both pass the gate", None,
        _PAPER_START, _FIDELITY, _EDGE,
        "the full 2005 to 2026 backtest, and 12 months of paper days",
    ),
    LabStudy(
        "L6", "l6_low_volatility", "low volatility", "docs/experiments/l6_low_volatility.md",
        STATUS_REGISTERED, "2026-11-25",
        (LabArm("low_vol", ROLE_TREATMENT),),
        EQUAL_WEIGHT_SLEEVE_ID, "only if the treatment arm and lab/control/equal_weight both pass the gate", None,
        _PAPER_START, _FIDELITY, _EDGE,
        "the backtest from the first fill after warm-up, and 12 months of paper days",
    ),
    LabStudy(
        "L7", "l7_earnings_drift", "post-earnings-announcement drift", "docs/experiments/l7_earnings_drift.md",
        STATUS_REGISTERED, "2026-11-25",
        (LabArm("all_reporters", ROLE_CONTROL), LabArm("top_surprise", ROLE_TREATMENT)),
        "lab/l7_earnings_drift/all_reporters", "only if both arms pass the gate", None,
        None, None, None,
        "every usable event in the coverage-set window, and 12 months of paper days",
        start_rule=START_AFTER_FREEZE_RULE,
    ),
    LabStudy(
        "L8", "l8_value", "sector-neutral value (earnings yield)", "docs/experiments/l8_value.md",
        STATUS_REGISTERED, "2026-11-25",
        (LabArm("cheap", ROLE_TREATMENT),),
        EQUAL_WEIGHT_SLEEVE_ID, "only if the treatment arm and lab/control/equal_weight both pass the gate", None,
        None, None, None,
        "the 2010 to 2026 backtest, and 12 months of paper days",
        start_rule=START_AFTER_FREEZE_RULE,
    ),
    LabStudy(
        "L9", "l9_random_lottery", "the random-strategy lottery (luck benchmark)",
        "docs/experiments/l9_random_lottery.md", STATUS_BACKTEST_ONLY, "2026-11-25",
        (), None, None, None, None, None, None, None,
    ),
    # Operator, 2026-12-01: "register L10", backtest only. No paper arm or sleeve id
    # unless a dated amendment adds one after a pass.
    LabStudy(
        "L10", "l10_insider", "insider purchase and selling counts (entry tilt and exit flag)",
        "docs/experiments/l10_insider.md", STATUS_BACKTEST_ONLY, "2026-12-01",
        (), None, None, None, None, None, None, None,
    ),
    # Operator, 2026-12-08: draft the top three shortlist groups (wave 2), scoring fixes first.
    # Backtest only, like L10: no paper arm or sleeve id unless a dated amendment adds one after a
    # pass. Their books, runner and scheduler entry are a later PR, after the operator's go-ahead.
    LabStudy(
        "L11", "l11_net_issuance", "net share issuance (sector-neutral)",
        "docs/experiments/l11_net_issuance.md", STATUS_BACKTEST_ONLY, "2026-12-08",
        (), None, None, None, None, None, None, None,
    ),
    LabStudy(
        "L12", "l12_residual_momentum", "residual momentum",
        "docs/experiments/l12_residual_momentum.md", STATUS_BACKTEST_ONLY, "2026-12-08",
        (), None, None, None, None, None, None, None,
    ),
    LabStudy(
        "L13", "l13_announcement_return", "announcement-return drift (L7 replication)",
        "docs/experiments/l13_announcement_return.md", STATUS_BACKTEST_ONLY, "2026-12-08",
        (), None, None, None, None, None, None, None,
    ),
    # Operator, 2026-12-21: wave 3, "All three, corrected". Backtest only, like wave 2: no paper arm
    # or sleeve id unless a dated amendment adds one after a pass. Registered before any code.
    LabStudy(
        "L14", "l14_residual_reversal", "sector-adjusted short-term reversal",
        "docs/experiments/l14_residual_reversal.md", STATUS_BACKTEST_ONLY, "2026-12-21",
        (), None, None, None, None, None, None, None,
    ),
    LabStudy(
        "L15", "l15_earnings_cycle", "the earnings cycle's late phase",
        "docs/experiments/l15_earnings_cycle.md", STATUS_BACKTEST_ONLY, "2026-12-21",
        (), None, None, None, None, None, None, None,
    ),
    LabStudy(
        "L16", "l16_dividend_month", "the dividend month",
        "docs/experiments/l16_dividend_month.md", STATUS_BACKTEST_ONLY, "2026-12-21",
        (), None, None, None, None, None, None, None,
    ),
    # Operator, 2026-12-23: "Build L17 as recommended" (built, one paper arm, p below 0.05 / 3). Its
    # primary control is another group's sleeve, L5's losers: the paper arm needs both arms' gate in
    # L17's own read and an eligible L5 sleeve. Start by the default dates-move rule.
    LabStudy(
        "L17", "l17_low_turnover_reversal", "lower-turnover short-term reversal",
        "docs/experiments/l17_low_turnover_reversal.md", STATUS_REGISTERED, "2026-12-23",
        (LabArm("patient_losers", ROLE_TREATMENT),),
        "lab/l5_short_term_reversal/losers",
        "only if the treatment arm and lab/l5_short_term_reversal/losers both pass the gate", None,
        _REGISTERED_START, _REGISTERED_FIDELITY, _REGISTERED_EDGE,
        "every weekly signal of the 2005 to 2026 backtest, and 12 months of paper days",
    ),
    # Wave 5 (operator, 2026-12-26: "Build all three"). Backtest only, each against its own ranked pool.
    LabStudy(
        "L18", "l18_cash_profitability", "cash profitability",
        "docs/experiments/l18_cash_profitability.md", STATUS_BACKTEST_ONLY, "2026-12-26",
        (), None, None, None, None, None, None, None,
    ),
    LabStudy(
        "L19", "l19_volume_trend", "declining trading volume",
        "docs/experiments/l19_volume_trend.md", STATUS_BACKTEST_ONLY, "2026-12-26",
        (), None, None, None, None, None, None, None,
    ),
    LabStudy(
        "L20", "l20_profitable_low_issuance", "profitable companies that issue few shares",
        "docs/experiments/l20_profitable_low_issuance.md", STATUS_BACKTEST_ONLY, "2026-12-26",
        (), None, None, None, None, None, None, None,
    ),
)

SHARED_CONTROLS: Tuple[SharedControl, ...] = (
    SharedControl(
        EQUAL_WEIGHT_SLEEVE_ID,
        "every universe member, equal weight, monthly",
        primary_for=("L5", "L6", "L8"),
        # Backtest-only studies sit here, not in primary_for, even when their
        # primary d_t reads against this book (L11): primary_for pins the
        # study's ``primary_control``, which a backtest-only study leaves unset.
        secondary_for=("L7", "L9", "L11", "L12", "L13", "L14", "L15", "L16", "L17",
                       "L18", "L19", "L20"),
    ),
    SharedControl(
        RANDOM_CONTROL_SLEEVE_ID,
        "100 random names, monthly: a sanity floor for every stock group, never a primary comparison",
        primary_for=(),
        secondary_for=("L1", "L2", "L3", "L5", "L6", "L7", "L8", "L11", "L12", "L13", "L14", "L15", "L16", "L17",
                       "L18", "L19", "L20"),
    ),
)


@dataclass(frozen=True)
class PlannedSleeve:
    """One possible paper arm: a study arm, or a shared control."""

    sleeve_id: str
    group: str
    arm: str
    role: str
    study_id: Optional[str]            # None for a shared control
    primary_control: Optional[str]     # None when this row is a control
    status: str
    paper_condition: Optional[str]
    needs_operator_ok: Optional[str]
    planned_start: Optional[str]
    fidelity_read: Optional[str]
    edge_read: Optional[str]
    doc_path: str
    used_by: Tuple[str, ...] = ()      # shared controls: the studies that read against it
    start_rule: Optional[str] = None   # LabStudy.start_rule


def planned_sleeves() -> List[PlannedSleeve]:
    """Every arm that could get paper cash (lab_README's cash table): each study
    arm (a backtest-only study has none) and each shared control."""
    out: List[PlannedSleeve] = []
    for st in LAB_STUDIES:
        for a in st.arms:
            sid = f"{LAB_PREFIX}{st.group}/{a.arm}"
            out.append(PlannedSleeve(
                sleeve_id=sid, group=st.group, arm=a.arm, role=a.role, study_id=st.study_id,
                primary_control=None if sid == st.primary_control else st.primary_control,
                status=st.status, paper_condition=st.paper_condition,
                needs_operator_ok=st.needs_operator_ok, planned_start=st.planned_start,
                fidelity_read=st.fidelity_read, edge_read=st.edge_read, doc_path=st.doc_path,
                start_rule=st.start_rule,
            ))
    for c in SHARED_CONTROLS:
        out.append(PlannedSleeve(
            sleeve_id=c.sleeve_id, group=CONTROL_GROUP, arm=c.sleeve_id.rsplit("/", 1)[-1],
            role=ROLE_CONTROL, study_id=None, primary_control=None, status=STATUS_REGISTERED,
            paper_condition=None, needs_operator_ok=None, planned_start=_PAPER_START,
            fidelity_read=None, edge_read=None, doc_path=LAB_README,
            used_by=tuple(sorted(set(c.primary_for) | set(c.secondary_for))),
        ))
    return out


def planned_sleeve_dicts() -> List[dict]:
    """:func:`planned_sleeves` as plain dicts (for read helpers that keep to the
    pilots dependency-light allowlist)."""
    return [asdict(p) for p in planned_sleeves()]


#: Groups whose live target is never a degraded book (L4 decision 5, docs/experiments/l4_etf_trend.md):
#: its ten ETFs carry the book (BIL alone can be up to 100%), so a plan that drops an unquoted name and
#: grosses the rest up is a different, levered strategy. The sleeve runner writes no plan for such a
#: group while any target name has no live quote, and looks again at the next cycle.
COMPLETE_BOOK_GROUPS = frozenset({"l4_etf_trend"})


def requires_complete_book(sleeve_id: str) -> bool:
    """True when ``sleeve_id`` (``lab/<group>/<arm>``) belongs to a group in :data:`COMPLETE_BOOK_GROUPS`."""
    parts = str(sleeve_id).split("/")
    return len(parts) == 3 and parts[1] in COMPLETE_BOOK_GROUPS


def study_for_sleeve(sleeve_id: str) -> Optional[LabStudy]:
    """The study whose arm ``sleeve_id`` is, or None (a shared control or unknown id)."""
    sid = (sleeve_id or "").strip().lower()
    for st in LAB_STUDIES:
        if sid in st.sleeve_ids():
            return st
    return None


def next_read(planned: PlannedSleeve, today: date) -> Optional[Tuple[str, str]]:
    """``(iso_date, "fidelity read" | "edge read")`` for the first planned read on
    or after ``today``, or None (no read planned, or both passed)."""
    for kind, d in (("fidelity read", planned.fidelity_read), ("edge read", planned.edge_read)):
        if d and date.fromisoformat(d) >= today:
            return d, kind
    return None
