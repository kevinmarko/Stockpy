"""Rule-arm paper sleeves (S3 Stage 2): entry-study arms, on the paper ledger.

Design: ``.claude/rule_arm_sleeves_implementation_plan.md`` ("Runner") and the
lead's wave-1 decisions. Each arm of every active ENTRY study
(``execution/rule_studies.py``, ``kind="entry"``), arm A included, is its own
long-only sleeve in the main FMP paper account: ``strategy_id`` =
``rule_arm_id(study, arm)`` (``"rulearm/<study>/<arm>"``) and every order
carries ``experiment_arm = "<study>:<arm>"``. The zero-capital shadow
(``execution/rule_shadow.py``) keeps running beside it; the sleeves add real
fills, cash limits and costs. The A sleeve buys what live main_pipeline buys,
on the same $ base as the other arms, so ``return(X) - return(A)`` is a
like-for-like difference.

Sizing-only arms get no sleeve
    An arm whose entry profile differs from the control's ONLY in
    ``regime_size_floor`` (S3's D and E) trades the same names as A at a
    scaled size: its fills add no information, and a fixed sleeve cannot
    hold 2-4x weights. Such an arm opens nothing and is reported as
    ``sleeve: "not_run_sizing_only"`` (:func:`sizing_only_arms`). Its held
    positions, if any, still exit.

Exits (first, every cycle, also while the study is paused or
``RULE_ARM_SLEEVES_ENABLED`` is off, and when the account read fails)
    For each held position of ANY rule-arm sleeve, on its symbol's row in
    ``rows_by_symbol`` (the caller lets an exit-signal row win):

    0. a registered voided entry
       (:data:`execution.rule_arm_voids.VOIDED_SLEEVE_ENTRIES`: study, arm,
       symbol and the ET session of the position's ``entry_ts``, entered
       before the registry's cutoff, so a later re-buy never matches) sells
       the whole position whatever its P&L, close reason
       :data:`execution.rule_arm_voids.VOIDED_CLOSE_REASON`
       (``voided_pre_fix_seed``); every entry of a re-based study made before
       its ``rebased_at`` (:func:`execution.rule_arm_voids.is_rebase_voided`) is sold the same
       way, close reason ``voided_rebase`` (S3 amendment 8). An unreadable entry time voids nothing that
       cycle; a voided position with no row is held (WARNING) until a row
       exists; a failed void check falls through to 1. and 2.;
    1. an ``Action Signal`` in :data:`execution.rule_shadow.EXIT_SIGNALS` sells
       the whole position, close reason ``signal_<signal>`` (the
       ``execution/trade_context.py`` strings main_pipeline records);
    2. otherwise ``paper_entry_rules.evaluate_atr_stop`` at the arm's multiple
       (``study.arms[arm]``), anchored on the position's own
       ``avg_entry_price`` and its entry-snapshot ATR (the current row ATR when
       the snapshot has none), exactly as live ``evaluate_atr_stops``; a hit
       sells all, close reason ``stop_atr``. A sleeve of an unregistered study
       has no known multiple: signal exits only.

    The row ``Price`` is the stop and exit decision price, as live. No row ->
    the position is held and counted in ``holds``; a missing row never sells
    and never guesses a price (CONSTRAINT #4). Distinct ET sessions without a
    row are kept per (strategy id, symbol) in
    ``OUTPUT_DIR/rule_arm_sleeves/no_row_sessions.json``; after
    :data:`ROW_LOST_AFTER_SESSIONS` the position is reported ``row_lost``
    (still held) with a WARNING. The entry clears when the row returns or
    the position closes. The file is written right after the exit decisions
    (before any order), so a cycle that times out later keeps it.

Entries (only while ``pause_reason(study)`` is None and the study's shadow
read is not frozen: once it is frozen, its sleeves open no new entries and only
manage their open positions to exit, ``ENTRY_READ_FROZEN``; operator answer 4,
2026-11-27, ``.claude/study_automation_d1_implementation_plan.md``)
    From the cycle's main_pipeline BUY candidates (``entry_candidates``, the
    entry-decision recorder's rows), only when their ``decided_at`` is in this
    ET session and on/after the study start (as in ``rule_shadow``).
    Decisions come from the shadow's planner,
    ``entry_rule_arms.plan_entry_arm_legs``, on each arm's real state, seeded
    with main_pipeline's book as the shadow seeds its arms
    (``rule_shadow._pre_study_open_symbols``): arm A gets the whole book, so
    it mirrors live; every other arm X gets the part of it the study does not
    already represent FOR X through its control arm. Represented for X (the
    report's ``represented_by_arm[X]``) = sleeve A's longs at the start of
    the cycle and its BUYs this ET session (all of a study's sleeves are
    evaluated in the cycles A mirrors live in), plus the symbols with a SHADOW
    control-arm leg open at the start of the cycle whose decision X's entries
    evaluated. A leg is open at the start of the cycle when it was opened
    before the cycle's start and is still open or was closed / row-lost at or
    after it; the cycle's start is ``min(now, decided)``, at or before the
    shadow's own clock stamps for this cycle (``_shadow_cycle_start``). The
    shadow legs are zero-capital and exit on live's anchors, so they cover a
    live entry A failed to fill (capacity, its own quote, qty rounding, the
    deadline) or has since sold on its own stop while live holds it. But the
    shadow also opens control legs in cycles the sleeves never evaluated (a
    closing-bell straddle where the wall clock says closed,
    ``RULE_ARM_SLEEVES_ENABLED`` off, an unreadable account, a timeout or
    crash before entries), so a leg counts for X only when X has a
    ``cycle_ran`` row with ``entry_reason`` None for that leg's decision: the
    leg's ``source_entry_ts`` is the cycle's ``decided_at``, matched against
    the row's ``decided_at`` (or, for rows written before that field, its
    ``cycle_id``, which is the decision time's ISO string). Otherwise X never
    saw the entry and it stays exogenous for X. ``control_mirrored`` is the
    union before that per-arm match:

    * open symbols = the sleeve's own longs plus, as
      ``pre_study_open_symbols`` in its sector cap, main_pipeline's symbols
      held at the START of the cycle (``entry_candidates["open_at_start"]``;
      without it, main_pipeline's open positions entered before the
      decision) -- all of them for arm A; for every other arm all but the
      names represented for it that main_pipeline entered on/after the study
      start. A name entered before the start, or with an unresolvable entry
      time, is always counted (classified by entry time as the shadow does).
      A represented name is never counted again in another arm: that arm
      holds its own copy or deliberately refused it (e.g. C's run-up cap), and
      a refused name must not use C's caps. The planner's union counts a name
      the sleeve also holds once;
    * the daily cap counts the sleeve's own BUYs filled this ET session plus
      main_pipeline's BUYs filled earlier this session
      (``exogenous_entries_today``; the planner drops those the sleeve
      holds or took): all of them for arm A, for every other arm only those
      not represented for it. Unlike the shadow (which counts only the
      still-open ones), a name live bought and sold earlier the same session
      still counts: live's own daily cap counts every BUY filled this session,
      sold or not, so an entry the arm never saw used one of live's slots that
      day and uses one of the arm's;
    * unknown inputs fail closed: main_pipeline's book (or today's BUYs)
      unreadable -> an arm whose sector (daily) cap is on opens nothing; the
      represented set unknown (a control position with a non-finite qty, A's
      BUYs today, the shadow ledger or, when the shadow has an open control
      leg, the capacity log unreadable) -> every non-control arm with a
      sector or daily cap opens nothing;
    * known gap (disclosed, not fixed): only per-order drops. A non-control
      arm whose entries evaluated a decision but dropped a represented name
      for a reason that is not one of its rules (sleeve cash, the gross cap,
      the cash reserve, an unmeasured quote, qty rounding to 0, a deferral, an
      order error) neither holds it nor counts it, so that arm can undercount
      the name's sector (and its day) and enter a name live's caps would have
      refused. The read's capacity-bound guard (an arm whose capacity skips
      exceed its share of attempted entries) covers the cash and gross-cap
      part; quote, rounding, deferral and order-error drops are not covered;
    * sector of a held name: its row, else the sector the sleeve recorded at
      entry, else ``UNKNOWN`` (as the live budget);
    * the sleeve's own stop cooldown (its ``stop_atr`` closes within
      ``PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS``).

    Cap slots are spent only on ACCEPTED orders, as live spends them at
    submission: a leg dropped for an unmeasured quote, capacity or a broker /
    risk-gate reject is excluded and the arm is re-planned, so the next
    candidate can take the slot. Cycle-wide blocks (``kill_switch_active``,
    broker failures, account-level risk checks) apply unchanged.

    qty = ``RULE_ARM_SLEEVE_WEIGHT_SCALE`` x arm weight x ``RULE_ARM_SLEEVE_CASH``
    (a fixed base, so the same decision is the same size in every sleeve) /
    the broker's LIVE quote (memoised per symbol per cycle), 6 dp. Sleeve
    equity (``RULE_ARM_SLEEVE_CASH`` + realized + unrealized P&L - the open
    positions' entry fees) caps the sleeve's gross and must be measured. An unmeasured quote, weight or sleeve equity, or an
    estimated position mark, opens nothing (counted).

Capacity (flagged, never hidden)
    * each sleeve's gross stays within its own sleeve equity (its own budget);
    * all rule-arm sleeves together stay within
      ``RULE_ARM_MAX_ACCOUNT_FRACTION`` x account equity (a backstop);
    * a buy needs the account cash beyond the forward-test sleeves' short
      reserve (plus a 5% cushion), and must leave at least
      :data:`MAIN_PIPELINE_CASH_RESERVE_FRACTION` of account equity in cash
      for main_pipeline.

    Freed cash is credited only from FILLED sells, less the same cushion. The
    sleeves are processed in an order rotated by the ET session date, so no
    arm is always first to the account's cash. Every capacity skip is counted
    per sleeve. ``OUTPUT_DIR/rule_arm_sleeves/capacity_skips.jsonl`` gets, on
    every persisted cycle (behind ``may_persist``, never on a dry run, in a
    ``finally`` so a cut-short entry loop still flushes), one
    ``reason: "cycle_ran"`` row (``count`` 0) per run sleeve whose entry phase
    was evaluated, with ``attempted`` = the entry orders the planner wanted
    for it that cycle (accepted or skipped), its study's ``entry_reason``
    (None, or why there was nothing to evaluate) and the candidates'
    ``decided_at`` (the seeding's evaluated-cycle match), plus one row per capacity
    reason with a non-zero count. The read uses them for the capacity-skip
    share and the runner's coverage of each read session. The file is
    rewritten atomically (existing text + new lines -> temp -> ``os.replace``).

Gates and clocks
    ``RULE_ARM_SLEEVES_ENABLED`` off -> exits only (``reason``
    ``disabled_exits_only``; nothing opens, no cycle_ran row). ``ADVISORY_ONLY`` off,
    ``resolve_broker_backend()`` (None when going live: nothing is placed),
    a paper session (regular, or the pre/post extended sessions:
    ``shared.market_hours.paper_session``) by the caller's clock AND the SAME
    session by the real wall clock at the start and before every order
    (closed or a different session -> the rest are skipped as
    ``market_closed``). In pre/post every order is a LIMIT with ``session``
    set, priced off the shared ``quote_book`` (BUYs sized at the ask, exits
    and ATR stops evaluated and priced at the bid; a name with no usable
    quote is held / dropped with the book's reason). ``now``
    only sets the session date and the candidate-freshness gate; the risk
    gate's timestamp is the real time. Per order: OrderManager + kill switch
    + PreTradeRiskGate, skipping the regime vetoes exactly as main_pipeline's
    paper path does under ``PAPER_PIPELINE_SKIP_REGIME_GATES``
    (:func:`regime_risk_skip`). ``may_persist`` (the step's
    ``should_persist``) is re-checked before every order and file write; past
    ``deadline_s`` the rest are not sent this cycle (``deferred``, counted),
    and the order-rate wait is itself bounded by what is left of the deadline.
    An unreadable account (or forward-test short reserve) blocks entries only
    (``account_unavailable``); exits still run. Unreadable open positions ->
    nothing runs (``failed``).
    Client order ids come from ``make_client_order_id`` inside OrderManager;
    a re-run of a cycle finds its names already open and sends nothing. One
    failing order never stops the others (CONSTRAINT #6); an active kill
    switch stops them all.

Isolation from main_pipeline
    ``is_paper_sleeve_strategy`` covers ``rulearm/``: never bridged into
    ``transactions_store`` (Kelly), never counted toward the feature freeze,
    never part of main_pipeline's open symbols or risk context.

:func:`run_rule_arm_sleeves` never raises.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import tempfile
import time as _time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from execution.forward_test_sleeves import (
    SHORT_COLLATERAL_CUSHION,
    SLEEVE_SKIPPED_RISK_CHECKS,
    _json_num,
    _qty,
    sleeve_equity,
    sleeve_short_reserve,
)
from execution.rule_arm_ids import experiment_arm_tag, parse_rule_arm_id, rule_arm_id
# Lives in execution.rule_studies (light: the Experiments read helper needs it
# without this module's pandas import); re-exported here for every caller.
from execution.rule_studies import sizing_only_arms  # noqa: F401
from settings import settings

logger = logging.getLogger("RuleArmSleeves")

#: Share of PIPELINE_STEP_TIMEOUT_SECONDS the order loop may use by default.
_DEADLINE_FRACTION = 0.8

#: A sleeve buy may never leave account cash below this share of account
#: equity: main_pipeline's next cycle needs cash to act on its own BUYs, and
#: it trades earlier in each cycle only within one cycle.
MAIN_PIPELINE_CASH_RESERVE_FRACTION = 0.10

#: Distinct ET sessions without a row after which a held position is
#: reported ``row_lost`` (still held; the shadow uses the same count).
ROW_LOST_AFTER_SESSIONS = 3

STATE_DIRNAME = "rule_arm_sleeves"
CAPACITY_FILENAME = "capacity_skips.jsonl"
NO_ROW_FILENAME = "no_row_sessions.json"

STOP_ATR_CLOSE_REASON = "stop_atr"
SIZING_SOURCE = "rule_arm"
PIPELINE_STRATEGY_ID = "main_pipeline"

SLEEVE_RUN = "run"
SLEEVE_NOT_RUN_SIZING_ONLY = "not_run_sizing_only"
SLEEVE_EXITS_ONLY = "exits_only"

# Entry-gate reasons (per study; stable strings for the report and tests).
ENTRY_NO_CANDIDATES = "no_candidates"
ENTRY_CANDIDATES_MALFORMED = "candidates_malformed"
ENTRY_STALE = "late_open"
ENTRY_BEFORE_START = "before_study_start"
ENTRY_PAUSED = "paused"
ENTRY_PLAN_ERROR = "plan_error"
#: The study's shadow read is frozen (operator answer 4, 2026-11-27): its
#: sleeves open no new entries and only manage their open positions to exit.
ENTRY_READ_FROZEN = "read_frozen"

# Per-sleeve skip reasons added on top of the planner's.
SKIP_QUOTE_UNMEASURED = "quote_unmeasured"
SKIP_WEIGHT_UNMEASURED = "weight_unmeasured"
SKIP_EQUITY_UNMEASURED = "sleeve_equity_unmeasured"
SKIP_SCALE_UNMEASURED = "weight_scale_unmeasured"
SKIP_MARK_ESTIMATED = "position_mark_estimated"
SKIP_QTY_ZERO = "qty_rounds_to_zero"
SKIP_ORDER_ERROR = "order_error"
SKIP_ABANDONED = "cycle_abandoned"
SKIP_KILL_SWITCH = "kill_switch_active"
SKIP_MARKET_CLOSED = "market_closed"
SKIP_DEFERRED = "deferred"
#: A candidate the sleeve still holds from before its study's start (an
#: earlier arm's position whose void sell has not filled yet): buying would
#: average into that position and keep its pre-start entry time, so the new
#: buy would be voided with it. Dropped (the next candidate takes the slot).
SKIP_PRE_START_HELD = "pre_start_position_held"
# Capacity skips (also written to capacity_skips.jsonl).
SKIP_SLEEVE_CASH = "sleeve_cash_exhausted"
SKIP_ACCOUNT_CASH = "account_cash_insufficient"
SKIP_GROSS_CAP = "gross_cap"
SKIP_MAIN_CASH_RESERVE = "main_cash_reserve"
SKIP_GROSS_UNKNOWN = "gross_or_equity_unknown"
CAPACITY_REASONS = frozenset({SKIP_SLEEVE_CASH, SKIP_ACCOUNT_CASH, SKIP_GROSS_CAP,
                              SKIP_MAIN_CASH_RESERVE})

HOLD_NO_ROW = "no_row"
HOLD_NOT_TRIGGERED = "not_triggered"
HOLD_STOP_UNKNOWN_STUDY = "stop_unavailable_unknown_study"

_OK_STATUSES = frozenset({"accepted", "filled", "partially_filled", "pending"})

# Capacity-log row written once per persisted cycle for every run sleeve whose
# entry phase was evaluated (``count`` 0, ``attempted`` = the entry orders the
# planner wanted for it that cycle, accepted or skipped). The read's
# denominator for the capacity-skip share and its coverage check.
CYCLE_RAN_REASON = "cycle_ran"
ENTRY_DISABLED = "disabled_exits_only"
ENTRY_ACCOUNT_UNAVAILABLE = "account_unavailable"
_DEFERRED_MSG = "step deadline: not sent this cycle"


class _Deferred(Exception):
    """An order not sent because the step deadline ran out first."""


class _Abandoned(Exception):
    """An order not sent because the cycle was abandoned while it waited."""


# ---------------------------------------------------------------------------
# Clocks (module level so tests can pin them)
# ---------------------------------------------------------------------------

def _wall_now() -> datetime:
    """The real time (UTC). The caller's ``now`` may be minutes old."""
    return datetime.now(timezone.utc)


