"""Entry-rule study arms (S3): which BUY candidates each arm would enter.

Design: ``.claude/s3_entry_rule_arms_implementation_plan.md`` ("Arms", "How it
works"). Pure and deterministic: no I/O, no settings writes, never raises.

Input is the cycle's main_pipeline BUY candidates as the entry-decision
recorder kept them (``data/entry_decision_store.py::EntryDecision`` fields, in
the live loop's processing order: ``main_orchestrator._publish_entry_candidates``).
For every arm of a ``kind="entry"`` study (``execution/rule_studies.py``,
:class:`~execution.rule_studies.EntryArmProfile`) the candidates are walked in
that order and each one is decided in the live chain's order:

1. **What every arm shares, as recorded live.** A candidate the live loop
   skipped for a reason the arms do not vary (stop cooldown, earnings
   blackout, a global rule failure, kill switch, ``cycle_error``, a risk-gate
   or broker reject, ``unsizable``, ``kelly_nonpositive``, the probe being
   withheld, sleeve-short cash, ...) opens no leg in ANY arm: counted as
   ``live:<reason>``. The arms vary only the last two rules of the live chain
   (run-up, then caps), so a candidate the live loop stopped at one of those
   already passed every shared rule before it. On top of the live cooldown,
   each arm keeps its OWN stop re-entry cooldown: a symbol whose leg in that
   arm closed on the ATR stop inside the live
   ``PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS`` window (counted like the live
   rule, from the start of the ET day N days back) is skipped as
   ``stop_reentry_cooldown`` in that arm (:attr:`ArmState.cooldown_symbols`).
   An arm-only leg has no live stop record, so without this an arm would
   re-buy its own stopped name the next cycle. For arm A it is redundant
   with the live cooldown when A agrees with live.

   **Cycle-wide blocks.** Some live blocks apply to every BUY of the cycle
   but surface only on the candidates that reached them: the kill switch, a
   ``cycle_error`` abort, an account-level risk-gate check such as
   ``daily_loss_limit``, and an attempted BUY failing at the broker or on
   cash (``submit_error``, ``order_error``, ``sleeve_short_cash``,
   ``rejected:<status>``: in a broker or quote outage every live BUY fails
   so). A ``stale_quote`` reject (one symbol's quote too old) is per symbol:
   every arm skips that name as ``live:stale_quote`` and the cycle is not
   blocked, unless two or more distinct symbols were rejected for a stale
   quote this cycle, which reads as a quote-feed outage and blocks as
   ``live:stale_quote`` (S3 amendment 5). In the pre/post paper sessions
   the live skip is the quote book's own reason (``ext_*``), per symbol,
   except that two or more distinct symbols with a vendor-outage reason
   (``ext_fetch_failed`` / ``ext_fmp_unavailable``) block the cycle as
   ``live:ext_quote_outage``. An *arm-only* entry (a candidate the live loop did
   NOT take) never reached them. So whenever the cycle shows one, every
   arm-only entry is withheld in every arm as ``cycle_blocked:<cause>``
   (:func:`cycle_block_reason`). The risk-gate checks are split into
   :data:`ACCOUNT_LEVEL_RISK_CHECKS` and :data:`PER_ORDER_RISK_CHECKS`; an
   unlisted check counts as account level. The cycle's kill-switch state
   (``kill_switch_active``) must be known: missing or None blocks the same
   way (fail closed). Candidates the live loop took still enter, so arm A
   keeps reproducing live.
2. **Run-up** (:func:`execution.paper_entry_rules.runup_reason`) at the arm's
   ``max_runup_20d`` on the recorded ``roc_20``; an arm with the cap off
   ignores it. An unmeasured ``roc_20`` withholds (the live rule fails closed).
3. **Caps** (:class:`execution.paper_entry_rules.EntryBudget`, the live class):
   the daily count is the arm's own legs opened this ET session; the
   per-sector count is the arm's own open legs plus main_pipeline's real open
   positions entered before the study started, with each open symbol's
   sector read from this cycle's dashboard rows (``UNKNOWN`` without one), as
   the live budget does. A leg opened this cycle spends the budget, so caps
   are path-dependent in candidate order. A live ``entry_count_unavailable``
   on ANY candidate of the cycle (the live loop could not count today's
   fills) withholds every candidate in every arm whose daily cap is on (fail
   closed, checked right after the shared rules) and does not apply to an
   arm without one.
4. **Measured inputs.** No usable entry price (below), or no measured
   weight, opens nothing (CONSTRAINT #4).

**Entry price.** A candidate the live loop TOOK with a finite positive
recorded ``fill_price`` opens its leg, in every arm that takes it, at that
fill, so arm A's ATR stop is anchored where live's is (the live stop is
anchored on the position's average fill, not on the decision quote). Every
other entry (arm-only entries, and a taken one whose fill is unrecorded, e.g.
an order accepted but not yet filled) opens at the recorded
``decision_price``: an arm-only entry never reached the broker, so its fill
is unknowable and the decision quote is the honest stand-in.
5. **Regime veto** (arms with ``regime_veto`` only): ``rule_regime`` naming a
   veto (``macro_kill_switch``/``hmm_regime``) or an unjudgeable verdict
   (``unavailable``/``error``/``not_evaluated``/missing) withholds; ``None``
   and ``"off"`` pass. Checked after the caps, like the live risk gate at
   submission, and like it never spends a cap slot.

**Weight.** The recorded ``effective_weight`` (the weight the live order was
sized at); for a candidate the live loop withheld before sizing, the raw
``kelly_target`` when it is finite and > 0 (the live loop sizes such a BUY at
exactly its Kelly Target), else the in-memory ``would_be_weight`` the live
loop attaches to a BUY it withheld at run-up or caps
(``main_orchestrator._would_be_weight``: its Kelly Target, else the paper
probe weight it would have been sized at). The probe's gross budget is not
re-simulated for that fallback, so an arm that enters more probe-sized names
than live did is not held to the gross cap live would have applied. Only a
candidate with none of the three measured opens no leg
(``weight_unmeasured``). The arm's regime level rescales it:
``weight x max(arm_floor, p) / live_multiplier``, where ``live_multiplier``
is the recorded ``regime_multiplier`` (else ``max(live_floor, p)``) and ``p``
is the recorded HMM risk-on probability; with ``p`` unmeasured, a live
multiplier above the live floor IS ``p``, and one at the floor means
``p <= live_floor``, so an arm floor at or above the live floor gives
``arm_floor``. An arm at the live floor keeps the weight unchanged. The
result is clamped to ``MAX_POSITION_WEIGHT``.

Honest limits (also in ``docs/experiments/s3_entry_rules.md``): a candidate an
arm enters that the live loop stopped at a varied rule never reached sizing,
the risk gate or the broker, so those later stages are assumed to pass; the
probe's gross budget and path-dependent risk checks (heat, gross, positions)
are not re-simulated for arms that enter more names; and only names the live
loop saw as BUY candidates (not held live) can be entered.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

logger = logging.getLogger(__name__)

OUTCOME_TAKEN = "taken"
OUTCOME_SKIPPED = "skipped"

#: Live skip reasons of the rules the arms vary (paper_entry_rules' strings).
RUNUP_REASONS = frozenset({"runup_20d_above_max", "runup_20d_unavailable"})
CAP_REASONS = frozenset({"daily_entry_cap", "sector_cap"})
ENTRY_COUNT_UNAVAILABLE = "entry_count_unavailable"
# A live ``regime_veto:<x>`` skip (PAPER_PIPELINE_REGIME_VETO_ENABLED) is NOT
# varied: it binds every arm as ``live:regime_veto:<x>``. That is right only
# because S3 pauses while the paper veto is on and arm A has none
# (rule_studies._entry_pause_reason); a study whose control vetoes must add it.
VARIED_REASONS = RUNUP_REASONS | CAP_REASONS | {ENTRY_COUNT_UNAVAILABLE}

#: ``execution/risk_gate.py`` checks whose block applies to EVERY BUY of the
#: cycle, not to one order: the halt state; account equity and open-position
#: state (heat, daily loss, and the start-of-day equity it needs); the market
#: clock; the strategy's validation; the macro and HMM regime readings.
#: ``max_position_size`` is here too. A BUY is sized at most
#: ``MAX_POSITION_WEIGHT``, the same cap the check enforces, so its live
#: blocks come mostly from its account-wide branches (since 2026-11-30:
#: holdings with no live mark that are short, unmeasurable or above
#: ``RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION`` of equity, execution/
#: unpriced_marks.py; before, any such holding), and the reason string cannot
#: tell the two apart. Pinned against ``risk_gate.ALL_CHECK_NAMES`` by a test.
ACCOUNT_LEVEL_RISK_CHECKS = frozenset({
    "kill_switch_halt", "max_position_size", "portfolio_heat", "daily_loss_limit",
    "macro_kill_switch", "hmm_regime", "stress_scenario", "market_hours",
    "minimum_validation",
})
#: Checks that judge the one order: its correlation with the book, and the
#: per-minute order rate (path-dependent, not re-simulated for the arms).
PER_ORDER_RISK_CHECKS = frozenset({"max_correlation", "max_order_rate"})
RISK_GATE_PREFIX = "risk_gate:"
#: Live skip reasons that abort the live loop (every later candidate gets it).
CYCLE_ABORT_REASONS = frozenset({"kill_switch", "cycle_error"})
#: Live skip reasons of a BUY the live loop ATTEMPTED that then failed at the
#: broker or on cash (main_orchestrator's submit path): a submission raising,
#: an order error, the sleeves' short collateral or the store's free paper
#: cash leaving too little (``insufficient_cash``, skipped pre-submission), or
#: a broker reject (``rejected:<status>``; a risk-gate block is
#: ``risk_gate:<check>`` instead). In a broker or quote outage every live BUY
#: fails this way, so an arm-only entry would have failed too: cycle-wide.
#: ``ext_session_ended``: the extended paper session ended between the
#: cycle's clock and the fill (main_orchestrator._gate_reason_from_result),
#: so every later BUY of the cycle would fail the same way.
BROKER_FAILURE_REASONS = frozenset({"submit_error", "order_error", "sleeve_short_cash",
                                    "insufficient_cash", "ext_session_ended"})
REJECTED_PREFIX = "rejected:"
#: The live broker's per-symbol stale-quote reject (main_orchestrator
#: ``_gate_reason_from_result``). Per symbol, unless this many distinct
#: symbols get it in one cycle (a quote-feed outage: cycle-wide).
STALE_QUOTE_REASON = "stale_quote"
STALE_QUOTE_OUTAGE_MIN_SYMBOLS = 2
#: Extended-hours (pre/post) live skip reasons that mean the quote vendor did
#: not serve us (execution/extended_quotes.py::EXT_OUTAGE_REASONS): two or more
#: distinct symbols in one cycle is a quote outage (cycle-wide, blocked as
#: ``live:ext_quote_outage``). Every other ``ext_*`` reason is per symbol.
EXT_QUOTE_OUTAGE_REASONS = frozenset({"ext_fetch_failed", "ext_fmp_unavailable"})
EXT_QUOTE_OUTAGE = "ext_quote_outage"

#: ``rule_regime`` values that let a vetoing arm enter.
REGIME_PASS_VALUES = (None, "off")
#: ``rule_regime`` values meaning the veto could not be judged (fail closed).
REGIME_UNJUDGED_VALUES = frozenset({"unavailable", "error", "not_evaluated"})

# Arm-level skip reasons (stable strings: tests and the report agree on them).
LIVE_PREFIX = "live:"
SKIP_ALREADY_OPEN = "already_open"
SKIP_DUPLICATE = "duplicate_candidate"
SKIP_BAD_CANDIDATE = "bad_candidate"
SKIP_PRICE_UNMEASURED = "price_unmeasured"
SKIP_WEIGHT_UNMEASURED = "weight_unmeasured"
SKIP_REGIME_MULTIPLIER_UNMEASURED = "regime_multiplier_unmeasured"
SKIP_REGIME_P_UNMEASURED = "regime_p_unmeasured"
SKIP_REGIME_VETO = "regime_veto"
SKIP_REGIME_UNAVAILABLE = "regime_unavailable"
SKIP_ARM_STATE_UNAVAILABLE = "arm_state_unavailable"
SKIP_MAX_WEIGHT_UNAVAILABLE = "max_position_weight_unavailable"
SKIP_ERROR = "error"
#: Prefix of the reason an arm-only entry gets under a cycle-wide block.
SKIP_CYCLE_BLOCKED = "cycle_blocked"
CYCLE_BLOCK_KILL_SWITCH_ACTIVE = "kill_switch_active"
CYCLE_BLOCK_KILL_SWITCH_UNKNOWN = "kill_switch_unknown"
#: The live cooldown's own skip string (main_orchestrator / paper_entry_rules).
SKIP_STOP_REENTRY_COOLDOWN = "stop_reentry_cooldown"
#: An arm with an earnings blackout (S3 arm H) whose candidate has no usable
#: would-withhold verdict in the log (``rule_earnings`` "off", "error",
#: "not_evaluated", missing or unknown): withheld, never guessed (fail closed).
#: The arm's own reason, not a cycle block: no other arm is affected.
SKIP_EARNINGS_VERDICT_UNAVAILABLE = "earnings_verdict_unavailable"


def earnings_verdict_reason(cand: Mapping[str, Any]) -> Optional[str]:
    """Why an arm with an earnings blackout withholds ``cand``, from the
    verdict live logged (``rule_earnings``, computed by
    ``paper_entry_rules.earnings_blackout_reason`` at the arm's window while
    live's own blackout is off: ``main_orchestrator``'s observed blackout).
    None (passes), ``earnings_within_blackout``, ``earnings_date_unavailable``
    (no fresh earnings row, or the table unreadable: the live rule's own fail
    closed), else :data:`SKIP_EARNINGS_VERDICT_UNAVAILABLE`."""
    from execution.paper_entry_rules import (
        SKIP_EARNINGS_DATE_UNAVAILABLE,
        SKIP_EARNINGS_WITHIN_BLACKOUT,
    )

    if not isinstance(cand, Mapping) or "rule_earnings" not in cand:
        return SKIP_EARNINGS_VERDICT_UNAVAILABLE
    v = cand.get("rule_earnings")
    if v is None:
        return None
    if v in (SKIP_EARNINGS_WITHIN_BLACKOUT, SKIP_EARNINGS_DATE_UNAVAILABLE):
        return str(v)
    return SKIP_EARNINGS_VERDICT_UNAVAILABLE
#: The close_reason the shadow exit loop gives an ATR-stop exit
#: (execution.rule_shadow.STOP_ATR_CLOSE_REASON; pinned by a test).
STOP_ATR_CLOSE_REASON = "stop_atr"

ATR_SOURCE_DECISION_ROW = "decision_row"
ATR_SOURCE_UNAVAILABLE = "unavailable"

_TOL = 1e-9
_ET_TZ = "America/New_York"


@dataclass(frozen=True)
class ArmState:
    """One arm's ledger state before this cycle's candidates.

    ``open_symbols``: symbols with an open leg of this arm (open BEFORE this
    cycle's exits, as the live budget counts positions at cycle start).
    ``entries_today``: legs of this arm opened earlier this ET session (any
    status). ``cooldown_symbols``: symbols whose OWN leg in this arm closed on
    the ATR stop inside the live stop re-entry cooldown window (the arm's
    analogue of the live ``stop_reentry_cooldown``; an arm-only leg has no
    live stop record). ``today_symbols``: the symbols of those
    ``entries_today`` legs (so a live entry the arm already made is not
    counted twice toward its daily cap)."""

    open_symbols: frozenset = frozenset()
    entries_today: int = 0
    cooldown_symbols: frozenset = frozenset()
    today_symbols: frozenset = frozenset()


@dataclass
class EntryArmPlan:
    """Result of :func:`plan_entry_arm_legs`.

    ``legs``: rows for ``RuleShadowStore.open_legs`` (with ``weight``).
    ``skipped``: ``{arm: {reason: count}}``. ``decisions``: ``{arm: {SYMBOL:
    None (entered) | reason}}`` in candidate order. ``error``: set when the
    whole plan failed (then no legs). ``cycle_block``: the cycle-wide block
    that withheld every arm-only entry (:func:`cycle_block_reason`), or None.
    ``entry_count_unavailable``: True when a candidate carried the live
    ``entry_count_unavailable`` (every daily-capped arm withheld them all)."""

    legs: List[Dict[str, Any]] = field(default_factory=list)
    skipped: Dict[str, Dict[str, int]] = field(default_factory=dict)
    decisions: Dict[str, Dict[str, Optional[str]]] = field(default_factory=dict)
    error: Optional[str] = None
    cycle_block: Optional[str] = None
    entry_count_unavailable: bool = False

    def entered(self, arm: str) -> List[str]:
        return [s for s, why in self.decisions.get(arm, {}).items() if why is None]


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


def _probability(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if (math.isfinite(f) and 0.0 <= f <= 1.0) else None


def _utc(dt: Any) -> Optional[datetime]:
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


def is_varied_reason(reason: Any) -> bool:
    """True for a live skip reason produced by a rule the entry arms vary."""
    return str(reason or "") in VARIED_REASONS


def is_account_level_risk_reason(reason: Any) -> bool:
    """True for a live ``risk_gate:<check>`` reason whose check blocks every
    BUY of the cycle. A check in neither list counts (fail closed)."""
    r = str(reason or "")
    if not r.startswith(RISK_GATE_PREFIX):
        return False
    return r[len(RISK_GATE_PREFIX):] not in PER_ORDER_RISK_CHECKS


def cycle_block_reason(candidates: Sequence[Any], kill_switch_active: Any) -> Optional[str]:
    """The cycle-wide block that withholds every arm-only entry this cycle,
    or None.

    ``kill_switch_active`` is the global kill switch when the live loop
    started: only a bool ``False`` clears it, ``True`` blocks
    (``kill_switch_active``), anything else is unknown and blocks
    (``kill_switch_unknown``). Otherwise the first skipped candidate whose
    live reason is ``kill_switch``/``cycle_error``, a broker or cash failure
    of an attempted BUY (:data:`BROKER_FAILURE_REASONS`, ``rejected:<status>``)
    or an account-level ``risk_gate:`` check blocks, as ``live:<reason>``.
    ``stale_quote`` blocks only when it hit two or more distinct symbols."""
    if type(kill_switch_active).__name__ == "bool_":  # a numpy bool is a real reading
        kill_switch_active = bool(kill_switch_active)
    if kill_switch_active is True:
        return CYCLE_BLOCK_KILL_SWITCH_ACTIVE
    if kill_switch_active is not False:
        return CYCLE_BLOCK_KILL_SWITCH_UNKNOWN
    stale = {str(c.get("symbol") or "").upper() for c in candidates or ()
             if isinstance(c, Mapping) and str(c.get("outcome") or "") == OUTCOME_SKIPPED
             and str(c.get("reason") or "") == STALE_QUOTE_REASON}
    if len(stale) >= STALE_QUOTE_OUTAGE_MIN_SYMBOLS:
        return f"{LIVE_PREFIX}{STALE_QUOTE_REASON}"
    # Extended sessions: only the vendor-outage book reasons count toward a
    # quote outage (the vendor did not serve us). ext_stale_quote /
    # ext_no_quote / ext_spread_too_wide are a served answer about a thin or
    # quiet name and stay per symbol.
    ext_out = {str(c.get("symbol") or "").upper() for c in candidates or ()
               if isinstance(c, Mapping) and str(c.get("outcome") or "") == OUTCOME_SKIPPED
               and str(c.get("reason") or "") in EXT_QUOTE_OUTAGE_REASONS}
    if len(ext_out) >= STALE_QUOTE_OUTAGE_MIN_SYMBOLS:
        return f"{LIVE_PREFIX}{EXT_QUOTE_OUTAGE}"
    for c in candidates or ():
        if not isinstance(c, Mapping) or str(c.get("outcome") or "") != OUTCOME_SKIPPED:
            continue
        r = str(c.get("reason") or "")
        if (r in CYCLE_ABORT_REASONS or r in BROKER_FAILURE_REASONS or r.startswith(REJECTED_PREFIX)
                or is_account_level_risk_reason(r)):
            return f"{LIVE_PREFIX}{r}"
    return None


def any_entry_count_unavailable(candidates: Sequence[Any]) -> bool:
    """True when the live loop could not count today's entries this cycle."""
    return any(isinstance(c, Mapping) and str(c.get("reason") or "") == ENTRY_COUNT_UNAVAILABLE
               for c in candidates or ())


def entry_price(cand: Mapping[str, Any]) -> Optional[float]:
    """The leg's entry price: live's recorded ``fill_price`` for a candidate
    the live loop took (finite, > 0), else the recorded ``decision_price``;
    None when neither is usable."""
    if str(cand.get("outcome") or "") == OUTCOME_TAKEN:
        fill = _positive_finite(cand.get("fill_price"))
        if fill is not None:
            return fill
    return _positive_finite(cand.get("decision_price"))


def candidate_weight(cand: Mapping[str, Any]) -> Optional[float]:
    """The weight the live loop sized (or, withheld before sizing, would have
    sized at exactly) this candidate at; None when not measured."""
    w = _positive_finite(cand.get("effective_weight"))
    if w is not None:
        return w
    w = _positive_finite(cand.get("kelly_target"))
    if w is not None:
        return w
    # A BUY withheld before sizing (run-up / caps) carries the weight it would
    # have been sized at: its Kelly Target, else the paper probe
    # (main_orchestrator._would_be_weight; the probe gross cap is not re-simulated).
    return _positive_finite(cand.get("would_be_weight"))


def arm_weight(
    cand: Mapping[str, Any],
    profile: Any,
    *,
    live_floor: float,
    max_position_weight: float,
) -> Tuple[Optional[float], Optional[str]]:
    """``(weight, None)`` for the arm's regime level, or ``(None, reason)``."""
    base = candidate_weight(cand)
    if base is None:
        return None, SKIP_WEIGHT_UNMEASURED
    arm_floor = float(profile.regime_size_floor)
    if abs(arm_floor - float(live_floor)) <= _TOL:
        ratio = 1.0
    else:
        p = _probability(cand.get("hmm_risk_on_probability"))
        live_mult = _positive_finite(cand.get("regime_multiplier"))
        if live_mult is None and p is not None:
            live_mult = max(float(live_floor), p) if max(float(live_floor), p) > 0 else None
        if live_mult is None:
            return None, SKIP_REGIME_MULTIPLIER_UNMEASURED
        if p is not None:
            arm_mult = max(arm_floor, p)
        elif live_mult > float(live_floor) + _TOL:
            arm_mult = max(arm_floor, live_mult)  # above the floor the multiplier IS p
        elif arm_floor >= float(live_floor) - _TOL:
            arm_mult = arm_floor  # p <= live floor <= arm floor
        else:
            return None, SKIP_REGIME_P_UNMEASURED
        ratio = arm_mult / live_mult
    w = base * ratio
    if not math.isfinite(w) or w <= 0:
        return None, SKIP_WEIGHT_UNMEASURED
    return min(w, float(max_position_weight)), None


def regime_veto_reason(cand: Mapping[str, Any]) -> Optional[str]:
    """Why a vetoing arm withholds this candidate, or None to allow it."""
    if "rule_regime" not in cand:
        return SKIP_REGIME_UNAVAILABLE
    v = cand.get("rule_regime")
    if v in REGIME_PASS_VALUES:
        return None
    if str(v) in REGIME_UNJUDGED_VALUES:
        return SKIP_REGIME_UNAVAILABLE
    return f"{SKIP_REGIME_VETO}:{v}"


def sector_lookup(rows_by_symbol: Optional[Mapping[str, Mapping[str, Any]]]) -> Dict[str, str]:
    """``{SYMBOL: sector bucket}`` from this cycle's dashboard rows (live's
    ``sector_by_symbol``)."""
    from execution.paper_entry_rules import row_sector

    out: Dict[str, str] = {}
    for sym, row in (rows_by_symbol or {}).items():
        try:
            out[str(sym).upper()] = row_sector(row)
        except Exception:  # noqa: BLE001 -- an unreadable row is UNKNOWN, like no row
            continue
    return out


def _cap_order(cands: Sequence[Any], decided: datetime) -> List[Any]:
    """``cands`` in the order live tries BUY candidates while a cap is on:
    ``Kelly Target`` (the recorded ``kelly_target``) descending, non-finite
    last, then the neutral daily hash of the decision's ET date, then the
    symbol (``paper_entry_rules.order_rows_for_entry_caps``). Malformed
    entries keep their place at the end."""
    import hashlib

    from execution.paper_entry_rules import _kelly_sort_value, et_date_str

    good = [c for c in cands if isinstance(c, Mapping) and str(c.get("symbol") or "").strip()]
    bad = [c for c in cands if not (isinstance(c, Mapping) and str(c.get("symbol") or "").strip())]
    # paper_entry_rules.neutral_tiebreak (sha256 of "<ET date>|<SYMBOL>"), with
    # the decision's ET date computed once for the cycle, not per candidate
    # (tests/test_s3_rebase_sleeve_parity.py pins the equality).
    et_day = et_date_str(decided)

    def _key(c: Mapping[str, Any]) -> Tuple[float, str, str]:
        sym = str(c.get("symbol")).strip().upper()
        tie = hashlib.sha256(f"{et_day}|{sym}".encode("utf-8")).hexdigest()
        return (-_kelly_sort_value({"Kelly Target": c.get("kelly_target")}), tie, sym)

    return sorted(good, key=_key) + bad


def arm_states_from_legs(
    study: Any,
    open_legs: Any,
    all_legs: Any,
    *,
    session_date: Any,
    exclude_source_ts: Any = None,
    cooldown_since: Any = None,
) -> Dict[str, ArmState]:
    """Per-arm :class:`ArmState` from shadow-ledger frames.

    ``open_legs``: legs open BEFORE this cycle's exits. ``all_legs``: every
    leg (any status), for the session count. Legs whose ``source_entry_ts``
    equals ``exclude_source_ts`` (this cycle's own decision time) are left
    out, so re-planning the same cycle gives the same legs and the store's
    insert-or-ignore keeps it idempotent. ``cooldown_since`` (UTC; None =
    no cooldown): an arm's legs closed with ``close_reason`` ``stop_atr`` at
    or after it put their symbol in that arm's ``cooldown_symbols`` -- the
    live rule's window (``paper_entry_rules.cooldown_since_utc`` against
    ``paper_closed_trades.exit_ts``). Raises on unusable frames (the caller
    fails closed)."""
    import pandas as pd

    excl = _utc(exclude_source_ts)
    excl_ts = pd.Timestamp(excl) if excl is not None else None
    # A re-based study (RuleStudy.rebased_at, S3 amendment 8): legs of the
    # arms before the re-base are no arm's state.
    start_ts = None
    if getattr(study, "start_date", None) is not None:
        from execution.rule_studies import study_rebased_at

        cut = study_rebased_at(study)
        start_ts = pd.Timestamp(cut) if cut is not None else None

    def _study_rows(df: Any) -> Any:
        if df is None or len(df) == 0:
            return pd.DataFrame(columns=["arm", "symbol", "source_entry_ts"])
        d = df[df["study_id"].astype(str) == str(study.study_id)]
        ts = pd.to_datetime(d["source_entry_ts"], utc=True, errors="coerce")
        d = d.assign(_ts=ts)
        if start_ts is not None:
            # Legs entered before the study's start instant (the arms before a
            # re-base) are no arm's state: not its holdings, count or cooldown.
            d = d[~(d["_ts"].notna() & (d["_ts"] < start_ts))]
        if excl_ts is not None:
            d = d[d["_ts"] != excl_ts]
        return d

    o = _study_rows(open_legs)
    a = _study_rows(all_legs)
    out: Dict[str, ArmState] = {}
    counts: Dict[str, int] = {}
    today_syms: Dict[str, frozenset] = {}
    if len(a):
        # Only legs from about the last two ET sessions can belong to this
        # one: filter first, then convert to ET dates in one vectorised pass,
        # so the cost does not grow with the whole ledger.
        day_start = pd.Timestamp(session_date).tz_localize(_ET_TZ).tz_convert("UTC")
        recent = a[a["_ts"].notna() & (a["_ts"] >= day_start - pd.Timedelta(days=1))]
        if len(recent):
            today = recent[recent["_ts"].dt.tz_convert(_ET_TZ).dt.date == session_date]
            counts = today.groupby(today["arm"].astype(str)).size().to_dict()
            today_syms = {
                str(arm): frozenset(str(s).upper() for s in grp["symbol"])
                for arm, grp in today.groupby(today["arm"].astype(str))
            }
    if len(o):
        opens = {
            str(arm): frozenset(str(s).upper() for s in grp["symbol"])
            for arm, grp in o.groupby(o["arm"].astype(str))
        }
    else:
        opens = {}
    cooled: Dict[str, frozenset] = {}
    since = _utc(cooldown_since)
    if since is not None and len(a) and {"close_reason", "exit_ts"} <= set(a.columns):
        exit_ts = pd.to_datetime(a["exit_ts"], utc=True, errors="coerce")
        stopped = a[(a["close_reason"].astype(str) == STOP_ATR_CLOSE_REASON)
                    & exit_ts.notna() & (exit_ts >= pd.Timestamp(since))]
        cooled = {
            str(arm): frozenset(str(s).upper() for s in grp["symbol"])
            for arm, grp in stopped.groupby(stopped["arm"].astype(str))
        }
    for arm in study.arm_ids:
        out[arm] = ArmState(
            open_symbols=opens.get(arm, frozenset()),
            entries_today=int(counts.get(arm, 0)),
            cooldown_symbols=cooled.get(arm, frozenset()),
            today_symbols=today_syms.get(arm, frozenset()),
        )
    return out


# ---------------------------------------------------------------------------
# The simulator
# ---------------------------------------------------------------------------

def _decide_one(
    cand: Mapping[str, Any],
    sym: str,
    profile: Any,
    budget: Any,
    open_now: Set[str],
    *,
    live_floor: float,
    max_position_weight: float,
    cooldown: frozenset = frozenset(),
    cycle_block: Optional[str] = None,
    count_unavailable: bool = False,
) -> Tuple[Optional[str], Optional[float], Optional[str]]:
    """``(reason, weight, sector)`` for one candidate in one arm; reason None
    = enter. Pure: the caller spends the budget."""
    from execution.paper_entry_rules import normalize_sector, runup_reason

    outcome = str(cand.get("outcome") or "")
    live_reason = str(cand.get("reason") or "")
    if outcome == OUTCOME_TAKEN:
        pass
    elif outcome == OUTCOME_SKIPPED and is_varied_reason(live_reason):
        pass
    elif outcome == OUTCOME_SKIPPED:
        return f"{LIVE_PREFIX}{live_reason or 'unknown'}", None, None
    else:
        return SKIP_BAD_CANDIDATE, None, None
    # The live loop could not count today's entries: an arm with a daily cap
    # cannot know its budget either (fail closed, every candidate).
    if count_unavailable and profile.max_new_entries_per_day:
        return ENTRY_COUNT_UNAVAILABLE, None, None
    # A cycle-wide block withholds every entry the live loop did not take.
    if cycle_block is not None and outcome != OUTCOME_TAKEN:
        return f"{SKIP_CYCLE_BLOCKED}:{cycle_block}", None, None
    if sym in open_now:
        return SKIP_ALREADY_OPEN, None, None
    # The arm's own stop re-entry cooldown (first in the live chain's order).
    if sym in cooldown:
        return SKIP_STOP_REENTRY_COOLDOWN, None, None
    # Earnings blackout (second in the live chain), from live's logged verdict.
    if getattr(profile, "earnings_blackout_days", None):
        why = earnings_verdict_reason(cand)
        if why is not None:
            return why, None, None
    # Run-up, at the arm's own cap (off -> ignored).
    if profile.max_runup_20d is not None:
        why = runup_reason({"ROC_20": cand.get("roc_20")}, float(profile.max_runup_20d))
        if why is not None:
            return why, None, None
    # Caps (the live EntryBudget, on the arm's own counts).
    sector = normalize_sector(cand.get("sector"))
    if budget is not None:
        why = budget.check(sector)
        if why is not None:
            return why, None, None
    if entry_price(cand) is None:
        return SKIP_PRICE_UNMEASURED, None, None
    weight, why = arm_weight(cand, profile, live_floor=live_floor, max_position_weight=max_position_weight)
    if why is not None:
        return why, None, None
    if profile.regime_veto:
        why = regime_veto_reason(cand)
        if why is not None:
            return why, None, None
    return None, weight, sector


def plan_entry_arm_legs(
    study: Any,
    candidates: Sequence[Mapping[str, Any]],
    arm_state: Mapping[str, ArmState],
    *,
    decided_at: Any,
    cycle_id: Optional[str] = None,
    pre_study_open_symbols: Iterable[str] = (),
    rows_by_symbol: Optional[Mapping[str, Mapping[str, Any]]] = None,
    max_position_weight: Optional[float] = None,
    live_regime_floor: Optional[float] = None,
    kill_switch_active: Optional[bool] = None,
    exogenous_entries_today: Iterable[str] = (),
) -> EntryArmPlan:
    """Legs each arm of the entry ``study`` opens from this cycle's
    ``candidates``. Never raises.

    ``arm_state``: ``{arm: ArmState}``; an arm missing from it opens nothing
    (``arm_state_unavailable``). ``pre_study_open_symbols``: main_pipeline's
    real open positions the arms' own legs do not stand for: entered before
    ``study.start_date``, or after it in a cycle where this study opened no
    control-arm leg (they count toward every arm's sector cap).
    ``exogenous_entries_today``: those of them live entered earlier this ET
    session; each counts toward the daily cap of every arm that does not
    already hold it. ``rows_by_symbol``: this cycle's dashboard
    rows (sectors of open symbols; ``Market Cap`` and ``ATR`` for the leg).
    ``max_position_weight`` defaults to ``settings.MAX_POSITION_WEIGHT``;
    ``live_regime_floor`` to the control arm's ``regime_size_floor`` (the
    study pauses when the live floor differs from it). Every leg's
    ``source_entry_ts`` is ``decided_at`` and its entry price
    :func:`entry_price` (live's fill for a taken candidate, else the
    recorded ``decision_price``); ``cycle_id`` is informational (the caller stamps
    ``opened_cycle_id``). ``kill_switch_active``: the global kill switch
    when the live loop started this cycle
    (``entry_candidates["kill_switch_active"]``); None means unknown, which
    withholds every arm-only entry (fail closed, :func:`cycle_block_reason`).

    ``study.arm_ids`` may be a subset of the study's arms (the sleeves re-plan
    one arm at a time): ``study.control_arm`` and its profile in
    ``study.entry_profiles`` must still be the real study's control, because
    the capped arms' walk order (:func:`_cap_order`) follows whether the
    CONTROL is uncapped, never the planned arm's own profile.
    """
    plan = EntryArmPlan()
    try:
        from execution.paper_entry_rules import EntryBudget, UNKNOWN_SECTOR

        profiles = dict(getattr(study, "entry_profiles", {}) or {})
        arm_ids = list(getattr(study, "arm_ids", None) or profiles.keys())
        for arm in arm_ids:
            plan.skipped[arm] = {}
            plan.decisions[arm] = {}
        src_ts = _utc(decided_at)
        if src_ts is None:
            plan.error = "decided_at_unavailable"
            return plan
        if live_regime_floor is None:
            live_regime_floor = float(profiles[study.control_arm].regime_size_floor)
        if max_position_weight is None:
            from settings import settings as _s

            max_position_weight = getattr(_s, "MAX_POSITION_WEIGHT", None)
        max_w = _positive_finite(max_position_weight)
        live_floor = float(live_regime_floor)
        if not math.isfinite(live_floor):
            raise ValueError("live regime floor is not finite")
        sectors = sector_lookup(rows_by_symbol)
        pre_study = {str(s).upper() for s in pre_study_open_symbols if str(s).strip()}
        exog_today = {str(s).upper() for s in exogenous_entries_today if str(s).strip()}
        rows = {str(k).upper(): v for k, v in (rows_by_symbol or {}).items()}
        cands = list(candidates or [])
        block = cycle_block_reason(cands, kill_switch_active)
        count_unavailable = any_entry_count_unavailable(cands)
        plan.cycle_block = block
        plan.entry_count_unavailable = count_unavailable
        ctl_prof = profiles.get(study.control_arm)
        # Live orders BUY candidates by Kelly Target only while one of its
        # caps is on (``paper_entry_rules.order_rows_for_entry_caps``). With
        # the control uncapped (S3 amendment 8) the recorded order is live's
        # dashboard order, so an arm that puts a cap back walks the candidates
        # in the order live WOULD use under that cap.
        # The control's profile is the REAL study's control, also when the
        # caller plans one arm (the sleeves' one-arm study carries it).
        live_uncapped = ctl_prof is not None and (
            ctl_prof.max_new_entries_per_day is None and ctl_prof.max_positions_per_sector is None)
        # Sorted lazily: only an arm with a budget walks it.
        cap_ordered_box: List[Any] = []

        def _cap_ordered() -> List[Any]:
            if not live_uncapped:
                return cands
            if not cap_ordered_box:
                cap_ordered_box.append(_cap_order(cands, src_ts))
            return cap_ordered_box[0]

        for arm in arm_ids:
            skipped = plan.skipped[arm]
            decisions = plan.decisions[arm]

            def _skip(sym: str, why: str) -> None:
                skipped[why] = skipped.get(why, 0) + 1
                if sym:
                    decisions.setdefault(sym, why)

            profile = profiles.get(arm)
            state = arm_state.get(arm) if isinstance(arm_state, Mapping) else None
            fail_all = None
            if profile is None or not isinstance(state, ArmState):
                fail_all = SKIP_ARM_STATE_UNAVAILABLE
            elif max_w is None:
                fail_all = SKIP_MAX_WEIGHT_UNAVAILABLE
            if fail_all is not None:
                for c in cands:
                    _skip(str((c or {}).get("symbol") or "").strip().upper(), fail_all)
                continue
            open_now: Set[str] = {str(s).upper() for s in state.open_symbols}
            cooldown = frozenset(str(s).upper() for s in state.cooldown_symbols)
            budget = None
            daily = profile.max_new_entries_per_day
            per_sector = profile.max_positions_per_sector
            if daily is not None or per_sector is not None:
                counts: Dict[str, int] = {}
                for s in open_now | pre_study:
                    sec = sectors.get(s, UNKNOWN_SECTOR)
                    counts[sec] = counts.get(sec, 0) + 1
                # Live entries today that the arm's own legs do not stand for.
                used_today = int(state.entries_today) + len(
                    exog_today - open_now - {str(x).upper() for x in state.today_symbols})
                budget = EntryBudget(
                    remaining_entries=(None if daily is None else max(0, int(daily) - used_today)),
                    max_per_sector=int(per_sector or 0),
                    sector_counts=counts,
                )
            seen: Set[str] = set()
            walk = _cap_ordered() if budget is not None else cands
            for cand in walk:
                sym = ""
                try:
                    if not isinstance(cand, Mapping):
                        _skip("", SKIP_BAD_CANDIDATE)
                        continue
                    sym = str(cand.get("symbol") or "").strip().upper()
                    if not sym:
                        _skip("", SKIP_BAD_CANDIDATE)
                        continue
                    if sym in seen:
                        skipped[SKIP_DUPLICATE] = skipped.get(SKIP_DUPLICATE, 0) + 1
                        continue
                    seen.add(sym)
                    if budget is not None and not str(cand.get("sector") or "").strip():
                        # Live records a candidate's sector only while an entry
                        # rule is on; the dashboard row's sector (live's own
                        # ``row_sector``) is the same bucket, so a capped arm
                        # never counts a known sector as UNKNOWN.
                        cand = dict(cand, sector=sectors.get(sym))
                    why, weight, sector = _decide_one(
                        cand, sym, profile, budget, open_now,
                        live_floor=live_floor, max_position_weight=max_w,
                        cooldown=cooldown, cycle_block=block, count_unavailable=count_unavailable,
                    )
                    if why is not None:
                        _skip(sym, why)
                        continue
                    if budget is not None:
                        budget.record(sector)
                    open_now.add(sym)
                    decisions[sym] = None
                    row = rows.get(sym) or {}
                    atr = _positive_finite(row.get("ATR"))
                    plan.legs.append({
                        "study_id": study.study_id,
                        "arm": arm,
                        "symbol": sym,
                        "source_entry_ts": src_ts,
                        "source_entry_price": entry_price(cand),
                        "qty": None,
                        "market_cap": _positive_finite(row.get("Market Cap")),
                        "atr_multiple": float(study.arms[arm]),
                        "entry_atr": atr,
                        "atr_source": ATR_SOURCE_DECISION_ROW if atr is not None else ATR_SOURCE_UNAVAILABLE,
                        "weight": weight,
                        "sector": sector,
                    })
                except Exception as exc:  # noqa: BLE001 -- fail closed for this candidate
                    logger.warning("Entry arms %s/%s: candidate %s failed (%s); no leg.",
                                   getattr(study, "study_id", "?"), arm, sym or "?", exc)
                    _skip(sym, SKIP_ERROR)
        return plan
    except Exception as exc:  # noqa: BLE001 -- never raises (CONSTRAINT #6)
        logger.warning("Entry arms plan failed: %s", exc, exc_info=True)
        return EntryArmPlan(skipped=plan.skipped, decisions={}, error=f"{type(exc).__name__}: {exc}",
                            cycle_block=plan.cycle_block,
                            entry_count_unavailable=plan.entry_count_unavailable)