def _market_open_now(at: datetime) -> bool:
    """Holiday- and early-close-aware regular-hours check at ``at``."""
    from shared.market_hours import is_us_market_open_now

    return bool(is_us_market_open_now(at))


def _paper_session_now(at: datetime) -> Optional[str]:
    """The paper session ("regular" / "pre" / "post" / None) at ``at``, with
    :func:`_market_open_now` as the regular-hours reading."""
    from execution.extended_quotes import paper_session_or_regular

    # A clock failure falls back to the regular reading (open -> regular, else closed).
    return paper_session_or_regular(at, _market_open_now, label="rule-arm sleeves")


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _json_safe(obj: Any) -> Any:
    """NaN/inf -> None, datetimes -> ISO, containers recursed, unknown -> str."""
    if obj is None or isinstance(obj, (str, bool, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, Mapping):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        items = sorted(obj, key=str) if isinstance(obj, (set, frozenset)) else obj
        return [_json_safe(v) for v in items]
    if hasattr(obj, "item"):
        try:
            return _json_safe(obj.item())
        except Exception:  # noqa: BLE001
            pass
    if hasattr(obj, "isoformat"):
        try:
            return obj.isoformat()
        except Exception:  # noqa: BLE001
            pass
    return str(obj)


@dataclass
class RuleArmSleeveReport:
    """One cycle of the rule-arm sleeves. ``to_dict()`` is JSON-safe.

    ``studies``: ``{study_id: {"paused", "entry_reason", "candidates",
    "decided_at", "cycle_block", "entry_count_unavailable",
    "sizing_only_arms", "main_open_source", "control_mirrored",
    "represented_by_arm"}}`` -- ``entry_reason`` None means the arms
    evaluated the candidates; ``control_mirrored`` is the sorted symbols the
    control arm may represent at the start of the cycle (sleeve A's longs
    and BUYs today, the shadow's open control legs; None when unknown or not
    evaluated); ``represented_by_arm`` is ``{arm: sorted symbols | None}``
    for each non-control arm, after the evaluated-cycle match.
    ``sleeves``: one row per sleeve: ``strategy_id``, ``study``, ``arm``,
    ``experiment_arm``, ``sleeve`` (``run`` / ``not_run_sizing_only`` /
    ``exits_only``), ``entries_allowed``, ``sleeve_equity``, ``realized_pnl``,
    ``unrealized_pnl``, ``open_entry_fees`` (equity/unrealized None when a
    mark is estimated), ``gross``, ``held``, ``exits`` (symbol, close_reason,
    detail), ``orders`` (symbol, side, qty, status, error, plus close_reason
    or weight/quote), ``skips`` (``{reason: count}``: why a candidate opened
    nothing), ``capacity_skips`` (the capacity subset), ``holds`` (``{reason:
    count}``: why a held position did not exit), ``held_no_row`` and
    ``row_lost``. ``deferred``: orders not sent this cycle because the
    deadline passed (not retried: the next cycle decides afresh)."""

    ran: bool
    reason: Optional[str]
    generated_at: str
    session_date: Optional[str] = None
    wall_clock_at_start: Optional[str] = None
    skipped_risk_checks: List[str] = field(default_factory=list)
    deferred: int = 0
    weight_scale: Optional[float] = None
    main_cash_reserve_fraction: float = MAIN_PIPELINE_CASH_RESERVE_FRACTION
    #: The sleeves' processing order this session (rotated by date).
    processing_order: List[str] = field(default_factory=list)
    #: Combined |market value| of all rule-arm sleeves at cycle start, the
    #: backstop cap (fraction x account equity) and the account equity.
    gross: Optional[float] = None
    gross_cap: Optional[float] = None
    account_equity: Optional[float] = None
    studies: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    sleeves: List[Dict[str, Any]] = field(default_factory=list)
    #: Paper session the orders were for: "regular" / "pre" / "post".
    paper_session: Optional[str] = None
    #: execution/sleeve_ledgers.py mode ("main" before the paper-sleeves
    #: switch, "routed", "entries_blocked") and the ledger entries go to
    #: (None when entries are blocked).
    ledger_mode: Optional[str] = None
    ledger: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return _json_safe(asdict(self))


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _positive_finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if (math.isfinite(f) and f > 0) else None


def _float_or_nan(value: Any) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return float("nan")
    return f


def _utc(dt: Any) -> Optional[datetime]:
    if dt is None:
        return None
    # pd.NaT subclasses datetime, so it would skip the pd.isna branch below and
    # come back as NaT (recorded as a real decision time). NaT is the one
    # datetime unequal to itself: treat it as unknown.
    if isinstance(dt, datetime) and dt != dt:
        return None
    if not isinstance(dt, datetime):
        try:
            import pandas as pd

            ts = pd.Timestamp(dt)
            if pd.isna(ts):
                return None
            dt = ts.to_pydatetime()
        except Exception:  # noqa: BLE001
            return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _upper_rows(rows: Optional[Mapping[str, Any]]) -> Dict[str, Mapping[str, Any]]:
    out: Dict[str, Mapping[str, Any]] = {}
    for sym, row in (rows or {}).items():
        key = str(sym or "").strip().upper()
        if key and isinstance(row, Mapping):
            out.setdefault(key, row)
    return out


def entry_studies(studies: Optional[Sequence[Any]] = None) -> List[Any]:
    """The active entry studies (``kind == "entry"``)."""
    from execution.rule_studies import KIND_ENTRY, active_studies

    src = active_studies() if studies is None else studies
    return [s for s in src if getattr(s, "kind", None) == KIND_ENTRY]


def _read_frozen_ids(studies: Sequence[Any]) -> Set[str]:
    """Ids of the studies whose shadow read is frozen and usable
    (``rule_study_queue.read_is_frozen``). A failed check counts as not frozen
    (entries continue, as before this rule)."""
    out: Set[str] = set()
    try:
        from execution.rule_study_queue import read_is_frozen  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        logger.warning("rule-arm sleeves: frozen-read check unavailable (%s)", exc)
        return out
    for st in studies:
        try:
            if read_is_frozen(st):
                out.add(st.study_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("rule-arm sleeves %s: frozen-read check failed (%s)",
                           getattr(st, "study_id", "?"), exc)
    return out


def regime_risk_skip(macro_dto: Any) -> frozenset:
    """The risk checks a sleeve order skips: main_pipeline's paper rule
    (``main_orchestrator._paper_regime_skip``), which arm A mirrors. Off ->
    none. On -> ``hmm_regime`` and ``macro_kill_switch``, except that the
    macro check stays when the macro data is unavailable (a missing-data
    fail-closed, not a regime veto)."""
    if not bool(getattr(settings, "PAPER_PIPELINE_SKIP_REGIME_GATES", True)):
        return frozenset()
    try:
        unavailable = getattr(macro_dto, "data_unavailable", False) is True
    except Exception:  # noqa: BLE001 -- unreadable: treat as unavailable (fail closed)
        unavailable = True
    if unavailable:
        return frozenset(SLEEVE_SKIPPED_RISK_CHECKS - {"macro_kill_switch"})
    return frozenset(SLEEVE_SKIPPED_RISK_CHECKS)


def rotated(ids: Sequence[str], session_date: Any) -> List[str]:
    """``ids`` (sorted) rotated by the session date's ordinal: deterministic
    for a session, a different sleeve first on consecutive sessions."""
    order = sorted(ids)
    if not order:
        return order
    k = int(session_date.toordinal()) % len(order)
    return order[k:] + order[:k]


def _cooldown_since(now: datetime) -> Optional[datetime]:
    """Start (naive UTC) of the stop re-entry cooldown window, or None when
    the live cooldown is off: exactly the shadow's window
    (``rule_shadow._stop_cooldown_since`` on the live settings), so a sleeve
    and its shadow arm cool the same names. Off when
    ``PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS`` is 0 (the default since
    2026-11-25) or missing, or the ATR stop is off; an unreadable setting
    fails closed to the 5-day window, as the shadow's does."""
    from execution.rule_shadow import _stop_cooldown_since

    return _stop_cooldown_since(now, settings)


def _one_arm_study(study: Any, arm: str) -> Any:
    """``study`` narrowed to one arm, for re-planning one sleeve (the planner
    reads ``study_id``, ``arm_ids``, ``entry_profiles``, ``arms``,
    ``control_arm``). It plans only ``arm`` but keeps the REAL control arm
    and its profile: the planner walks a capped arm's candidates in live's
    capped (Kelly) order exactly when the control is uncapped, as the shadow
    does (S3 amendment 8), so a sleeve B/G enters the same names in the same
    order as its shadow arm."""
    ctrl = study.control_arm
    return SimpleNamespace(study_id=study.study_id, arm_ids=(arm,),
                           entry_profiles={arm: study.entry_profiles[arm],
                                           ctrl: study.entry_profiles[ctrl]},
                           arms={arm: study.arms[arm]}, control_arm=ctrl)


def _gate_reason(res: Any) -> str:
    """``risk_gate:<check>`` for a pre-trade block, else ``rejected:<status>``
    (main_orchestrator's strings)."""
    msg = str(getattr(res, "error_message", "") or "")
    if msg.startswith("PRE-TRADE GATE [") and "]" in msg:
        return "risk_gate:" + msg[len("PRE-TRADE GATE ["):msg.index("]")]
    status = getattr(getattr(res, "status", None), "value", None) or str(getattr(res, "status", "unknown"))
    return f"rejected:{status}"


@dataclass
class _Sleeve:
    strategy_id: str
    study: Any
    arm: str
    multiple: Optional[float]
    mode: str = SLEEVE_RUN
    positions: List[Any] = field(default_factory=list)
    entries_allowed: bool = False
    realized: float = 0.0
    #: Paper dividend income (corporate actions): in equity, reported apart.
    income: float = 0.0
    unrealized: float = 0.0
    fees: float = 0.0
    equity: float = float("nan")
    gross: float = 0.0
    #: Gross of the positions entered at or after the study start (the
    #: sleeve's budget is its study equity less this).
    study_gross: float = 0.0
    #: Symbols held from before the study's start instant (an earlier arm's
    #: entries, S3 amendment 8): not the arm's state, equity or budget.
    pre_start: Set[str] = field(default_factory=set)
    mark_estimated: bool = False
    held_no_row: List[str] = field(default_factory=list)
    row_lost: List[str] = field(default_factory=list)
    exits: List[Dict[str, Any]] = field(default_factory=list)
    skips: Dict[str, int] = field(default_factory=dict)
    holds: Dict[str, int] = field(default_factory=dict)
    orders: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def study_id(self) -> str:
        return str(getattr(self.study, "study_id", None) or parse_rule_arm_id(self.strategy_id)[0])

    @property
    def experiment_arm(self) -> str:
        return experiment_arm_tag(self.study_id, self.arm)

    def skip(self, reason: str, n: int = 1) -> None:
        if n:
            self.skips[reason] = self.skips.get(reason, 0) + int(n)

    def hold(self, reason: str) -> None:
        self.holds[reason] = self.holds.get(reason, 0) + 1

    def held_longs(self) -> List[Any]:
        out = []
        for p in self.positions:
            q = _float_or_nan(getattr(p, "qty", None))
            if math.isfinite(q) and q > 0:
                out.append(p)
        return out


# ---------------------------------------------------------------------------
# Store reads (one thread hop per cycle) and the two state files
# ---------------------------------------------------------------------------

def _state_dir(output_dir: Optional[Path]) -> Path:
    base = Path(output_dir) if output_dir is not None else Path(getattr(settings, "OUTPUT_DIR", "output"))
    return base / STATE_DIRNAME


def _read_no_row_state(path: Path) -> Dict[str, Dict[str, List[str]]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001 -- corrupt: start counting afresh
        logger.warning("rule-arm sleeves: %s unreadable (%s); no-row counts restart", path, exc)
        return {}
    out: Dict[str, Dict[str, List[str]]] = {}
    if isinstance(raw, Mapping):
        for sid, syms in raw.items():
            if isinstance(syms, Mapping):
                out[str(sid)] = {str(s).upper(): sorted({str(d) for d in (v or [])})
                                 for s, v in syms.items() if isinstance(v, (list, tuple))}
    return out


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".ras_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True, allow_nan=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _live_paper_floor(ctrl: Any) -> Optional[float]:
    """The live paper regime floor (``rule_studies.paper_regime_floor``); the
    control arm's registered floor when it cannot be read. Entries run only
    while the study is unpaused, when the two are equal."""
    from execution.rule_studies import paper_regime_floor

    v = paper_regime_floor()
    if v is not None:
        return v
    return float(ctrl.regime_size_floor) if ctrl is not None else None


def _append_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    """Append ``rows`` (one JSON object per line) atomically: the existing
    text plus the new lines go to a temp file in the same directory that
    replaces ``path`` (``os.replace``), so a reader never sees a torn line.
    An existing last line without its newline (a torn write from before this
    was atomic) is kept as it is, on its own line: the read then reports the
    log malformed (capacity unknown) instead of merging it into a new row."""
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        old = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        old = ""
    if old and not old.endswith("\n"):
        old += "\n"
    text = old + "".join(json.dumps(_json_safe(r), sort_keys=True, allow_nan=False) + "\n" for r in rows)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".ras_", suffix=".jsonl")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _realized_since(store: Any, sids: Sequence[str], since: datetime) -> Dict[str, Dict[str, Any]]:
    """``{strategy_id: {"realized_pnl": sum}}`` over the closed trades ENTERED
    at or after ``since`` (or with no entry time: counted, the old
    behaviour), one grouped query. Raises on a database error."""
    from data.paper_account_store import PaperClosedTrade, session_scope
    from sqlalchemy import func, or_

    ids = [str(x) for x in sids]
    if not ids:
        return {}
    naive = since.astimezone(timezone.utc).replace(tzinfo=None)
    with session_scope(store.Session) as s:
        rows = (s.query(PaperClosedTrade.strategy_id, func.sum(PaperClosedTrade.realized_pnl))
                .filter(PaperClosedTrade.strategy_id.in_(ids),
                        or_(PaperClosedTrade.entry_ts.is_(None), PaperClosedTrade.entry_ts >= naive))
                .group_by(PaperClosedTrade.strategy_id)
                .all())
    return {str(sid): {"realized_pnl": float(pnl or 0.0)} for sid, pnl in rows if sid}


def _income_by_sid(store: Any, ids: Sequence[str],
                   since_by_sid: Mapping[str, Optional[datetime]]) -> Dict[str, float]:
    """Paper dividend income per sleeve (corporate-actions ledger), kept apart
    from realized trade P&L. A re-based sleeve counts only ex-dates on/after
    its start (ET date). {} when the store has no such read."""
    fn = getattr(store, "corporate_action_income_by_strategy", None)
    if not callable(fn):
        return {}
    from zoneinfo import ZoneInfo

    out: Dict[str, float] = {}
    plain = [x for x in ids if since_by_sid.get(x) is None]
    if plain:
        out.update(fn(plain) or {})
    groups: Dict[str, List[str]] = {}
    for x in ids:
        since = since_by_sid.get(x)
        if since is not None:
            groups.setdefault(since.astimezone(ZoneInfo("America/New_York")).date().isoformat(),
                              []).append(x)
    for since_et, members in groups.items():
        out.update(fn(members, since_ex_date=since_et) or {})
    return {str(k): float(v) for k, v in out.items()}


def _read_cycle_state(store: Any, sids: Sequence[str], held_sids: Sequence[str],
                      day_start: datetime, day_end: datetime,
                      cooldown_since: Optional[datetime], no_row_path: Path,
                      since_by_sid: Optional[Mapping[str, Optional[datetime]]] = None) -> Dict[str, Any]:
    """Every store read the cycle needs, in one thread hop, batched across
    sleeves where the store allows. A failed read is None for what it
    covers (the caller fails closed), never 0.

    ``since_by_sid``: each sleeve's study start instant (:func:`_sleeve_start`).
    A sleeve with one gets the realized P&L of only the trades entered at or
    after it (``stats``): an earlier arm's P&L (before a re-base) is not the
    re-based arm's equity. One grouped query per distinct instant."""
    out: Dict[str, Any] = {"stats": None, "buys_today": None, "cooldown": None,
                           "entry_fees": None, "fees_by_pos": None, "indicators": {},
                           "main_open_ts": None, "sleeve_open_ts": None, "no_row": {}}
    from data.paper_account_store import PaperClosedTrade, PaperOrder, PaperPosition, session_scope
    from sqlalchemy import func
    from sqlalchemy.orm import undefer

    ids = list(sids)
    try:
        since_by_sid = dict(since_by_sid or {})
        plain = [x for x in ids if since_by_sid.get(x) is None]
        stats = (store.closed_trade_stats_by_strategy(plain) or {}) if plain else {}
        groups: Dict[datetime, List[str]] = {}
        for x in ids:
            if since_by_sid.get(x) is not None:
                groups.setdefault(since_by_sid[x], []).append(x)
        for since, members in groups.items():
            stats.update(_realized_since(store, members, since))
        out["stats"] = stats
    except Exception as exc:  # noqa: BLE001 -- realized P&L unknown: no new entries
        logger.warning("rule-arm sleeves: closed-trade stats unreadable (%s)", exc)
    try:
        out["income"] = _income_by_sid(store, ids, dict(since_by_sid or {}))
    except Exception as exc:  # noqa: BLE001 -- income unknown: equity on trades only, as before the ledger
        # None (never {}): a failed read is "unknown", so the equity is NaN and
        # no new entry opens on it (the union below treats it the same way).
        logger.warning("rule-arm sleeves: dividend income unreadable (%s); sleeve equity "
                       "unknown this cycle", exc)
        out["income"] = None
    try:
        # Filled BUYs this ET session, the sleeves' and main_pipeline's
        # (count_filled_buys_between's filter, with symbols and times).
        with session_scope(store.Session) as s:
            rows = (s.query(PaperOrder.strategy_id, PaperOrder.symbol, PaperOrder.timestamp)
                    .filter(PaperOrder.strategy_id.in_(ids + [PIPELINE_STRATEGY_ID]),
                            func.lower(PaperOrder.side) == "buy",
                            func.lower(PaperOrder.status).in_(("filled", "partially_filled")),
                            PaperOrder.timestamp >= day_start, PaperOrder.timestamp < day_end)
                    .all())
        buys: Dict[str, List[Tuple[str, Any]]] = {}
        for sid, sym, ts in rows:
            buys.setdefault(str(sid), []).append((str(sym).upper(), ts))
        out["buys_today"] = buys
    except Exception as exc:  # noqa: BLE001
        logger.warning("rule-arm sleeves: today's BUYs unreadable (%s)", exc)
    if cooldown_since is None:
        out["cooldown"] = {}
    else:
        try:
            with session_scope(store.Session) as s:
                rows = (s.query(PaperClosedTrade.strategy_id, PaperClosedTrade.symbol,
                            PaperClosedTrade.entry_ts)
                        .filter(PaperClosedTrade.strategy_id.in_(ids),
                                PaperClosedTrade.close_reason == STOP_ATR_CLOSE_REASON,
                                PaperClosedTrade.exit_ts >= cooldown_since)
                        .all())
            # {sid: [(SYMBOL, entry_ts)]}: the runner drops the stops of
            # entries made before the sleeve's study start (an earlier arm's).
            cooled: Dict[str, List[Tuple[str, Any]]] = {}
            for sid, sym, ets in rows:
                cooled.setdefault(str(sid), []).append((str(sym).upper(), ets))
            out["cooldown"] = cooled
        except Exception as exc:  # noqa: BLE001
            logger.warning("rule-arm sleeves: stop history unreadable (%s)", exc)
    try:
        with session_scope(store.Session) as s:
            rows = (s.query(PaperPosition)
                    .options(undefer(PaperPosition.entry_fees))
                    .filter(PaperPosition.qty != 0, PaperPosition.strategy_id.in_(ids))
                    .all())
            fees: Dict[str, float] = {}
            by_pos: Dict[Tuple[str, str], float] = {}
            for p in rows:
                f = _float_or_nan(p.entry_fees if p.entry_fees is not None else 0.0)
                fees[str(p.strategy_id)] = fees.get(str(p.strategy_id), 0.0) + f
                key = (str(p.strategy_id), str(p.symbol).upper())
                by_pos[key] = by_pos.get(key, 0.0) + f
        out["entry_fees"] = fees
        out["fees_by_pos"] = by_pos
    except Exception as exc:  # noqa: BLE001 -- equity unknown: no new entries
        logger.warning("rule-arm sleeves: open entry fees unreadable (%s)", exc)
    for sid in held_sids:
        try:
            out["indicators"][sid] = store.open_position_entry_indicators(sid) or {}
        except Exception as exc:  # noqa: BLE001 -- the stop falls back to the row ATR
            logger.warning("rule-arm sleeves %s: entry snapshots unreadable (%s); stops use the "
                           "current row ATR", sid, exc)
            out["indicators"][sid] = {}
    try:
        raw = store.open_position_entry_ts_by_strategy([PIPELINE_STRATEGY_ID] + list(held_sids)) or {}
        out["main_open_ts"] = {str(sym).upper(): ts for (sid, sym), ts in raw.items()
                               if sid == PIPELINE_STRATEGY_ID}
        out["sleeve_open_ts"] = {(str(sid), str(sym).upper()): ts for (sid, sym), ts in raw.items()
                                 if sid != PIPELINE_STRATEGY_ID}
    except Exception as exc:  # noqa: BLE001 -- voided entries cannot be told: none sold
        logger.warning("rule-arm sleeves: main_pipeline positions unreadable (%s)", exc)
    out["no_row"] = _read_no_row_state(no_row_path)
    return out


def _read_cycle_state_union(led: Any, sids: Sequence[str], held_sids: Sequence[str],
                            day_start: datetime, day_end: datetime,
                            cooldown_since: Optional[datetime], no_row_path: Path,
                            since_by_sid: Optional[Mapping[str, Optional[datetime]]] = None
                            ) -> Dict[str, Any]:
    """:func:`_read_cycle_state` after the paper-sleeves switch: the sleeves'
    own state from BOTH ledgers (legacy rows on main, new ones on the sleeves
    ledger), main_pipeline's book (``main_open_ts``, its BUYs today) from
    main only. Realized P&L, income and entry fees are summed; BUYs today,
    stop cooldowns, entry times and entry snapshots are unioned (a position is
    on one ledger, so its snapshot comes from the ledger holding it). A read
    that failed on either ledger is None for what it covers (the caller fails
    closed), never a partial count."""
    from execution import sleeve_ledgers as slg

    parts = []
    for lg, store in led.stores():
        st = _read_cycle_state(store, sids, held_sids, day_start, day_end, cooldown_since,
                               no_row_path, since_by_sid)
        parts.append((lg, st))
    out: Dict[str, Any] = {}
    main = dict(parts[0][1]) if parts else {}
    for key in ("stats", "buys_today", "cooldown", "entry_fees", "fees_by_pos", "income",
                "indicators", "sleeve_open_ts"):
        merged: Any = None
        bad = False
        for lg, st in parts:
            v = st.get(key)
            if v is None:
                bad = True
                break
            if lg != slg.MAIN and key == "buys_today":
                # main_pipeline trades only on main.
                v = {k: vv for k, vv in v.items() if k != PIPELINE_STRATEGY_ID}
            merged = slg._merge(merged, v) if merged is not None else (
                {k: (dict(vv) if isinstance(vv, dict) else list(vv) if isinstance(vv, list) else vv)
                 for k, vv in v.items()} if isinstance(v, dict) else v)
        out[key] = None if bad else merged
    out["indicators"] = out.get("indicators") or {}
    out["main_open_ts"] = main.get("main_open_ts")
    out["no_row"] = main.get("no_row")
    return out


def _main_open_at_start(entry_candidates: Mapping[str, Any], main_open_ts: Optional[Mapping[str, Any]],
                        decided: datetime) -> Tuple[Optional[Set[str]], str]:
    """main_pipeline's symbols held at the start of the cycle, and the source:
    ``entry_candidates["open_at_start"]``, else the paper store's open
    main_pipeline positions entered before the decision (an unknown entry
    time counts: the stricter reading). None when neither is readable."""
    raw = entry_candidates.get("open_at_start")
    if isinstance(raw, (list, tuple)):
        out = set()
        for item in raw:
            sym = item.get("symbol") if isinstance(item, Mapping) else item
            sym = str(sym or "").strip().upper()
            if sym:
                out.add(sym)
        return out, "open_at_start"
    if main_open_ts is None:
        return None, "unavailable"
    out = set()
    for sym, ts in main_open_ts.items():
        t = _utc(ts)
        if t is None or t < decided:
            out.add(sym)
    logger.warning("rule-arm sleeves: entry_candidates has no usable open_at_start; main_pipeline's "
                   "book read from the paper store (entered before the decision)")
    return out, "paper_store_fallback"


def _control_mirrored(ctrl: Optional["_Sleeve"], ctrl_buys_today: Optional[Sequence[Tuple[str, Any]]],
                      shadow_control: Optional[Set[str]]) -> Optional[Set[str]]:
    """The live entries the study already represents through its CONTROL arm,
    as of the start of the cycle: the symbols sleeve A holds long (its
    positions as read before this cycle's exits), those it bought earlier
    this ET session, and those with a leg of the SHADOW's control arm open at
    the start of the cycle (``shadow_control``, :func:`_shadow_control_open_at`).
    The shadow's control legs are zero-capital and exit on live's anchors, so
    they cover a live entry sleeve A failed to fill (capacity, its own quote,
    qty rounding, the deadline) or has since sold on its own stop while live
    still holds it. The non-control arms do not count these names again in
    their caps: each such arm holds its own copy of the entry or refused it.

    None when any part is unknown: no control sleeve, a control position whose
    qty is not a finite number (it cannot be told whether A holds it), A's
    BUYs today unreadable, or the shadow ledger unreadable. The caller then
    opens nothing in a non-control arm that has a sector or daily cap."""
    if ctrl is None or ctrl_buys_today is None or shadow_control is None:
        return None
    out: Set[str] = set()
    # A position sleeve A holds from before the study start (an earlier arm's,
    # being voided) represents nothing in the study, as the shadow ignores its
    # old control legs (rule_shadow._control_open_symbols).
    old = set(getattr(ctrl, "pre_start", None) or ())
    for p in ctrl.positions:
        sym = str(getattr(p, "symbol", "") or "").strip().upper()
        q = _float_or_nan(getattr(p, "qty", None))
        if not math.isfinite(q):
            return None
        if sym and q > 0 and sym not in old:
            out.add(sym)
    out.update(str(sym).strip().upper() for sym, _ts in ctrl_buys_today if str(sym).strip())
    out.update(str(s).strip().upper() for s in shadow_control if str(s).strip())
    return out


def _shadow_cycle_start(now: datetime, decided: datetime) -> datetime:
    """The instant that splits the shadow's stamps into "before this cycle"
    and "this cycle". The shadow stamps ``opened_at`` / ``exit_ts`` /
    ``lost_at`` with its own clock: the broker step's market clock
    (``clock["at"]``, the runner's ``now``), read BEFORE the live loop sets
    ``decided_at``, so ``now < decided``; without that clock it uses its own
    ``datetime.now()``, taken after the live loop, so ``decided`` precedes it.
    Either way ``min(now, decided)`` is at or before every stamp of this
    cycle and after every stamp of an earlier cycle. (The shadow's cycle id
    is that clock's ISO string, not ``entry_candidates["cycle_id"]``, so the
    ids cannot be matched.)"""
    return min(now, decided)


def _shadow_control_open_at(shadow_store: Any, study: Any, cycle_start: datetime
                            ) -> Dict[str, Set[datetime]]:
    """``{SYMBOL: {source_entry_ts}}`` for the legs of ``study``'s CONTROL arm
    in the shadow ledger that were open at the start of this cycle (as
    ``execution.rule_shadow``'s ``_control_open_symbols`` reads the legs open
    before the cycle): opened before ``cycle_start``
    (:func:`_shadow_cycle_start`), and still open, or closed / row-lost at or
    after it (by this cycle's shadow step, which runs first). An entry
    study's ``source_entry_ts`` is the ``decided_at`` of the cycle that opened
    the leg. Reads only those legs (``RuleShadowStore.legs_open_at``); raises
    when the ledger cannot be read (the caller fails closed)."""
    from execution.rule_studies import study_rebased_at

    cut = study_rebased_at(study)
    df = shadow_store.legs_open_at(str(study.study_id), str(study.control_arm), cycle_start,
                                   strict=True)
    out: Dict[str, Set[datetime]] = {}
    if df is None or not len(df):
        return out
    for sym, ts in zip(df["symbol"], df["source_entry_ts"]):
        s = str(sym or "").strip().upper()
        if not s:
            continue
        t = _utc(ts)
        if cut is not None and t is not None and t < cut:
            # A control leg of the arms before a re-base represents nothing
            # in the re-based study.
            continue
        out.setdefault(s, set())
        if t is not None:
            # A plain datetime (the frame's cells are pandas Timestamps).
            out[s].add(t.to_pydatetime() if hasattr(t, "to_pydatetime") else t)
    return out


#: Block size of the capacity log's backward read.
_TAIL_BLOCK = 64 * 1024
_SESSION_KEY = '"session_date": "'


def _lines_from_tail(path: Path, block: int = _TAIL_BLOCK) -> Iterable[str]:
    """The lines of ``path``, last first, read in ``block``-byte chunks from
    the end, so a reader that stops early never reads the whole file. Raises
    on an I/O error. Lines are decoded as UTF-8 (a bad byte is replaced; such
    a line fails its JSON parse and is counted unusable)."""
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        rest = b""
        while pos > 0:
            step = min(block, pos)
            pos -= step
            fh.seek(pos)
            chunk = fh.read(step) + rest
            parts = chunk.split(b"\n")
            rest = parts[0]  # possibly cut mid-line: completed by the next block
            for raw in reversed(parts[1:]):
                yield raw.decode("utf-8", errors="replace")
        if rest:
            yield rest.decode("utf-8", errors="replace")


def _row_session(line: str) -> Optional[str]:
    """The ``session_date`` of a capacity-log line without parsing it (every
    row is written with ``sort_keys`` and the default separators), or None."""
    i = line.find(_SESSION_KEY)
    if i < 0:
        return None
    v = line[i + len(_SESSION_KEY):i + len(_SESSION_KEY) + 10]
    return v if len(v) == 10 and v[4] == "-" and v[7] == "-" else None


def _evaluated_decisions(path: Path, *, since_session: Any = None,
                         wanted: Optional[Set[datetime]] = None) -> Optional[Dict[str, Set[datetime]]]:
    """``{strategy_id: {decided_at}}`` of the cycles in which each sleeve's
    entries evaluated the candidates: its ``cycle_ran`` rows in the capacity
    log with ``entry_reason`` None. The decision time is the row's
    ``decided_at``; older rows (before that field) carry it as ``cycle_id``,
    which is the live loop's decision time (``EntryDecisionRecorder`` is
    built with ``cycle_id = now.isoformat()``, ``decided_at = now``, when the
    daemon passes no cycle id). A row whose time cannot be parsed is skipped.
    {} when the log does not exist yet (nothing evaluated); None when it
    cannot be read (the caller fails closed).

    Only the rows the caller can use are parsed. ``since_session`` (an ET
    date or ISO string): the log is read from its end (it is appended in
    time order) and the read stops at the first row of an earlier session,
    so a cycle reads only the sessions its open control legs come from, not
    26 weeks of rows. A line without ``"cycle_ran"`` is never parsed.
    ``wanted``: only these decision times are kept (the open control legs'
    ``source_entry_ts``). A row out of order (an earlier session after a
    later one) can end the read early: its legs then count as not
    represented, the stricter reading for the arms' caps. Synchronous: call
    it through ``asyncio.to_thread``."""
    if not path.exists():
        return {}
    floor = None
    if since_session is not None:
        floor = since_session.isoformat() if hasattr(since_session, "isoformat") else str(since_session)
        floor = floor[:10]
    want = None if wanted is None else {t for t in (_utc(w) for w in wanted) if t is not None}
    out: Dict[str, Set[datetime]] = {}
    bad = 0
    try:
        lines: Iterable[str] = (_lines_from_tail(path) if floor is not None
                                else path.read_text(encoding="utf-8").splitlines())
        for line in lines:
            if not line.strip():
                continue
            if floor is not None:
                sess = _row_session(line)
                if sess is not None and sess < floor:
                    break
            if CYCLE_RAN_REASON not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                bad += 1
                continue
            if not isinstance(row, Mapping) or row.get("reason") != CYCLE_RAN_REASON \
                    or row.get("entry_reason") is not None:
                continue
            t = _utc(row.get("decided_at") or row.get("cycle_id"))
            sid = row.get("strategy_id")
            if t is None or not sid:
                bad += 1
                continue
            if want is not None and t not in want:
                continue
            out.setdefault(str(sid), set()).add(t)
    except Exception as exc:  # noqa: BLE001
        logger.warning("rule-arm sleeves: capacity log unreadable (%s)", exc)
        return None
    if bad:
        logger.warning("rule-arm sleeves: %d capacity-log rows unusable for the evaluated-cycle "
                       "match (skipped: their shadow legs are not represented)", bad)
    return out


def _main_post_start(study: Any, entry_candidates: Mapping[str, Any], main_open: Optional[Set[str]],
                     main_open_ts: Optional[Mapping[str, Any]], paper_store: Any,
                     decided: datetime) -> Set[str]:
    """The names in ``main_open`` that main_pipeline entered on/after
    ``study.start_date``, by entry time as ``rule_shadow._pre_study_open_symbols``
    classifies them: the ``open_at_start`` item's ``entry_ts``, else the open
    position's (entered before the decision), else the entry of the
    main_pipeline trade closed in this ET session. A name entered before the
    start, or whose entry time cannot be resolved (the stricter reading), is
    pre-study: never in the result, so never subtracted from a non-control
    arm's seed. Read only; never raises (a failed lookup is unresolved)."""
    from execution.rule_shadow import _closed_entry_ts_this_session, _et_date
    from execution.rule_studies import is_on_or_after_start

    if not main_open:
        return set()
    given: Dict[str, Optional[datetime]] = {}
    raw = entry_candidates.get("open_at_start")
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, Mapping):
                sym = str(item.get("symbol") or "").strip().upper()
                if sym and given.get(sym) is None:
                    given[sym] = _utc(item.get("entry_ts"))
    session_day = _et_date(decided)
    out: Set[str] = set()
    for sym in main_open:
        ts = given.get(sym)
        if ts is None:
            open_ts = _utc((main_open_ts or {}).get(sym))
            ts = open_ts if open_ts is not None and open_ts < decided else None
        if ts is None and paper_store is not None:
            try:
                ts = _closed_entry_ts_this_session(paper_store, sym, session_day)
            except Exception as exc:  # noqa: BLE001 -- unresolved: pre-study (stricter)
                logger.warning("rule-arm sleeves: entry time of %s unresolved (%s)", sym, exc)
                ts = None
        if ts is not None and is_on_or_after_start(study, ts):
            out.add(sym)
    return out


def _seed_reads(shadow: Callable[[], Any], study: Any, entry_candidates: Mapping[str, Any],
                main_open: Optional[Set[str]], main_open_ts: Optional[Mapping[str, Any]],
                paper_store: Any, decided: datetime, cycle_start: datetime
                ) -> Tuple[Dict[str, Set[datetime]], Set[str]]:
    """``(shadow control legs open at cycle start, main_pipeline's post-start
    names)`` for one study, in one thread hop. ``shadow()`` returns the
    (once-per-run) shadow store. Raises when the shadow ledger cannot be read
    (the caller fails closed)."""
    shadow_ctrl = _shadow_control_open_at(shadow(), study, cycle_start)
    post_start = _main_post_start(study, entry_candidates, main_open, main_open_ts, paper_store, decided)
    return shadow_ctrl, post_start


def _sleeve_start(sl: "_Sleeve") -> Optional[datetime]:
    """The instant (aware UTC) the sleeve's study starts
    (``rule_studies.study_starts_at``: its re-base instant, else midnight ET
    of its start date), the same instant the shadow filters its legs by
    (``entry_rule_arms.arm_states_from_legs``). None for a sleeve whose study
    is not registered (exits only)."""
    if getattr(sl.study, "start_date", None) is None:
        return None
    from execution.rule_studies import study_starts_at

    return study_starts_at(sl.study)


def _before(ts: Any, start: Optional[datetime]) -> bool:
    """True when ``ts`` is a known instant before ``start``. An unknown time
    is not "before": the item keeps counting (the stricter reading for caps,
    the cooldown and holdings; the old behaviour)."""
    if start is None:
        return False
    t = _utc(ts)
    return t is not None and t < start


def _void_info(sl: "_Sleeve", sym: str, entry_ts: Any) -> Optional[Tuple[Any, str]]:
    """``(ET entry session, close reason)`` of a voided entry (a registered
    void: study, arm, symbol, session, entered before the registry's cutoff;
    or an entry before its study's re-base), else None (also when the entry
    time is unknown). Computed once per held position per cycle."""
    from execution.rule_shadow import _et_date

    ts = _utc(entry_ts)
    if ts is None:
        return None
    session = _et_date(ts)
    reason = _void_reason(sl, sym, session, ts)
    return (session, reason) if reason is not None else None


def _void_reason(sl: "_Sleeve", sym: str, session: Any, ts: Any) -> Optional[str]:
    """The close reason a voided entry is sold with, or None: a listed void
    (``rule_arm_voids.VOIDED_SLEEVE_ENTRIES``) first, else an entry made before
    its registered study's re-base (``RuleStudy.rebased_at``, S3 amendment 8:
    any arm, any symbol)."""
    from execution.rule_arm_voids import (
        VOIDED_CLOSE_REASON, VOIDED_REBASE_CLOSE_REASON, is_rebase_voided, is_voided_entry,
    )
    from execution.rule_studies import get_study, study_rebased_at

    if is_voided_entry(sl.study_id, sl.arm, sym, session, entry_ts=ts):
        return VOIDED_CLOSE_REASON
    study = get_study(sl.study_id)
    if study is not None and ts is not None and is_rebase_voided(study_rebased_at(study), session, entry_ts=ts):
        return VOIDED_REBASE_CLOSE_REASON
    return None


def _void_exit_for(sl: "_Sleeve", pos: Any, row: Mapping[str, Any],
                   void: Optional[Tuple[Any, str]]) -> Optional[Dict[str, Any]]:
    """The full sell of a voided entry (``void``: :func:`_void_info`'s
    ``(session, close reason)``), whatever its P&L; None when the position is
    not voided (``void`` None)."""
    from execution.rule_arm_voids import VOIDED_REBASE_CLOSE_REASON
    from execution.trade_context import CONTEXT_SCHEMA_VERSION

    if void is None:
        return None
    session, reason = void
    registry = ("execution.rule_studies.RuleStudy.rebased_at" if reason == VOIDED_REBASE_CLOSE_REASON
                else "execution.rule_arm_voids.VOIDED_SLEEVE_ENTRIES")
    payload = {"exit_trigger": "voided_entry", "entry_session": session.isoformat(),
               "held_qty": _json_num(_float_or_nan(getattr(pos, "qty", None))),
               "price_at_decision": _positive_finite(row.get("Price")),
               "registry": registry}
    ctx = {"kind": "exit", "context_schema_version": CONTEXT_SCHEMA_VERSION,
           "close_reason": reason,
           "exit_context_json": json.dumps(payload, allow_nan=False, default=str)}
    return {"close_reason": reason,
            "detail": f"voided entry of ET session {session.isoformat()} (registered, outcome-blind)",
            "decision_context": ctx}


def _exit_for(pos: Any, row: Mapping[str, Any], multiple: Optional[float],
              indicators: Optional[Mapping[str, Any]]) -> Tuple[Optional[Dict[str, Any]], str]:
    """``(exit, why)`` for one held sleeve position on its row. ``exit`` has
    ``close_reason``, ``detail`` and the ``decision_context`` the broker
    records; None means hold (``why`` says why)."""
    from execution.paper_entry_rules import entry_atr_from_indicators, evaluate_atr_stop
    from execution.rule_shadow import signal_exit_reason
    from execution.trade_context import build_exit_context, build_stop_exit_context

    sym = str(pos.symbol).upper()
    qty = float(pos.qty)
    reason = signal_exit_reason(row)
    if reason is not None:
        sig = str(row.get("Action Signal", "") or "").strip().upper()
        ctx = build_exit_context(row, signal=sig, held_qty=qty)
        return {"close_reason": reason, "detail": f"signal {sig}", "decision_context": ctx}, "signal"
    if multiple is None:
        return None, HOLD_STOP_UNKNOWN_STUDY
    # Extended session: Price is the fill-usable bid; without one the stop is
    # judged on the stop-check bid (detection only: the exit is sent only with
    # a fresh fill-usable bid at submission), exactly as main_pipeline.
    stop_px = row.get("Price")
    try:
        fill_px_ok = math.isfinite(float(stop_px))
    except (TypeError, ValueError):
        fill_px_ok = False
    stop_check = not fill_px_ok and "Price_Stop_Check" in row
    if stop_check:
        stop_px = row.get("Price_Stop_Check")
    decision, why = evaluate_atr_stop(
        symbol=sym,
        entry_price=getattr(pos, "avg_entry_price", None),
        price=stop_px,
        entry_atr=entry_atr_from_indicators(indicators),
        current_atr=row.get("ATR"),
        multiple=multiple,
    )
    if decision is None:
        return None, why
    ctx = build_stop_exit_context(
        row, held_qty=qty, entry_price=decision.entry_price, atr=decision.atr,
        atr_source=decision.atr_source, multiple=decision.multiple,
        stop_level=decision.stop_level, price_at_decision=decision.price_at_decision,
        stop_check_quote=row.get("Stop_Check_Quote") if stop_check else None,
    )
    detail = (f"price {decision.price_at_decision:.6g} <= stop {decision.stop_level:.6g} "
              f"(entry {decision.entry_price:.6g} - {decision.multiple:g} x ATR "
              f"{decision.atr:.6g} [{decision.atr_source}])")
    # The stop level: in an extended session the submission bid must still
    # be at or below it (a fresh or standing quote), else stop_not_confirmed.
    out = {"close_reason": STOP_ATR_CLOSE_REASON, "detail": detail, "decision_context": ctx,
           "stop_level": decision.stop_level}
    if stop_check:
        # Judged on a stop-check bid: sent only if a fresh bid confirms it.
        out["stop_check"] = True
    return out, "triggered"


def _entry_context(row: Mapping[str, Any], sleeve: _Sleeve, leg: Mapping[str, Any],
                   cand: Mapping[str, Any], *, weight: float, scale: float, quote: float,
                   decided_at: datetime, macro_dto: Any,
                   sleeve_cash: Optional[float] = None) -> Dict[str, Any]:
    """main_pipeline's entry context (``atr_at_entry`` for the stop anchor)
    with the arm's provenance and decision added. ``sleeve_cash`` is the
    fixed base the BUY was sized on (``RULE_ARM_SLEEVE_CASH`` at the time),
    recorded as ``key_indicators_json["sleeve_cash"]`` so the sleeve read can
    take the leg's weight as ``notional / sleeve_cash`` after the setting
    changes. Never raises."""
    from execution.trade_context import build_entry_context

    ctx = build_entry_context(row, sizing_source=SIZING_SOURCE, effective_weight=weight * scale,
                              equity=sleeve.equity, price=quote, macro_dto=macro_dto)
    try:
        ctx["provenance_tag"] = f"rule_arm:{sleeve.study_id}:{sleeve.arm}"[:100]
        ind = json.loads(ctx.get("key_indicators_json") or "{}")
        if isinstance(ind, dict):
            ind["sector"] = leg.get("sector")
            # The sizing base (a float, or None when not measured; never a guess).
            ind["sleeve_cash"] = _positive_finite(sleeve_cash)
            ind["rule_arm"] = _json_safe({
                "study_id": sleeve.study_id, "arm": sleeve.arm,
                "strategy_id": sleeve.strategy_id, "weight": weight, "weight_scale": scale,
                "sector": leg.get("sector"), "decided_at": decided_at,
                "live_outcome": cand.get("outcome"), "live_reason": cand.get("reason"),
                "atr_multiple": sleeve.multiple, "sleeve_equity": sleeve.equity,
                "quote": quote, "row_price": row.get("Price"),
                # The decision row's market cap, as the shadow leg records it
                # (the planner's leg): the sleeve read prices the modelled
                # exit cost with it, exactly as the shadow's book does.
                "market_cap": leg.get("market_cap"),
            })
            ctx["key_indicators_json"] = json.dumps(_json_safe(ind), sort_keys=True, allow_nan=False)
        ctx["decision_rationale"] = (
            f"rule-arm sleeve {sleeve.strategy_id}: arm {sleeve.arm} entry at weight "
            f"{weight:.4f} x {scale:g} (live {cand.get('outcome')}: {cand.get('reason')})")[:500]
    except Exception as exc:  # noqa: BLE001 -- telemetry never blocks an order
        logger.debug("rule-arm sleeves: entry context extras skipped (%s)", exc)
    return ctx


def _candidate_gate(study: Any, entry_candidates: Any, now: datetime
                    ) -> Tuple[Optional[str], Optional[datetime], List[Any]]:
    """``(reason, decided_at, candidates)``; reason None = the arms may enter."""
    from shared.market_hours import et_session_date

    if not entry_candidates or not isinstance(entry_candidates, Mapping):
        return ENTRY_NO_CANDIDATES, None, []
    cands = entry_candidates.get("candidates")
    decided = _utc(entry_candidates.get("decided_at"))
    if not isinstance(cands, (list, tuple)) or decided is None:
        return ENTRY_CANDIDATES_MALFORMED, None, []
    from execution.rule_studies import is_on_or_after_start

    day = et_session_date(decided)
    if not is_on_or_after_start(study, decided):
        # Before the study's start instant (a re-base cutoff inside the start
        # session included).
        return ENTRY_BEFORE_START, decided, list(cands)
    if day != et_session_date(now):
        return ENTRY_STALE, decided, list(cands)
    if not cands:
        return ENTRY_NO_CANDIDATES, decided, []
    return None, decided, list(cands)


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

async def run_rule_arm_sleeves(
    *,
    entry_candidates: Optional[Mapping[str, Any]],
    rows_by_symbol: Optional[Mapping[str, Mapping[str, Any]]],
    now: Optional[datetime] = None,
    dry_run: bool = False,
    broker: Any = None,
    market_open: Optional[Callable[[datetime], bool]] = None,
    may_persist: Optional[Callable[[], bool]] = None,
    clock: Callable[[], float] = _time.monotonic,
    deadline_s: Optional[float] = None,
    studies: Optional[Sequence[Any]] = None,
    pacer: Any = None,
    macro_dto: Any = None,
    output_dir: Optional[Path] = None,
    shadow_store: Any = None,
    quote_book: Any = None,
    sleeves_broker: Any = None,
) -> RuleArmSleeveReport:
    """Exit, then enter, every rule-arm sleeve for one cycle. Never raises.

    ``entry_candidates``: ``main_orchestrator._publish_entry_candidates``'s
    dict (``cycle_id``, ``decided_at``, ``candidates``,
    ``kill_switch_active``, ``open_at_start``) or None. ``rows_by_symbol``:
    ``{SYMBOL: dashboard row}`` (dashboard rows plus the rule-study
    observe-only rows; for duplicates the exit-signal row). ``now`` (the
    broker step's clock) sets only the ET session and the candidate-freshness
    gate; ``market_open(now)`` is checked with the real wall clock on top.
    ``may_persist`` is re-checked before every order and file write.
    ``deadline_s`` is a budget from the start of this call (default
    ``0.8 x PIPELINE_STEP_TIMEOUT_SECONDS``). ``output_dir`` defaults to
    ``settings.OUTPUT_DIR`` (the two state files under ``rule_arm_sleeves/``).
    ``shadow_store`` (the shadow ledger, read only) defaults to a read-only
    ``RuleShadowStore`` opened when an entry study evaluates candidates.

    Ledgers (``execution/sleeve_ledgers.py``): before the paper-sleeves
    switch everything trades ``broker`` (the main account) as before. From
    the switch, entries open on the sleeves ledger (``sleeves_broker``, or the
    one ``execution/paper_sleeves_ledger.py`` opens) and an exit goes to the
    ledger holding the position (legacy positions on main wind down there).
    main_pipeline's book (open names, BUYs today) is still read from main;
    the sleeves' own state (realized P&L, income, entry fees, BUYs today, stop
    cooldown, entry times and snapshots) is read from both. Account, cash,
    short reserve and the gross cap's base are the sleeves ledger's;
    :data:`MAIN_PIPELINE_CASH_RESERVE_FRACTION` is not applied there (S3
    amendment 9). Sleeves ledger unavailable: no entries, exits still run."""
    wall0 = _wall_now()
    now = _utc(now) or wall0
    report = RuleArmSleeveReport(False, None, wall0.isoformat())
    report.wall_clock_at_start = wall0.isoformat()
    t0 = clock()
    nan = float("nan")

    def _may_persist() -> bool:
        if may_persist is None:
            return True
        try:
            return bool(may_persist())
        except Exception as exc:  # noqa: BLE001 -- unknown: write nothing
            logger.warning("rule-arm sleeves: may_persist raised (%s); placing nothing more", exc)
            return False

    async def _wall_session() -> Optional[str]:
        # is_us_market_open_now may call FMP (cached 60 s): off the event loop.
        try:
            return await asyncio.to_thread(_paper_session_now, _wall_now())
        except Exception as exc:  # noqa: BLE001 -- unknown: closed (fail closed)
            logger.warning("rule-arm sleeves: market-hours check failed (%s); treated as closed", exc)
            return None

    cycle_session: Dict[str, Optional[str]] = {"v": None}

    async def _wall_open() -> bool:
        """The wall clock is in the cycle's own paper session."""
        sess = await _wall_session()
        return sess is not None and sess == cycle_session["v"]

    try:
        # Off -> exits only: held rule-arm positions still get their signal
        # exits and ATR stops (never stranded), nothing new opens. The gates
        # below (ADVISORY_ONLY, going live, market closed) still place nothing.
        entries_enabled = bool(getattr(settings, "RULE_ARM_SLEEVES_ENABLED", True))
        if getattr(settings, "ADVISORY_ONLY", True):
            report.reason = "ADVISORY_ONLY: paper order submission is quarantined"
            return report
        from execution.broker_selection import resolve_broker_backend

        if resolve_broker_backend() is None:
            report.reason = "going live: the automated paper path places no orders"
            return report
        from execution import extended_quotes as eq
        from shared.market_hours import et_session_date

        if market_open is not None:
            # A clock failure falls back to the regular reading (open ->
            # regular, else closed); market_open is the caller's, so no I/O.
            cycle_session["v"] = eq.paper_session_or_regular(
                now, market_open, label="rule-arm sleeves")
            if cycle_session["v"] is None:
                report.reason = "US market closed"
                return report
        else:
            cycle_session["v"] = await _wall_session()
        if not await _wall_open():
            report.reason = "US market closed (wall clock)"
            return report
        paper_sess = cycle_session["v"]
        ext = paper_sess if eq.is_extended(paper_sess) else None
        report.paper_session = paper_sess
        nb = eq.session_not_before(now, ext) if ext is not None else None
        if ext is not None and quote_book is None:
            quote_book = eq.ExtendedQuoteBook()
        session = et_session_date(now)
        report.session_date = session.isoformat()

        from execution.rule_studies import get_study, pause_reason

        active = entry_studies(studies)
        sleeve_cash = float(getattr(settings, "RULE_ARM_SLEEVE_CASH", 45000.0))
        # Read at call time; no fallback value: a missing or unusable scale
        # opens nothing (weight_scale_unmeasured), never a guessed size.
        scale = _positive_finite(getattr(settings, "RULE_ARM_SLEEVE_WEIGHT_SCALE", None))
        report.weight_scale = scale
        cap_frac = _float_or_nan(getattr(settings, "RULE_ARM_MAX_ACCOUNT_FRACTION", 0.30))
        state_dir = _state_dir(output_dir)
        cycle_id = str((entry_candidates or {}).get("cycle_id") or now.isoformat()) \
            if isinstance(entry_candidates, Mapping) else now.isoformat()

        if broker is None:
            from execution.fmp_paper_broker import FMPPaperBroker

            broker = FMPPaperBroker(quote_book=quote_book)
        store = getattr(broker, "store", None)
        from execution import sleeve_ledgers as slg
        from execution.rule_arm_ids import is_rule_arm_strategy

        # Which ledger(s) this cycle trades (execution/sleeve_ledgers.py).
        led = await slg.resolve(now, main_broker=broker, sleeves_broker=sleeves_broker,
                                quote_book=quote_book, actor="rule_arm_sleeves", dry_run=dry_run)
        if led.routed:
            # The first routed cycle records the sticky switch marker.
            await asyncio.to_thread(led.ensure_marked, _may_persist)
        report.ledger_mode = led.mode
        report.ledger = led.entry_ledger
        # The one read nothing can run without: unknown positions -> failed.
        legacy_ids = (await asyncio.to_thread(led.main_open_ids, is_rule_arm_strategy)
                      if led.switched else [])
        by_ledger = await led.open_positions(legacy_ids)
        # The book the start-of-day rule and the short reserve read: the main
        # account before the switch, the sleeves ledger's after it.
        ledger_book = (by_ledger.get(slg.MAIN, []) if not led.switched
                       else by_ledger.get(slg.SLEEVES, []))
        open_pos = by_ledger.get(slg.MAIN, []) + (by_ledger.get(slg.SLEEVES, []) if led.switched else [])

        # The sleeves: every arm of every active entry study, plus any other
        # held rule-arm sleeve (exits only).
        sleeves: Dict[str, _Sleeve] = {}
        for st in active:
            sizing_only = sizing_only_arms(st)
            for arm in st.arm_ids:
                sid = rule_arm_id(st.study_id, arm)
                sleeves[sid] = _Sleeve(sid, st, arm, float(st.arms[arm]),
                                       SLEEVE_NOT_RUN_SIZING_ONLY if arm in sizing_only else SLEEVE_RUN)
        for p in open_pos:
            parsed = parse_rule_arm_id(getattr(p, "strategy_id", None))
            if parsed is None:
                continue
            sid = p.strategy_id
            if sid not in sleeves:
                st = next((s for s in (studies or ()) if s.study_id == parsed[0]), None) \
                    or get_study(parsed[0])
                mult = (_positive_finite((getattr(st, "arms", None) or {}).get(parsed[1]))
                        if st is not None else None)
                sleeves[sid] = _Sleeve(sid, st or SimpleNamespace(study_id=parsed[0]), parsed[1],
                                       mult, SLEEVE_EXITS_ONLY)
            sleeves[sid].positions.append(p)
        if not sleeves:
            report.reason = "no active entry study"
            return report

        rows = _upper_rows(rows_by_symbol)
        # Extended session: the held names' exits and ATR stops are evaluated
        # and priced at the BID (Price NaN without a usable one: the stop is
        # not evaluated, a signal exit is not sent; never the stale close).
        exit_rows: Dict[str, Any] = rows
        ext_bid_reason: Dict[str, Optional[str]] = {}
        if ext is not None:
            held_syms = sorted({str(p.symbol).upper() for sl_ in sleeves.values()
                                for p in sl_.positions})

            cand_syms = [str((c or {}).get("symbol") or "").strip().upper()
                         for c in ((entry_candidates or {}).get("candidates") or ())
                         if isinstance(c, Mapping)] if isinstance(entry_candidates, Mapping) else []

            def _bids():
                # One bounded prefetch: held names (exits, stops) first, then
                # this cycle's BUY candidates (entries); memo reads after it.
                quote_book.prefetch(held_syms + cand_syms,
                                    deadline_seconds=eq.prefetch_deadline_seconds(quote_book),
                                    not_before=nb, may_continue=_may_persist)
                # Priced for SELLs (exit spread cap), each with its stop-check
                # bid (detection only), exactly as main_pipeline.
                return eq.ext_price_rows(rows, quote_book, held_syms, not_before=nb, peek=True,
                                         exit=True, stop_check=True)

            try:
                exit_rows, ext_bid_reason = await asyncio.to_thread(_bids)
            except Exception as exc:  # noqa: BLE001 -- no bids: no exits priced this cycle
                logger.warning("rule-arm sleeves: extended bids failed (%s)", exc)
                exit_rows = {k: {**dict(v), "Price": nan} for k, v in rows.items()}
                ext_bid_reason = {s_: eq.EXT_FETCH_FAILED for s_ in held_syms}
        sids = sorted(sleeves)
        order = rotated(sids, session)
        report.processing_order = order
        held_sids = sorted(s for s in sids if sleeves[s].positions)
        from execution.paper_entry_rules import et_day_bounds_utc

        day_start, day_end = et_day_bounds_utc(now)
        no_row_path = state_dir / NO_ROW_FILENAME
        starts = {sid_: _sleeve_start(sleeves[sid_]) for sid_ in sids}
        try:
            if not led.switched:
                state = await asyncio.to_thread(_read_cycle_state, store, sids, held_sids, day_start,
                                                day_end, _cooldown_since(now), no_row_path, starts)
            else:
                state = await asyncio.to_thread(_read_cycle_state_union, led, sids, held_sids,
                                                day_start, day_end, _cooldown_since(now),
                                                no_row_path, starts)
        except Exception as exc:  # noqa: BLE001 -- exits still run; entries fail closed
            logger.warning("rule-arm sleeves: store state unreadable (%s); exits only this cycle "
                           "(stops on the current row ATR)", exc)
            state = {"stats": None, "buys_today": None, "cooldown": None, "entry_fees": None,
                     "fees_by_pos": None, "indicators": {}, "main_open_ts": None,
                     "sleeve_open_ts": None, "no_row": None, "income": None}
        stats, fees = state["stats"], state["entry_fees"]
        fees_by_pos = state.get("fees_by_pos")
        sleeve_open_ts = state.get("sleeve_open_ts")

        # Equity and gross per sleeve; all sleeves' combined gross. A position
        # entered before its study's start instant (an earlier arm's, being
        # voided: S3 amendment 8) is in the account's gross (it is real) but
        # not in the arm's equity or budget, as the shadow's arm state leaves
        # such legs out; nor is the realized P&L of trades entered before it.
        total_gross = 0.0
        for sid in sids:
            sl = sleeves[sid]
            start = starts.get(sid)
            unreal, gross, own_gross = 0.0, 0.0, 0.0
            for p in sl.positions:
                mv, upl = _float_or_nan(getattr(p, "market_value", None)), \
                    _float_or_nan(getattr(p, "unrealized_pl", None))
                gross += abs(mv)
                sym_ = str(getattr(p, "symbol", "") or "").upper()
                if _before((sleeve_open_ts or {}).get((sid, sym_)), start):
                    sl.pre_start.add(sym_)
                    continue
                unreal += upl
                own_gross += abs(mv)
                if bool(getattr(p, "mark_is_estimated", False)):
                    sl.mark_estimated = True
            sl.unrealized, sl.gross, sl.study_gross = unreal, gross, own_gross
            sl.realized = (_float_or_nan((stats.get(sid) or {}).get("realized_pnl") or 0.0)
                           if stats is not None else nan)
            income_map = state.get("income", {})  # absent: no read was asked for
            # A failed income read (None) is unknown, never 0: NaN equity.
            sl.income = nan if income_map is None else _float_or_nan(income_map.get(sid, 0.0))
            if fees is None:
                sl.fees = nan
            elif not sl.pre_start:
                sl.fees = _float_or_nan(fees.get(sid, 0.0))
            elif fees_by_pos is None:
                sl.fees = nan
            else:
                sl.fees = sum(_float_or_nan(f) for (s_, sym_), f in fees_by_pos.items()
                              if s_ == sid and sym_ not in sl.pre_start)
            sl.equity = sleeve_equity(sleeve_cash, sl.realized + sl.income, sl.unrealized) - sl.fees
            total_gross += gross
        report.gross = _json_num(total_gross)

        # -- No-row bookkeeping and exit decisions ---------------------------
        # None = the state read failed: count from nothing this cycle, but
        # never overwrite the stored history with that partial count.
        no_row_known = state["no_row"] is not None
        no_row_old = state["no_row"] or {}
        no_row_new: Dict[str, Dict[str, List[str]]] = {}
        sells: Dict[str, List[Dict[str, Any]]] = {}
        if sleeve_open_ts is None:
            logger.warning("rule-arm sleeves: sleeve entry times unreadable; no voided entry is "
                           "sold this cycle")
        for sid in held_sids:
            sl = sleeves[sid]
            inds = state["indicators"].get(sid) or {}
            for p in sl.held_longs():
                sym = str(p.symbol).upper()
                row = exit_rows.get(sym)
                # Unknown (unreadable) entry time -> not voided this cycle.
                open_ts = (sleeve_open_ts or {}).get((sid, sym))
                # Whether (and why) the entry is voided: once per position.
                void, void_err = None, None
                try:
                    void = _void_info(sl, sym, open_ts)
                except Exception as exc:  # noqa: BLE001 -- falls through to the normal exits
                    void_err = exc
                if row is None:
                    sl.held_no_row.append(sym)
                    sl.hold(HOLD_NO_ROW)
                    days = set((no_row_old.get(sid) or {}).get(sym, [])) | {session.isoformat()}
                    no_row_new.setdefault(sid, {})[sym] = sorted(days)[-30:]
                    if len(days) >= ROW_LOST_AFTER_SESSIONS:
                        sl.row_lost.append(sym)
                        logger.warning("rule-arm sleeves %s: %s has had no row for %d ET sessions "
                                       "(row_lost); still held, never sold on a missing row",
                                       sid, sym, len(days))
                    if void is not None:
                        logger.warning("rule-arm sleeves %s: voided entry %s has no row this "
                                       "cycle; held until a row exists, then sold", sid, sym)
                    continue
                # A registered voided entry is sold whatever its P&L. Its own
                # try: a failed check falls through to the normal exits.
                ex, why = None, ""
                try:
                    if void_err is not None:
                        raise void_err
                    ex = _void_exit_for(sl, p, row, void)
                    why = "voided"
                except Exception as exc:  # noqa: BLE001
                    logger.warning("rule-arm sleeves %s %s: void check failed (%s); normal exits "
                                   "apply", sid, sym, exc)
                    ex = None
                try:
                    if ex is None:
                        ex, why = _exit_for(p, row, sl.multiple, inds.get(sym))
                except Exception as exc:  # noqa: BLE001 -- unevaluated: hold, never guess
                    logger.warning("rule-arm sleeves %s %s: exit check failed (%s)", sid, sym, exc)
                    sl.hold("exit_check_error")
                    continue
                if ex is None:
                    sl.hold(why)
                    continue
                qty = float(p.qty)
                mv = _float_or_nan(getattr(p, "market_value", None))
                sl.exits.append({"symbol": sym, "close_reason": ex["close_reason"],
                                 "detail": ex["detail"]})
                sells.setdefault(sid, []).append({
                    "symbol": sym, "qty": qty, "close_reason": ex["close_reason"],
                    "price": _positive_finite(row.get("Price")),
                    "mark": abs(mv) / qty if qty else nan,
                    "pre_start": sym in sl.pre_start,
                    "ledger": slg.ledger_of(p),
                    "stop_check": bool(ex.get("stop_check")),
                    "stop_level": ex.get("stop_level"),
                    "decision_context": ex["decision_context"]})

        # The no-row state depends only on the exit decisions above: written
        # now, so a cycle that times out later still keeps it.
        if not dry_run and no_row_known and no_row_new != no_row_old and _may_persist():
            try:
                await asyncio.to_thread(_write_json_atomic, no_row_path, no_row_new)
            except Exception as exc:  # noqa: BLE001
                logger.warning("rule-arm sleeves: no-row state not written (%s)", exc)

        # -- Account state, risk machinery -----------------------------------
        # An unreadable account blocks entries only (fail closed); exits are
        # risk-reducing and still run (the risk gate passes a long SELL
        # without an account snapshot).
        account = None
        account_error: Optional[str] = None
        try:
            if not led.switched:
                account = await broker.get_account()
            elif led.entries_allowed:
                account = await led.account(slg.SLEEVES)
            else:
                account_error = led.blocked_reason or slg.SKIP_LEDGER_UNAVAILABLE
                logger.warning("rule-arm sleeves: %s; exits only this cycle", account_error)
        except Exception as exc:  # noqa: BLE001
            account_error = f"{type(exc).__name__}: {exc}"
            logger.warning("rule-arm sleeves: account unreadable (%s); exits only this cycle",
                           account_error)
        acct_equity = _float_or_nan(getattr(account, "equity", None))
        report.account_equity = _json_num(acct_equity)
        cap = cap_frac * acct_equity if (math.isfinite(acct_equity) and acct_equity > 0) else nan
        report.gross_cap = _json_num(cap)
        cash_now = _float_or_nan(getattr(account, "cash", None))
        try:
            _any_short, ft_reserve = sleeve_short_reserve(ledger_book)
        except Exception as exc:  # noqa: BLE001 -- the reserve is unknown: no entries
            ft_reserve = nan
            account_error = account_error or f"short reserve unreadable: {type(exc).__name__}: {exc}"
            logger.warning("rule-arm sleeves: forward-test short reserve unreadable (%s); exits only", exc)
        # Before the switch a sleeve buy leaves main_pipeline its 10% of the
        # account's equity in cash. On the sleeves ledger there is no
        # main_pipeline to leave it for (S3 amendment 9, operator Q4).
        reserve_frac = MAIN_PIPELINE_CASH_RESERVE_FRACTION if not led.switched else 0.0
        report.main_cash_reserve_fraction = reserve_frac
        reserve_cash = reserve_frac * acct_equity
        gross_now = total_gross
        budget: Dict[str, float] = {sid: sleeves[sid].equity - sleeves[sid].study_gross for sid in sids}
        # (sleeve id, SYMBOL) sold in full this cycle (a pre-start position
        # gone: its symbol may be bought again as a new entry).
        closed_now: Set[Tuple[str, str]] = set()

        from execution.broker_base import OrderIntent, OrderPriority, OrderSide, OrderType
        from execution.kill_switch import KillSwitchActiveError
        from execution.order_manager import OrderManager
        from execution.priority_queue import RateWindowPacer
        from execution.risk_gate import PreTradeRiskGate, RiskContext
        from execution import start_of_day_equity as sod

        risk_skip = regime_risk_skip(macro_dto)
        report.skipped_risk_checks = sorted(risk_skip)
        if not led.switched:
            om_main = OrderManager(broker, dry_run=dry_run, risk_gate=PreTradeRiskGate(),
                                   risk_skip=risk_skip)

            def _om(_ledger: str) -> Any:
                return om_main
        else:
            def _om(ledger_: str) -> Any:
                return led.order_manager(ledger_, risk_skip=risk_skip)
        # One pacer for the run, across both ledgers' gates.
        pacer = pacer if pacer is not None else RateWindowPacer(
            getattr(settings, "MAX_ORDER_RATE_PER_MIN", None))
        if deadline_s is None:
            deadline_s = _DEADLINE_FRACTION * float(
                getattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 1800) or 1800)
        sod_cache: Dict[str, Any] = {}
        entry_ledger = led.entry_ledger or slg.SLEEVES

        async def _sod() -> Any:
            if "v" not in sod_cache:
                # Same start-of-day rule as main_pipeline
                # (execution/unpriced_marks.py for a book with cost-basis marks).
                # After the switch: the sleeves ledger's own file.
                def _record():
                    if account is None:
                        return None
                    kw = {} if not led.switched else {"ledger": slg.SLEEVES}
                    return sod.for_risk_gate(account, ledger_book, now,
                                             record=bool(_may_persist()), **kw)

                sod_cache["v"] = await asyncio.to_thread(_record)
            return sod_cache["v"]

        halted = {"on": False}
        # Set once an order wait ran into the deadline: the rest are deferred
        # even if the (injectable) clock has not caught up.
        out_of_time = {"on": False}

        def _remaining() -> float:
            return float(deadline_s) - (clock() - t0)

        async def _stop_reason() -> Optional[str]:
            if halted["on"]:
                return SKIP_KILL_SWITCH
            if not _may_persist():
                return SKIP_ABANDONED
            if out_of_time["on"] or _remaining() < 0:
                return SKIP_DEFERRED
            if not await _wall_open():
                return SKIP_MARKET_CLOSED
            return None

        def _note(sl: _Sleeve, row: Dict[str, Any], status: str, error: Optional[str]) -> None:
            sl.orders.append({**row, "status": status, "error": error})
            if status == "deferred":
                report.deferred += 1

        async def _send(sl: _Sleeve, sym: str, side: str, qty: float, px: float,
                        ctx: Optional[Dict[str, Any]], old_quote_ok: bool = False,
                        ledger: Optional[str] = None) -> Any:
            ledger = ledger or (slg.MAIN if not led.switched else entry_ledger)
            # A legacy exit on main after the switch: that sleeve's main rows,
            # no account snapshot (only risk-increasing orders need one).
            legacy_main = led.switched and ledger == slg.MAIN
            intent = OrderIntent(
                strategy_id=sl.strategy_id, symbol=sym,
                side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
                qty=qty, order_type=OrderType.MARKET,
                priority=OrderPriority.URGENT if side == "sell" else OrderPriority.NORMAL,
                target_qty=qty, allow_short=False,
            )
            intent.experiment_arm = sl.experiment_arm
            intent.decision_context = ctx
            if ext is not None:
                # LIMIT a buffer through the touch (``px``: ask BUY / bid SELL;
                # a SELL here is always an exit: the wider exit buffer, off a
                # bid re-read right before submission).
                intent.order_type = OrderType.LIMIT
                intent.limit_price = eq.ext_limit_price(side.upper(), px, exit=(side == "sell"))
                # A triggered ATR stop may fill on the session's standing
                # (older) quote, as main_pipeline's (operator 2026-11-25).
                intent.ext_old_quote_exit = bool(old_quote_ok and side == "sell")
            # The known session (the fill is tagged with it).
            intent.session = ext or "regular"
            start_eq = None if legacy_main else await _sod()
            # The rate-limit wait is bounded by what is left of the deadline:
            # past it the order is deferred (not sent), never sent late.
            left = _remaining()
            if left <= 0:
                out_of_time["on"] = True
                raise _Deferred("step deadline reached before the order's rate slot")
            try:
                await asyncio.wait_for(pacer.wait_for_slot(), timeout=left)
            except asyncio.TimeoutError:
                out_of_time["on"] = True
                raise _Deferred("step deadline reached waiting for the order's rate slot") from None
            # Re-checked after the last await before submission: a cycle
            # abandoned during the rate wait places nothing more.
            if not _may_persist():
                raise _Abandoned("cycle abandoned waiting for the order's rate slot")
            at = _wall_now()
            risk_ctx = RiskContext(
                macro=macro_dto,
                open_positions=[p for p in sl.positions if not led.switched or slg.ledger_of(p) == ledger],
                account=None if legacy_main else account,
                current_prices={sym: px} if math.isfinite(px) else {},
                start_of_day_equity=start_eq, timestamp=at, is_premium_sell_strategy=False,
                paper_session=ext,
            )
            return await _om(ledger).submit_order_with_idempotency(
                intent, timestamp=slg.coid_timestamp(at, ledger), risk_context=risk_ctx)

        def _fill(res: Any, fallback_px: float) -> Tuple[float, float, str]:
            status = str(getattr(getattr(res, "status", None), "value", "") or "").lower()
            filled = _float_or_nan(getattr(res, "filled_qty", 0.0) or 0.0)
            fpx = _float_or_nan(res.filled_avg_price) if getattr(res, "filled_avg_price", None) else fallback_px
            return filled, fpx, status

        # -- Exits first ------------------------------------------------------
        # A symbol whose fresh exit bid could not be had this cycle (timeout,
        # failure, unusable quote) is not asked again for the next sleeve
        # holding it: one hung FMP read must not cost every sleeve its wait.
        exit_bid_failed: Dict[Tuple[str, bool], Optional[str]] = {}

        def _old_ok(o: Mapping[str, Any]) -> bool:
            # A triggered ATR stop may fill on the session's standing quote.
            return (o.get("close_reason") == STOP_ATR_CLOSE_REASON
                    and bool(getattr(settings, "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", False)))
        for sid in order:
            sl = sleeves[sid]
            for o in sells.get(sid, []):
                base = {"symbol": o["symbol"], "side": "sell", "qty": o["qty"],
                        "close_reason": o["close_reason"]}
                if led.switched:
                    base["ledger"] = o["ledger"]
                why = await _stop_reason()
                if why is not None:
                    _note(sl, base, "deferred" if why == SKIP_DEFERRED else "skipped",
                          _DEFERRED_MSG if why == SKIP_DEFERRED else why)
                    continue
                px = o["price"] if o["price"] is not None else nan
                old_ok = ext is not None and _old_ok(o)
                if ext is not None:
                    # A fresh bid right before submission (the prefetched one
                    # may be minutes old, or unusable for a stop judged on its
                    # stop-check bid); none usable: not sent, retried.
                    if not math.isfinite(px) and not o.get("stop_check"):
                        # No prefetched bid and not a stop-check stop: not
                        # sent, exactly as main_pipeline skips such an exit.
                        _lim, _bid, _why = None, None, ext_bid_reason.get(o["symbol"]) or eq.EXT_NOT_FETCHED
                    elif (o["symbol"], old_ok) in exit_bid_failed:
                        _lim, _bid, _why = None, None, exit_bid_failed[(o["symbol"], old_ok)]
                    else:
                        _lim, _bid, _why = await asyncio.to_thread(
                            eq.fresh_exit_limit, quote_book, o["symbol"], not_before=nb,
                            force_refresh=bool(o.get("stop_check")),
                            old_quote_ok=old_ok)
                        if _lim is None:
                            exit_bid_failed[(o["symbol"], old_ok)] = _why
                    _is_stop = o.get("close_reason") == STOP_ATR_CLOSE_REASON
                    _lvl = _positive_finite(o.get("stop_level")) if _is_stop else None
                    if _lim is not None and _is_stop and _lvl is None:
                        # An extended-session ATR stop with no finite stop level
                        # cannot be re-checked against the submission bid: held,
                        # re-checked next cycle (fail closed, as main_pipeline).
                        _lim, _why = None, "stop_not_confirmed"
                    if _lim is not None and _lvl is not None and _bid is not None and _bid > _lvl:
                        # Triggered on an older bid; the submission bid (fresh or
                        # standing) is back above the stop: held (as main_pipeline).
                        _lim, _why = None, "stop_not_confirmed"
                    if _lim is None:
                        _note(sl, base, "skipped", _why)
                        continue
                    px = _bid
                try:
                    res = await _send(sl, o["symbol"], "sell", o["qty"], px, o["decision_context"],
                                      old_quote_ok=old_ok, ledger=o["ledger"])
                    _note(sl, base, res.status.value, res.error_message)
                    filled, fpx, status = _fill(res, px)
                    if status in ("filled", "partially_filled") and math.isfinite(filled) \
                            and filled > 0 and math.isfinite(fpx):
                        credit = filled * fpx * (1.0 - SHORT_COLLATERAL_CUSHION)
                        # A legacy exit on main credits main's cash, not the
                        # sleeves ledger's (the arm's budget still gets it).
                        if not led.switched or o["ledger"] == slg.SLEEVES:
                            cash_now += credit
                        if not o["pre_start"]:
                            # An earlier arm's position was never in the arm's
                            # budget: its proceeds are not the arm's either.
                            budget[sid] += credit
                        if math.isfinite(o["mark"]):
                            gross_now -= filled * o["mark"]
                        if filled >= o["qty"] * (1.0 - 1e-9):
                            closed_now.add((sid, o["symbol"]))
                except _Deferred:
                    _note(sl, base, "deferred", _DEFERRED_MSG)
                except _Abandoned:
                    _note(sl, base, "skipped", SKIP_ABANDONED)
                except KillSwitchActiveError as exc:
                    logger.critical("rule-arm sleeves %s: kill switch active (%s)", sid, exc)
                    _note(sl, base, "kill_switch", str(exc))
                    halted["on"] = True
                except Exception as exc:  # noqa: BLE001 - one order never stops the rest
                    logger.error("rule-arm sleeves %s %s: sell failed: %s", sid, o["symbol"], exc)
                    _note(sl, base, "error", str(exc))

        # -- Entries ----------------------------------------------------------
        quotes: Dict[str, float] = {}
        quote_fn = getattr(broker, "get_live_quote_price", None)

        quote_reasons: Dict[str, Optional[str]] = {}

        async def _quote(sym: str) -> float:
            if sym not in quotes and ext is not None:
                # Extended session: the shared book's ask (the BUY fill price).
                try:
                    # Memo only (prefetched with the held names): no FMP call here.
                    q, why = quote_book.peek(sym, not_before=nb)
                except Exception as exc:  # noqa: BLE001 -- no quote, no buy
                    q, why = None, eq.EXT_FETCH_FAILED
                    logger.debug("rule-arm sleeves: extended quote for %s failed (%s)", sym, exc)
                quotes[sym] = float(q.ask) if q is not None else nan
                quote_reasons[sym] = why
            if sym not in quotes:
                px = nan
                if quote_fn is not None:
                    try:
                        px = _float_or_nan(await quote_fn(sym))
                    except Exception as exc:  # noqa: BLE001 -- no quote, no buy
                        logger.debug("rule-arm sleeves: quote for %s failed (%s)", sym, exc)
                quotes[sym] = px if (math.isfinite(px) and px > 0) else nan
            return quotes[sym]

        max_w = getattr(settings, "MAX_POSITION_WEIGHT", None)
        kill_known = entry_candidates.get("kill_switch_active") \
            if isinstance(entry_candidates, Mapping) else None
        from execution.entry_rule_arms import ArmState, plan_entry_arm_legs
        from execution.paper_entry_rules import UNKNOWN_SECTOR, row_sector

        # Run sleeves whose entry phase is evaluated this cycle ->
        # {"attempted": n, "entry_reason": the study's gate reason or None}:
        # one cycle_ran row each in the capacity log (the read's coverage
        # check and the denominator of its capacity-skip share).
        evaluated: Dict[str, Dict[str, Any]] = {}
        study_inputs: Dict[str, Dict[str, Any]] = {}
        # The shadow ledger (read only), opened at most once per run and only
        # when a study evaluates candidates. Called from the to_thread hops
        # below, one at a time.
        shadow_holder: Dict[str, Any] = {"store": shadow_store}

        def _shadow() -> Any:
            if shadow_holder["store"] is None:
                from data.rule_shadow_store import RuleShadowStore

                shadow_holder["store"] = RuleShadowStore(readonly=True)
            return shadow_holder["store"]

        def _evaluated(shadow_ctrl_: Mapping[str, Set[datetime]]) -> Optional[Dict[str, Set[datetime]]]:
            """The evaluated cycles (capacity log) for these open control
            legs only: the sessions they were opened in onward, their
            decision times (off the event loop: called through to_thread)."""
            from execution.rule_shadow import _et_date

            wanted = {t for tss in shadow_ctrl_.values() for t in tss}
            if not wanted:
                return {}
            return _evaluated_decisions(state_dir / CAPACITY_FILENAME,
                                        since_session=min(_et_date(t) for t in wanted), wanted=wanted)
        blocked = (ENTRY_DISABLED if not entries_enabled
                   else ENTRY_ACCOUNT_UNAVAILABLE if account_error is not None else None)
        if not entries_enabled:
            report.reason = ENTRY_DISABLED
        # Studies whose shadow read is frozen: exits only (file reads, so off
        # the event loop).
        read_frozen = await asyncio.to_thread(_read_frozen_ids, active)
        for st in active:
            info: Dict[str, Any] = {"paused": None, "entry_reason": None, "candidates": 0,
                                    "decided_at": None, "cycle_block": None,
                                    "entry_count_unavailable": False,
                                    "sizing_only_arms": sorted(sizing_only_arms(st)),
                                    "main_open_source": None, "control_mirrored": None,
                                    "represented_by_arm": None}
            report.studies[st.study_id] = info
            if blocked is not None:
                # Entries were not evaluated (off, or the account is unknown):
                # no cycle_ran row, so the read counts this as not covered.
                info["entry_reason"] = blocked
                if account_error is not None and entries_enabled:
                    info["account_error"] = account_error
                continue
            if st.study_id in read_frozen:
                info["settling"] = ENTRY_READ_FROZEN
                info["entry_reason"] = ENTRY_READ_FROZEN
                logger.info("rule-arm sleeves %s: shadow read frozen; exits only (no new entries)",
                            st.study_id)
                continue
            why = pause_reason(st)
            if why is not None:
                info["paused"] = why
                info["entry_reason"] = f"{ENTRY_PAUSED}:{why}"
                logger.warning("rule-arm sleeves %s: paused (%s); exits only this cycle",
                               st.study_id, why)
                continue
            reason, decided, cands = _candidate_gate(st, entry_candidates, now)
            info["candidates"] = len(cands)
            info["decided_at"] = decided.isoformat() if decided is not None else None
            if reason is not None:
                info["entry_reason"] = reason
                # The sleeves ran with nothing to evaluate (no, stale or
                # malformed candidates): recorded with the reason, so the read
                # can tell "ran, nothing wanted" from "did not run".
                for arm in st.arm_ids:
                    sid_ = rule_arm_id(st.study_id, arm)
                    if sid_ in sleeves and sleeves[sid_].mode == SLEEVE_RUN:
                        evaluated[sid_] = {"attempted": 0, "entry_reason": reason,
                                           "decided_at": decided.isoformat() if decided else None}
                continue
            main_open, source = _main_open_at_start(entry_candidates, state["main_open_ts"], decided)
            info["main_open_source"] = source
            from execution.rule_studies import study_starts_at

            # The study's start instant: a re-base cutoff can fall inside this
            # session, and everything before it belongs to the earlier arms.
            st_start = study_starts_at(st)
            main_buys = None if state["buys_today"] is None else \
                state["buys_today"].get(PIPELINE_STRATEGY_ID, [])
            # Live's BUYs earlier this session, from the study start on: a buy
            # before the start instant (a re-base cutoff mid-session) is a
            # pre-study entry, as the shadow classifies it
            # (rule_shadow._pre_study_open_symbols): it seeds the sector caps
            # while held (main_open) but uses no arm's daily slot.
            exog_today = None if main_buys is None else {
                sym for sym, ts in main_buys
                if (_utc(ts) is not None and st_start <= _utc(ts) < decided)}
            ctrl_sid = rule_arm_id(st.study_id, st.control_arm)
            ctrl_buys = None if state["buys_today"] is None else [
                (sym, ts) for sym, ts in state["buys_today"].get(ctrl_sid, [])
                if not _before(ts, st_start)]
            try:
                shadow_ctrl, post_start = await asyncio.to_thread(
                    _seed_reads, _shadow, st, entry_candidates, main_open,
                    state["main_open_ts"], store, decided, _shadow_cycle_start(now, decided))
            except Exception as exc:  # noqa: BLE001 -- unknown: capped non-control arms open nothing
                logger.warning("rule-arm sleeves %s: shadow control legs unreadable (%s); capped "
                               "non-control arms open nothing this cycle", st.study_id, exc)
                shadow_ctrl, post_start = None, set()
            # Sleeve A's own part (its longs and BUYs today): represented for
            # every arm, since all of a study's sleeves are evaluated in the
            # same cycles A mirrors live in.
            base = _control_mirrored(sleeves.get(ctrl_sid), ctrl_buys, set())
            # A shadow control leg represents a name for arm X only if X's
            # entries evaluated the decision that opened it (X's cycle_ran row
            # for that decided_at): the shadow also opens legs in cycles the
            # sleeves never evaluated (a closing-bell straddle, the flag off,
            # the account unreadable, a timeout before entries).
            ev_by_sid = None
            if shadow_ctrl:
                try:
                    ev_by_sid = await asyncio.to_thread(_evaluated, shadow_ctrl)
                except Exception as exc:  # noqa: BLE001 -- unknown: fail closed
                    logger.warning("rule-arm sleeves: capacity log unreadable (%s)", exc)
                    ev_by_sid = None
                if ev_by_sid is None:
                    logger.warning("rule-arm sleeves %s: evaluated cycles unknown; capped "
                                   "non-control arms open nothing this cycle", st.study_id)
            elif shadow_ctrl is not None:
                ev_by_sid = {}
            mirrored = (None if base is None or shadow_ctrl is None
                        else base | set(shadow_ctrl))
            info["control_mirrored"] = None if mirrored is None else sorted(mirrored)
            by_arm: Dict[str, Optional[Set[str]]] = {}
            for arm in st.arm_ids:
                if arm == st.control_arm:
                    continue
                if base is None or shadow_ctrl is None or ev_by_sid is None:
                    by_arm[arm] = None
                    continue
                seen = ev_by_sid.get(rule_arm_id(st.study_id, arm), set())
                by_arm[arm] = base | {s for s, tss in shadow_ctrl.items() if tss & seen}
            info["represented_by_arm"] = {a: (None if v is None else sorted(v)) for a, v in by_arm.items()}
            study_inputs[st.study_id] = {"study": st, "decided": decided, "cands": cands,
                                         "main_open": main_open, "exog_today": exog_today,
                                         "by_arm": by_arm, "post_start": post_start,
                                         "info": info}

        try:
            for sid in order:
                sl = sleeves[sid]
                if sl.mode != SLEEVE_RUN:
                    continue
                inp = study_inputs.get(sl.study_id)
                if inp is None:
                    continue
                st, decided, cands, info = inp["study"], inp["decided"], inp["cands"], inp["info"]
                ev = evaluated.setdefault(sid, {"attempted": 0, "entry_reason": None,
                                                "decided_at": decided.isoformat()})
                sl.entries_allowed = True
                prof = st.entry_profiles.get(sl.arm)
                ctrl = st.entry_profiles.get(st.control_arm)
                # The arm's own state from its study start on, as the shadow's
                # arm state (arm_states_from_legs): BUYs, stop-outs and
                # holdings of entries made before it are an earlier arm's.
                sl_start = starts.get(sid)
                own_buys = None if state["buys_today"] is None else [
                    (sym, ts) for sym, ts in state["buys_today"].get(sid, [])
                    if not _before(ts, sl_start)]
                cooled = None if state["cooldown"] is None else {
                    sym for sym, ets in state["cooldown"].get(sid, []) if not _before(ets, sl_start)}
                daily_on = bool(prof is not None and prof.max_new_entries_per_day)
                sector_on = bool(prof is not None and prof.max_positions_per_sector)
                # The control arm (A) is seeded with main_pipeline's whole book
                # (its open names in the sector cap, its earlier BUYs today in the
                # daily cap), so A mirrors live. Every other arm gets the part of
                # that book the study does not already represent (as the shadow's
                # _pre_study_open_symbols): every pre-study (or unresolved) name,
                # plus the post-start names the control arm does not stand for
                # FOR THIS ARM (`mirrored`: sleeve A's longs and BUYs today, and
                # the shadow's control legs open at cycle start whose decision
                # this arm's entries evaluated) -- entries this arm never saw.
                # They count in its caps as they do in live's; a represented
                # name is never counted again: the arm holds its own copy or
                # refused it.
                is_ctrl = sl.arm == st.control_arm
                mirrored = None if is_ctrl else inp["by_arm"].get(sl.arm)
                if is_ctrl:
                    pre_open, exog = inp["main_open"], inp["exog_today"]
                else:
                    represented = (None if mirrored is None
                                   else mirrored & set(inp["post_start"]))
                    pre_open = (None if inp["main_open"] is None or represented is None
                                else set(inp["main_open"]) - represented)
                    # exog_today holds only live's BUYs from the study start on
                    # (a re-base instant can split the session: earlier BUYs
                    # are pre-study and were left out above).
                    exog = (None if inp["exog_today"] is None or mirrored is None
                            else set(inp["exog_today"]) - mirrored)
                # Unknown inputs an arm's rules need -> that arm opens nothing.
                state_ok = (cooled is not None
                            and not (daily_on and (own_buys is None or exog is None))
                            and not (sector_on and pre_open is None))
                held_now = {str(p.symbol).upper() for p in sl.held_longs()}
                # A position from before the study start is no arm state (not
                # held for already_open, not in the sector cap), but while it
                # is still held a buy of the same name would average into it.
                open_syms = held_now - sl.pre_start
                old_held = {s_ for s_ in held_now & sl.pre_start if (sid, s_) not in closed_now}
                today_syms = {sym for sym, _ts in (own_buys or [])}
                entries_today = len(own_buys or [])
                inds = state["indicators"].get(sid) or {}
                my_rows: Dict[str, Mapping[str, Any]] = dict(rows)
                for sym in open_syms:
                    row = my_rows.get(sym)
                    if row is not None and row_sector(row) != UNKNOWN_SECTOR:
                        continue
                    rec = inds.get(sym) if isinstance(inds.get(sym), Mapping) else {}
                    if rec.get("sector"):
                        my_rows[sym] = {**(dict(row) if row is not None else {}), "sector": rec["sector"]}
                by_sym = {str((c or {}).get("symbol") or "").strip().upper(): c
                          for c in cands if isinstance(c, Mapping)}
                one = _one_arm_study(st, sl.arm)
                accepted: List[str] = []
                dropped: Dict[str, str] = {}
                # Each passed-over candidate keeps the reason it had when the
                # walk reached it (as live's sequential chain records it), not
                # the end-of-cycle reason a later re-plan would give it.
                fixed: Dict[str, str] = {}

                def _fix(pl: Any, upto: Optional[str]) -> None:
                    for s_, why_ in (pl.decisions.get(sl.arm) or {}).items():
                        if s_ == upto:
                            break
                        if why_ is not None and s_ not in fixed and s_ not in dropped \
                                and s_ not in accepted:
                            fixed[s_] = why_

                stopped: Set[str] = set()

                def _stop_rest(legs_: Sequence[Mapping[str, Any]], why_: str) -> None:
                    for lg in legs_:
                        if lg["symbol"] in stopped:
                            continue
                        stopped.add(lg["symbol"])
                        _note(sl, {"symbol": lg["symbol"], "side": "buy", "qty": None,
                                   "weight": lg.get("weight")},
                              "deferred" if why_ == SKIP_DEFERRED else "skipped",
                              _DEFERRED_MSG if why_ == SKIP_DEFERRED else why_)
                        sl.skip(why_)

                plan = None
                try:
                    while True:
                        arm_state = {}
                        if state_ok:
                            arm_state[sl.arm] = ArmState(
                                open_symbols=frozenset(open_syms | set(accepted)),
                                entries_today=entries_today + len(accepted),
                                cooldown_symbols=frozenset(cooled or ()),
                                today_symbols=frozenset(today_syms | set(accepted)))
                        plan = plan_entry_arm_legs(
                            one, [c for c in cands if str((c or {}).get("symbol") or "").strip().upper()
                                  not in dropped],
                            arm_state, decided_at=decided, cycle_id=cycle_id,
                            pre_study_open_symbols=pre_open or (),
                            exogenous_entries_today=exog or (),
                            rows_by_symbol=my_rows, max_position_weight=max_w,
                            live_regime_floor=_live_paper_floor(ctrl),
                            kill_switch_active=kill_known,
                        )
                        info["cycle_block"] = plan.cycle_block
                        info["entry_count_unavailable"] = bool(plan.entry_count_unavailable)
                        if plan.error is not None:
                            info["entry_reason"] = f"{ENTRY_PLAN_ERROR}:{plan.error}"
                            break
                        legs = [lg for lg in plan.legs if lg["symbol"] not in accepted and lg["symbol"] not in dropped]
                        if not legs:
                            break
                        if sl.mark_estimated or not (math.isfinite(sl.equity) and sl.equity > 0) or scale is None:
                            why = (SKIP_MARK_ESTIMATED if sl.mark_estimated
                                   else SKIP_SCALE_UNMEASURED if scale is None else SKIP_EQUITY_UNMEASURED)
                            for lg in legs:
                                dropped[lg["symbol"]] = why
                            continue
                        why = await _stop_reason()
                        if why is not None:
                            _stop_rest(legs, why)
                            break
                        leg = legs[0]
                        sym = leg["symbol"]
                        _fix(plan, sym)
                        if sym in old_held:
                            dropped[sym] = SKIP_PRE_START_HELD
                            continue
                        weight = _positive_finite(leg.get("weight"))
                        if weight is None:
                            dropped[sym] = SKIP_WEIGHT_UNMEASURED
                            continue
                        quote = await _quote(sym)
                        if not math.isfinite(quote):
                            # Extended session: the book's own reason
                            # (e.g. ext_spread_too_wide), else unmeasured.
                            dropped[sym] = quote_reasons.get(sym) or SKIP_QUOTE_UNMEASURED
                            continue
                        # A FIXED base (not the sleeve's drifting equity): the same
                        # decision is the same size in every sleeve, so the arms stay
                        # comparable; the sleeve's own equity still caps its gross.
                        qty = _qty(scale * weight * sleeve_cash / quote)
                        if qty <= 0:
                            dropped[sym] = SKIP_QTY_ZERO
                            continue
                        cost = qty * quote
                        need = cost * (1.0 + SHORT_COLLATERAL_CUSHION)
                        avail = cash_now - ft_reserve
                        if not (math.isfinite(budget[sid]) and cost <= budget[sid] + 1e-9):
                            dropped[sym] = SKIP_SLEEVE_CASH
                            continue
                        if not math.isfinite(cap) or not math.isfinite(gross_now):
                            dropped[sym] = SKIP_GROSS_UNKNOWN
                            continue
                        if gross_now + cost > cap + 1e-9:
                            dropped[sym] = SKIP_GROSS_CAP
                            continue
                        if not (math.isfinite(avail) and need <= avail):
                            dropped[sym] = SKIP_ACCOUNT_CASH
                            continue
                        if not (math.isfinite(reserve_cash) and avail - need >= reserve_cash):
                            dropped[sym] = SKIP_MAIN_CASH_RESERVE
                            continue
                        row = rows.get(sym) or {}
                        ctx = _entry_context(row, sl, leg, by_sym.get(sym, {}), weight=weight, scale=scale,
                                             quote=quote, decided_at=decided, macro_dto=macro_dto,
                                             sleeve_cash=sleeve_cash)
                        base = {"symbol": sym, "side": "buy", "qty": qty, "weight": weight, "quote": quote}
                        if led.switched:
                            base["ledger"] = entry_ledger
                        try:
                            res = await _send(sl, sym, "buy", qty, quote, ctx)
                            _note(sl, base, res.status.value, res.error_message)
                            filled, fpx, status = _fill(res, quote)
                            has_fill = math.isfinite(filled) and filled > 0
                            if status in _OK_STATUSES or has_fill:
                                spent = max(cost, (filled if has_fill else 0.0) * fpx)
                                spent = spent if math.isfinite(spent) else float("inf")
                                cash_now -= spent
                                budget[sid] -= spent
                                gross_now += spent
                                accepted.append(sym)
                            else:
                                dropped[sym] = _gate_reason(res)
                        except _Deferred:
                            # The deadline ran out waiting for this order's rate slot:
                            # it and the rest of the arm's legs are deferred.
                            _stop_rest(legs, SKIP_DEFERRED)
                            break
                        except _Abandoned:
                            # The cycle was abandoned during the wait: it and the
                            # rest of the arm's legs are not sent.
                            _stop_rest(legs, SKIP_ABANDONED)
                            break
                        except KillSwitchActiveError as exc:
                            logger.critical("rule-arm sleeves %s: kill switch active (%s)", sid, exc)
                            _note(sl, base, "kill_switch", str(exc))
                            halted["on"] = True
                            dropped[sym] = SKIP_KILL_SWITCH
                        except Exception as exc:  # noqa: BLE001 - one order never stops the rest
                            logger.error("rule-arm sleeves %s %s: buy failed: %s", sid, sym, exc)
                            _note(sl, base, "error", str(exc))
                            dropped[sym] = SKIP_ORDER_ERROR
                finally:
                    # Counted even when the walk was cut short: every leg the
                    # planner wanted, accepted or not (the capacity share's base).
                    ev["attempted"] = len(set(accepted) | set(dropped) | stopped)
                    # Why each candidate opened nothing: its reason when the walk
                    # passed it (the rest from the last plan), every drop, and the
                    # planner's symbol-less counts (duplicates, bad rows).
                    if plan is not None and plan.error is None:
                        _fix(plan, None)
                        decs = plan.decisions.get(sl.arm) or {}
                        for r, n in (plan.skipped.get(sl.arm) or {}).items():
                            extra = n - sum(1 for w in decs.values() if w == r)
                            sl.skip(r, max(0, extra))
                    for r in list(fixed.values()) + list(dropped.values()):
                        sl.skip(r)
        finally:
            # The capacity log, flushed even when the loop above was cut short
            # (deadline, stop, an unexpected error): behind may_persist, never
            # on a dry run. One cycle_ran row per evaluated run sleeve plus a
            # row per capacity reason with a non-zero count.
            if not dry_run and evaluated and _may_persist():
                at_iso = _wall_now().isoformat()
                cap_rows: List[Dict[str, Any]] = []
                for sid in order:
                    if sid not in evaluated:
                        continue
                    cap_rows.append({"session_date": session.isoformat(), "strategy_id": sid,
                                     "ledger": entry_ledger,
                                     "reason": CYCLE_RAN_REASON, "count": 0,
                                     "attempted": int(evaluated[sid]["attempted"]),
                                     "entry_reason": evaluated[sid]["entry_reason"],
                                     "decided_at": evaluated[sid].get("decided_at"),
                                     "cycle_id": cycle_id, "recorded_at": at_iso})
                    for r, n in sorted(sleeves[sid].skips.items()):
                        if r in CAPACITY_REASONS and n > 0:
                            cap_rows.append({"session_date": session.isoformat(), "strategy_id": sid,
                                             "ledger": entry_ledger,
                                             "reason": r, "count": int(n), "cycle_id": cycle_id,
                                             "recorded_at": at_iso})
                try:
                    await asyncio.to_thread(_append_jsonl, state_dir / CAPACITY_FILENAME, cap_rows)
                except Exception as exc:  # noqa: BLE001 -- flagging never blocks the cycle
                    logger.warning("rule-arm sleeves: capacity log not written (%s)", exc)

        report.ran = True
        _fill_report(report, sleeves, order)
        n_sent = sum(1 for s in report.sleeves for r in s["orders"]
                     if r["status"] not in ("skipped", "deferred"))
        logger.info("rule-arm sleeves: %d sleeves, %d orders submitted, %d deferred (session %s)",
                    len(sids), n_sent, report.deferred, session)
        return report
    except Exception as exc:  # noqa: BLE001 - never crash the cycle
        logger.error("rule-arm sleeves failed: %s", exc, exc_info=True)
        report.ran = False
        report.reason = f"failed: {type(exc).__name__}: {exc}"
        return report


def _fill_report(report: RuleArmSleeveReport, sleeves: Mapping[str, _Sleeve],
                 sids: Iterable[str]) -> None:
    for sid in sids:
        sl = sleeves[sid]
        est = sl.mark_estimated
        report.sleeves.append({
            "strategy_id": sid, "study": sl.study_id, "arm": sl.arm,
            "experiment_arm": sl.experiment_arm, "sleeve": sl.mode,
            "entries_allowed": sl.entries_allowed,
            "sleeve_equity": None if est else _json_num(sl.equity),
            "realized_pnl": _json_num(sl.realized),
            "income_pnl": _json_num(sl.income),
            "unrealized_pnl": None if est else _json_num(sl.unrealized),
            "open_entry_fees": _json_num(sl.fees), "gross": _json_num(sl.gross),
            "held": sorted(str(p.symbol).upper() for p in sl.held_longs()),
            "held_no_row": sorted(sl.held_no_row), "row_lost": sorted(sl.row_lost),
            "exits": list(sl.exits), "orders": list(sl.orders),
            "skips": dict(sorted(sl.skips.items())),
            "capacity_skips": {r: n for r, n in sorted(sl.skips.items()) if r in CAPACITY_REASONS},
            "holds": dict(sorted(sl.holds.items())),
        })
