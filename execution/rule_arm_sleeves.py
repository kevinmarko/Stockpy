"""Rule-arm paper sleeves (S3 Stage 2): every entry-study arm, on the paper ledger.

Design: ``.claude/rule_arm_sleeves_implementation_plan.md`` ("Runner"). Each arm
of every active ENTRY study (``execution/rule_studies.py``, ``kind="entry"``),
arm A included, is its own long-only sleeve in the main FMP paper account:
``strategy_id`` = ``rule_arm_id(study, arm)`` (``"rulearm/<study>/<arm>"``) and
every order carries ``experiment_arm = "<study>:<arm>"``. The zero-capital
shadow (``execution/rule_shadow.py``) keeps running beside it; the sleeves add
real fills, cash limits and costs. The A sleeve buys what live main_pipeline
buys, on the same $ base as the other arms, so ``return(X) - return(A)`` is a
like-for-like difference.

Exits (first, every cycle, also while the study is paused)
    For each held sleeve position, on its symbol's row in ``rows_by_symbol``
    (the caller lets an exit-signal row win over a duplicate):

    1. an ``Action Signal`` in :data:`execution.rule_shadow.EXIT_SIGNALS` sells
       the whole position, close reason ``signal_<signal>`` (the
       ``execution/trade_context.py`` strings main_pipeline records);
    2. otherwise ``paper_entry_rules.evaluate_atr_stop`` at the arm's multiple
       (``study.arms[arm]``), anchored on the sleeve position's own
       ``avg_entry_price`` and its entry-snapshot ATR (the current row ATR when
       the snapshot has none), exactly as live ``evaluate_atr_stops``; a hit
       sells all, close reason ``stop_atr``.

    No row -> the position is held and counted (``held_no_row``); a missing
    row never sells and never guesses a price (CONSTRAINT #4).

Entries (only while ``pause_reason(study)`` is None)
    From the cycle's main_pipeline BUY candidates (``entry_candidates``, the
    entry-decision recorder's rows), only when their ``decided_at`` is in this
    ET session and on/after the study start (as in ``rule_shadow``). Each
    arm's state is its REAL sleeve: open symbols, BUYs filled this ET session
    (the daily cap), sector counts (row sector, else the sector the sleeve
    recorded at entry), and its own stop cooldown (the sleeve's ``stop_atr``
    closes within ``PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS``). Decisions
    come from the same planner as the shadow,
    ``entry_rule_arms.plan_entry_arm_legs``, with an EMPTY pre-study set: each
    sleeve is its own portfolio from day one (disclosed difference from the
    shadow, which seeds main_pipeline's pre-study holdings). Cycle-wide
    blocks (``kill_switch_active``, broker failures, account-level risk
    checks) apply unchanged.

    qty = arm weight x sleeve equity / the row ``Price`` (6 dp), sleeve equity
    = ``RULE_ARM_SLEEVE_CASH`` + realized + unrealized P&L
    (``forward_test_sleeves.sleeve_equity``). An unmeasured price, weight or
    sleeve equity, or an estimated position mark, opens nothing (counted).
    A buy never spends more than the sleeve's own free cash, nor the account
    cash beyond the forward-test sleeves' short reserve. All rule-arm sleeves
    together stay within ``RULE_ARM_MAX_ACCOUNT_FRACTION`` of account equity
    (``forward_test_sleeves.apply_gross_cap``; entries are admitted
    round-robin across sleeves so arm A never starves arm G). A buy's entry
    snapshot records the row ATR (``atr_at_entry``) for the stop anchor, as
    main_pipeline's does, plus the arm's decision.

Gates
    ``RULE_ARM_SLEEVES_ENABLED``, ``ADVISORY_ONLY`` off,
    ``resolve_broker_backend()`` (None when going live: nothing is placed),
    regular US hours; then per order OrderManager + kill switch +
    PreTradeRiskGate with ``sleeve_risk_skip()``, as the other sleeves.
    ``may_persist`` (the step's ``should_persist``) is re-checked before every
    order; past ``deadline_s`` the rest are deferred (counted, retried next
    cycle). Client order ids come from ``make_client_order_id`` inside
    OrderManager (strategy id, symbol, side, qty, minute bucket), and a
    filled id is a no-op in the paper store, so a re-run of the same cycle
    places nothing new. One failing order never stops the others
    (CONSTRAINT #6); an active kill switch stops them all.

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
import time as _time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from execution.forward_test_sleeves import (
    SHORT_COLLATERAL_CUSHION,
    PlannedOrder,
    SleevePlan,
    _json_num,
    _qty,
    apply_gross_cap,
    sleeve_equity,
    sleeve_risk_skip,
    sleeve_short_reserve,
)
from execution.rule_arm_ids import experiment_arm_tag, parse_rule_arm_id, rule_arm_id
from settings import settings

logger = logging.getLogger("RuleArmSleeves")

#: Share of PIPELINE_STEP_TIMEOUT_SECONDS the order loop may use by default.
_DEADLINE_FRACTION = 0.8

STOP_ATR_CLOSE_REASON = "stop_atr"
SIZING_SOURCE = "rule_arm"

# Entry-gate reasons (per study; stable strings for the report and tests).
ENTRY_NO_CANDIDATES = "no_candidates"
ENTRY_CANDIDATES_MALFORMED = "candidates_malformed"
ENTRY_STALE = "late_open"
ENTRY_BEFORE_START = "before_study_start"
ENTRY_PAUSED = "paused"
ENTRY_NOT_ACTIVE = "study_not_active"
ENTRY_PLAN_ERROR = "plan_error"

# Per-sleeve skip reasons added on top of the planner's.
SKIP_QUOTE_UNMEASURED = "quote_unmeasured"
SKIP_WEIGHT_UNMEASURED = "weight_unmeasured"
SKIP_EQUITY_UNMEASURED = "sleeve_equity_unmeasured"
SKIP_MARK_ESTIMATED = "position_mark_estimated"
SKIP_QTY_ZERO = "qty_rounds_to_zero"
SKIP_SLEEVE_CASH = "sleeve_cash_exhausted"
SKIP_ACCOUNT_CASH = "account_cash_insufficient"
SKIP_GROSS_CAP = "gross_cap"
SKIP_GROSS_UNKNOWN = "gross_or_equity_unknown"
SKIP_ABANDONED = "cycle_abandoned"
SKIP_KILL_SWITCH = "kill_switch_active"

HOLD_NO_ROW = "no_row"
HOLD_NOT_TRIGGERED = "not_triggered"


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
    "decided_at", "cycle_block", "entry_count_unavailable"}}`` --
    ``entry_reason`` None means the arms evaluated the candidates.
    ``sleeves``: one row per sleeve: ``strategy_id``, ``study``, ``arm``,
    ``experiment_arm``, ``entries_allowed``, ``sleeve_equity``,
    ``realized_pnl``, ``unrealized_pnl``, ``gross`` (|market value| held at
    cycle start), ``held``, ``held_no_row``, ``exits`` (symbol, close_reason,
    detail), ``orders`` (symbol, side, qty, status, error, plus close_reason
    or weight), ``skips`` (``{reason: count}``: the planner's and the
    runner's). ``deferred``: orders not sent before the deadline."""

    ran: bool
    reason: Optional[str]
    generated_at: str
    session_date: Optional[str] = None
    skipped_risk_checks: List[str] = field(default_factory=list)
    deferred: int = 0
    #: Combined |market value| of all rule-arm sleeves at cycle start, the
    #: cap (fraction x account equity) and the account equity it used.
    gross: Optional[float] = None
    gross_cap: Optional[float] = None
    account_equity: Optional[float] = None
    studies: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    sleeves: List[Dict[str, Any]] = field(default_factory=list)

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


def _utc(dt: Any) -> Optional[datetime]:
    if dt is None:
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


def _cooldown_since(now: datetime) -> Optional[datetime]:
    """Start (naive UTC) of the stop re-entry cooldown window, or None when
    ``PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS`` is 0. The sleeves' ATR stop
    is always on (the arm's multiple), so unlike live the window does not
    depend on ``PAPER_PIPELINE_ATR_STOP_MULTIPLE`` (the study is paused
    whenever that differs from arm A anyway). Unreadable -> the registered
    default of 5 days (fail closed)."""
    from execution.paper_entry_rules import cooldown_since_utc

    try:
        days = int(getattr(settings, "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS", 5))
    except (TypeError, ValueError):
        days = 5
    if days <= 0:
        return None
    return cooldown_since_utc(now, days)


@dataclass
class _Sleeve:
    strategy_id: str
    study: Any
    arm: str
    multiple: float
    positions: List[Any] = field(default_factory=list)
    entries_allowed: bool = False
    realized: float = 0.0
    unrealized: float = 0.0
    equity: float = float("nan")
    gross: float = 0.0
    mark_estimated: bool = False
    held_no_row: List[str] = field(default_factory=list)
    exits: List[Dict[str, Any]] = field(default_factory=list)
    skips: Dict[str, int] = field(default_factory=dict)
    orders: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def experiment_arm(self) -> str:
        return experiment_arm_tag(self.study.study_id, self.arm)

    def skip(self, reason: str, n: int = 1) -> None:
        self.skips[reason] = self.skips.get(reason, 0) + int(n)

    def held_longs(self) -> List[Any]:
        out = []
        for p in self.positions:
            try:
                q = float(p.qty)
            except (TypeError, ValueError):
                continue
            if math.isfinite(q) and q > 0:
                out.append(p)
        return out


def _read_cycle_state(store: Any, sids: Sequence[str], held_sids: Sequence[str],
                      day_start: datetime, day_end: datetime,
                      cooldown_since: Optional[datetime]) -> Dict[str, Any]:
    """Every store read the cycle needs, in one thread hop. A failed read is
    recorded as None for that sleeve (the caller fails closed), never 0."""
    out: Dict[str, Any] = {"stats": None, "entries_today": {}, "cooldown": {}, "indicators": {}}
    try:
        out["stats"] = store.closed_trade_stats_by_strategy(list(sids)) or {}
    except Exception as exc:  # noqa: BLE001 -- realized P&L unknown: no new entries
        logger.warning("rule-arm sleeves: closed-trade stats unreadable (%s)", exc)
    for sid in sids:
        try:
            out["entries_today"][sid] = int(store.count_filled_buys_between(sid, day_start, day_end))
        except Exception as exc:  # noqa: BLE001
            logger.warning("rule-arm sleeves %s: today's BUY count unreadable (%s)", sid, exc)
            out["entries_today"][sid] = None
        if cooldown_since is None:
            out["cooldown"][sid] = set()
        else:
            try:
                out["cooldown"][sid] = set(store.symbols_closed_with_reason_since(
                    sid, STOP_ATR_CLOSE_REASON, cooldown_since))
            except Exception as exc:  # noqa: BLE001
                logger.warning("rule-arm sleeves %s: stop history unreadable (%s)", sid, exc)
                out["cooldown"][sid] = None
    for sid in held_sids:
        try:
            out["indicators"][sid] = store.open_position_entry_indicators(sid) or {}
        except Exception as exc:  # noqa: BLE001 -- the stop falls back to the row ATR
            logger.warning("rule-arm sleeves %s: entry snapshots unreadable (%s); stops use the "
                           "current row ATR", sid, exc)
            out["indicators"][sid] = {}
    return out


def _exit_for(pos: Any, row: Mapping[str, Any], multiple: float,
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
    decision, why = evaluate_atr_stop(
        symbol=sym,
        entry_price=getattr(pos, "avg_entry_price", None),
        price=row.get("Price"),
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
    )
    detail = (f"price {decision.price_at_decision:.6g} <= stop {decision.stop_level:.6g} "
              f"(entry {decision.entry_price:.6g} - {decision.multiple:g} x ATR "
              f"{decision.atr:.6g} [{decision.atr_source}])")
    return {"close_reason": STOP_ATR_CLOSE_REASON, "detail": detail, "decision_context": ctx}, "triggered"


def _entry_context(row: Mapping[str, Any], sleeve: _Sleeve, leg: Mapping[str, Any],
                   cand: Mapping[str, Any], *, weight: float, price: float,
                   decided_at: datetime, macro_dto: Any) -> Dict[str, Any]:
    """main_pipeline's entry context (``atr_at_entry`` for the stop anchor)
    with the arm's provenance and decision added. Never raises."""
    from execution.trade_context import build_entry_context

    ctx = build_entry_context(row, sizing_source=SIZING_SOURCE, effective_weight=weight,
                              equity=sleeve.equity, price=price, macro_dto=macro_dto)
    try:
        ctx["provenance_tag"] = f"rule_arm:{sleeve.study.study_id}:{sleeve.arm}"[:100]
        ind = json.loads(ctx.get("key_indicators_json") or "{}")
        if isinstance(ind, dict):
            ind["sector"] = leg.get("sector")
            ind["rule_arm"] = _json_safe({
                "study_id": sleeve.study.study_id, "arm": sleeve.arm,
                "strategy_id": sleeve.strategy_id, "weight": weight,
                "sector": leg.get("sector"), "decided_at": decided_at,
                "live_outcome": cand.get("outcome"), "live_reason": cand.get("reason"),
                "atr_multiple": sleeve.multiple, "sleeve_equity": sleeve.equity,
            })
            ctx["key_indicators_json"] = json.dumps(_json_safe(ind), sort_keys=True, allow_nan=False)
        ctx["decision_rationale"] = (
            f"rule-arm sleeve {sleeve.strategy_id}: arm {sleeve.arm} entry at weight "
            f"{weight:.4f} (live {cand.get('outcome')}: {cand.get('reason')})")[:500]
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
    day = et_session_date(decided)
    if day < study.start_date:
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
) -> RuleArmSleeveReport:
    """Exit, then enter, every rule-arm sleeve for one cycle. Never raises.

    ``entry_candidates``: ``main_orchestrator._publish_entry_candidates``'s
    dict (``decided_at``, ``candidates``, ``kill_switch_active``) or None.
    ``rows_by_symbol``: ``{SYMBOL: dashboard row}`` (dashboard rows plus the
    rule-study observe-only rows; for duplicates the exit-signal row).
    ``may_persist`` is re-checked before every order. ``deadline_s`` is a
    budget from the start of this call (default
    ``0.8 x PIPELINE_STEP_TIMEOUT_SECONDS``)."""
    now = _utc(now) or datetime.now(timezone.utc)
    report = RuleArmSleeveReport(False, None, now.isoformat())
    t0 = clock()

    def _may_persist() -> bool:
        if may_persist is None:
            return True
        try:
            return bool(may_persist())
        except Exception as exc:  # noqa: BLE001 -- unknown: write nothing
            logger.warning("rule-arm sleeves: may_persist raised (%s); placing nothing more", exc)
            return False

    try:
        if not getattr(settings, "RULE_ARM_SLEEVES_ENABLED", True):
            report.reason = "RULE_ARM_SLEEVES_ENABLED is off"
            return report
        if getattr(settings, "ADVISORY_ONLY", True):
            report.reason = "ADVISORY_ONLY: paper order submission is quarantined"
            return report
        from execution.broker_selection import resolve_broker_backend

        if resolve_broker_backend() is None:
            report.reason = "going live: the automated paper path places no orders"
            return report
        from shared.market_hours import et_session_date, is_us_market_open_now

        if not (market_open or is_us_market_open_now)(now):
            report.reason = "US market closed"
            return report
        session = et_session_date(now)
        report.session_date = session.isoformat()

        from execution.rule_studies import KIND_ENTRY, get_study, pause_reason

        active = entry_studies(studies)
        sleeve_cash = float(getattr(settings, "RULE_ARM_SLEEVE_CASH", 5000.0))
        cap_frac = float(getattr(settings, "RULE_ARM_MAX_ACCOUNT_FRACTION", 0.25))

        if broker is None:
            from execution.fmp_paper_broker import FMPPaperBroker

            broker = FMPPaperBroker()
        store = broker.store
        open_pos = await broker.get_open_positions()

        # The sleeves: every arm of every active entry study, plus any held
        # sleeve of a registered entry study that is no longer active (exits
        # only, so a closed study's positions are still managed).
        sleeves: Dict[str, _Sleeve] = {}
        for st in active:
            for arm in st.arm_ids:
                sid = rule_arm_id(st.study_id, arm)
                sleeves[sid] = _Sleeve(sid, st, arm, float(st.arms[arm]))
        foreign: Set[str] = set()
        for p in open_pos:
            parsed = parse_rule_arm_id(getattr(p, "strategy_id", None))
            if parsed is None:
                continue
            sid = p.strategy_id
            if sid not in sleeves:
                st = next((s for s in (studies or ()) if s.study_id == parsed[0]), None) \
                    or get_study(parsed[0])
                if st is None or getattr(st, "kind", None) != KIND_ENTRY or parsed[1] not in st.arms:
                    foreign.add(sid)  # not an entry-study sleeve: never touched here
                    continue
                sleeves[sid] = _Sleeve(sid, st, parsed[1], float(st.arms[parsed[1]]))
            sleeves[sid].positions.append(p)
        if not sleeves:
            report.reason = "no active entry study"
            return report

        rows = _upper_rows(rows_by_symbol)
        sids = sorted(sleeves)
        held_sids = sorted(s for s in sids if sleeves[s].positions)
        from execution.paper_entry_rules import et_day_bounds_utc

        day_start, day_end = et_day_bounds_utc(now)
        cooldown_since = _cooldown_since(now)
        state = await asyncio.to_thread(_read_cycle_state, store, sids, held_sids,
                                        day_start, day_end, cooldown_since)
        stats = state["stats"]

        # Equity and gross per sleeve, and all sleeves' combined gross.
        nan = float("nan")
        total_gross = 0.0
        for sid in sids:
            sl = sleeves[sid]
            unreal, gross = 0.0, 0.0
            for p in sl.positions:
                try:
                    unreal += float(p.unrealized_pl)
                    gross += abs(float(p.market_value))
                except (TypeError, ValueError):
                    unreal, gross = nan, nan
                if bool(getattr(p, "mark_is_estimated", False)):
                    sl.mark_estimated = True
            sl.unrealized, sl.gross = unreal, gross
            sl.realized = (float((stats.get(sid) or {}).get("realized_pnl") or 0.0)
                           if stats is not None else nan)
            sl.equity = sleeve_equity(sleeve_cash, sl.realized, sl.unrealized)
            total_gross += gross
        report.gross = _json_num(total_gross)

        # -- Exits: every held position, every cycle --------------------------
        sell_orders: List[PlannedOrder] = []
        exiting: Dict[str, Set[str]] = {}
        for sid in held_sids:
            sl = sleeves[sid]
            inds = state["indicators"].get(sid) or {}
            for p in sl.held_longs():
                sym = str(p.symbol).upper()
                row = rows.get(sym)
                if row is None:
                    sl.held_no_row.append(sym)
                    sl.skip(f"hold:{HOLD_NO_ROW}")
                    continue
                try:
                    ex, why = _exit_for(p, row, sl.multiple, inds.get(sym))
                except Exception as exc:  # noqa: BLE001 -- unevaluated: hold, never guess
                    logger.warning("rule-arm sleeves %s %s: exit check failed (%s)", sid, sym, exc)
                    sl.skip("hold:exit_check_error")
                    continue
                if ex is None:
                    if why != HOLD_NOT_TRIGGERED:
                        sl.skip(f"hold:{why}")
                    continue
                px = _positive_finite(row.get("Price"))
                qty = float(p.qty)
                sl.exits.append({"symbol": sym, "close_reason": ex["close_reason"],
                                 "detail": ex["detail"]})
                exiting.setdefault(sid, set()).add(sym)
                sell_orders.append(PlannedOrder(
                    sid, "sell", qty, False, True, qty, symbol=sym,
                    meta={"close_reason": ex["close_reason"], "price": px,
                          "decision_context": ex["decision_context"],
                          "mark": (abs(float(p.market_value)) / qty) if qty else nan}))

        # -- Entries: only unpaused, this session's candidates ---------------
        buy_lists: Dict[str, List[PlannedOrder]] = {sid: [] for sid in sids}
        kill_known = (entry_candidates or {}).get("kill_switch_active") \
            if isinstance(entry_candidates, Mapping) else None
        max_w = getattr(settings, "MAX_POSITION_WEIGHT", None)
        for st in active:
            info: Dict[str, Any] = {"paused": None, "entry_reason": None, "candidates": 0,
                                    "decided_at": None, "cycle_block": None,
                                    "entry_count_unavailable": False}
            report.studies[st.study_id] = info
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
                continue
            arm_states = {}
            from execution.entry_rule_arms import ArmState, plan_entry_arm_legs
            from execution.paper_entry_rules import UNKNOWN_SECTOR, row_sector

            plan_rows: Dict[str, Mapping[str, Any]] = dict(rows)
            for arm in st.arm_ids:
                sid = rule_arm_id(st.study_id, arm)
                sl = sleeves[sid]
                sl.entries_allowed = True
                prof = st.entry_profiles.get(arm)
                today = state["entries_today"].get(sid)
                cooled = state["cooldown"].get(sid)
                if cooled is None or (today is None and prof is not None
                                      and prof.max_new_entries_per_day):
                    continue  # unknown cooldown / daily count: arm_state_unavailable
                open_syms = frozenset(str(p.symbol).upper() for p in sl.held_longs())
                inds = state["indicators"].get(sid) or {}
                for sym in open_syms:
                    # Sector of a held name: the row's, else what the sleeve
                    # recorded at entry, else UNKNOWN (as the live budget).
                    row = plan_rows.get(sym)
                    if row is not None and row_sector(row) != UNKNOWN_SECTOR:
                        continue
                    rec = (inds.get(sym) or {}).get("sector") if isinstance(inds.get(sym), Mapping) else None
                    if rec:
                        base = dict(row) if row is not None else {}
                        base["sector"] = rec
                        plan_rows[sym] = base
                arm_states[arm] = ArmState(open_symbols=open_syms, entries_today=int(today or 0),
                                           cooldown_symbols=frozenset(cooled))
            plan = plan_entry_arm_legs(
                st, cands, arm_states, decided_at=decided,
                cycle_id=str((entry_candidates or {}).get("cycle_id") or ""),
                pre_study_open_symbols=(), rows_by_symbol=plan_rows,
                max_position_weight=max_w, kill_switch_active=kill_known,
            )
            info["cycle_block"] = plan.cycle_block
            info["entry_count_unavailable"] = bool(plan.entry_count_unavailable)
            if plan.error is not None:
                info["entry_reason"] = f"{ENTRY_PLAN_ERROR}:{plan.error}"
                continue
            for arm in st.arm_ids:
                for r, n in (plan.skipped.get(arm) or {}).items():
                    sleeves[rule_arm_id(st.study_id, arm)].skip(r, n)
            by_sym = {str((c or {}).get("symbol") or "").strip().upper(): c
                      for c in cands if isinstance(c, Mapping)}
            for leg in plan.legs:
                sid = rule_arm_id(st.study_id, leg["arm"])
                sl = sleeves[sid]
                sym = leg["symbol"]
                if sl.mark_estimated:
                    sl.skip(SKIP_MARK_ESTIMATED)
                    continue
                if not (math.isfinite(sl.equity) and sl.equity > 0):
                    sl.skip(SKIP_EQUITY_UNMEASURED)
                    continue
                weight = _positive_finite(leg.get("weight"))
                if weight is None:
                    sl.skip(SKIP_WEIGHT_UNMEASURED)
                    continue
                row = rows.get(sym)
                px = _positive_finite(row.get("Price")) if row is not None else None
                if px is None:
                    sl.skip(SKIP_QUOTE_UNMEASURED)
                    continue
                qty = _qty(weight * sl.equity / px)
                if qty <= 0:
                    sl.skip(SKIP_QTY_ZERO)
                    continue
                ctx = _entry_context(row, sl, leg, by_sym.get(sym, {}), weight=weight, price=px,
                                     decided_at=decided, macro_dto=macro_dto)
                buy_lists[sid].append(PlannedOrder(
                    sid, "buy", qty, False, False, qty, symbol=sym,
                    meta={"price": px, "weight": weight, "decision_context": ctx}))

        # -- Combined gross cap (closing orders free room first) -------------
        account = await broker.get_account()
        try:
            acct_equity = float(getattr(account, "equity", nan))
        except (TypeError, ValueError):
            acct_equity = nan
        report.account_equity = _json_num(acct_equity)
        rr: List[PlannedOrder] = []
        for i in range(max((len(b) for b in buy_lists.values()), default=0)):
            rr.extend(b[i] for _sid, b in sorted(buy_lists.items()) if i < len(b))
        if rr:
            if math.isfinite(acct_equity) and acct_equity > 0 and math.isfinite(total_gross):
                cap = cap_frac * acct_equity
                report.gross_cap = _json_num(cap)
                plans = [SleevePlan(o.strategy_id, nan, nan, orders=[o]) for o in sell_orders]
                plans += [SleevePlan(o.strategy_id, nan, nan, orders=[o]) for o in rr]

                def _price_of(o: PlannedOrder) -> float:
                    if o.closing:
                        return float((o.meta or {}).get("mark", nan))
                    return float((o.meta or {}).get("price", nan))

                apply_gross_cap(plans, current_gross=total_gross, cap=cap, price=_price_of,
                                cap_name="RULE_ARM_MAX_ACCOUNT_FRACTION")
                kept = {id(o) for p in plans for o in p.orders}
                for o in rr:
                    if id(o) not in kept:
                        sleeves[o.strategy_id].skip(SKIP_GROSS_CAP)
                rr = [o for o in rr if id(o) in kept]
            else:
                for o in rr:
                    sleeves[o.strategy_id].skip(SKIP_GROSS_UNKNOWN)
                rr = []
        elif math.isfinite(acct_equity) and acct_equity > 0:
            report.gross_cap = _json_num(cap_frac * acct_equity)

        if not sell_orders and not rr:
            report.ran = True
            _fill_report(report, sleeves, sids)
            logger.info("rule-arm sleeves: %d sleeves, nothing to trade (session %s)",
                        len(sids), session)
            return report

        # -- Submit -----------------------------------------------------------
        from execution.broker_base import OrderIntent, OrderPriority, OrderSide, OrderType
        from execution.kill_switch import KillSwitchActiveError
        from execution.order_manager import OrderManager
        from execution.priority_queue import RateWindowPacer
        from execution.risk_gate import PreTradeRiskGate, RiskContext
        from execution import start_of_day_equity as sod

        if account is not None and not any(getattr(p, "mark_is_estimated", False) for p in open_pos):
            def _record_sod(eq=getattr(account, "equity", None)):
                if not _may_persist():
                    return sod.get(now)
                return sod.record_if_new_session(eq, now)

            start_of_day_equity = await asyncio.to_thread(_record_sod)
        else:
            start_of_day_equity = await asyncio.to_thread(sod.get, now)

        risk_skip = sleeve_risk_skip()
        report.skipped_risk_checks = sorted(risk_skip)
        om = OrderManager(broker, dry_run=dry_run, risk_gate=PreTradeRiskGate(),
                          risk_skip=risk_skip)
        pacer = pacer if pacer is not None else RateWindowPacer(
            getattr(settings, "MAX_ORDER_RATE_PER_MIN", None))
        if deadline_s is None:
            deadline_s = _DEADLINE_FRACTION * float(
                getattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 1800) or 1800)
        try:
            cash_now = float(getattr(account, "cash", nan))
        except (TypeError, ValueError):
            cash_now = nan
        _any_short, ft_reserve = sleeve_short_reserve(open_pos)
        # Each sleeve's own free cash: its equity minus what the names it
        # keeps are worth now (this cycle's exits free their value).
        free_cash: Dict[str, float] = {}
        for sid in sids:
            sl = sleeves[sid]
            kept_value = 0.0
            for p in sl.positions:
                if str(p.symbol).upper() in exiting.get(sid, set()):
                    continue
                try:
                    kept_value += abs(float(p.market_value))
                except (TypeError, ValueError):
                    kept_value = nan
            free_cash[sid] = sl.equity - kept_value

        halted = False

        def _note(o: PlannedOrder, status: str, error: Optional[str] = None) -> None:
            row: Dict[str, Any] = {"symbol": o.symbol, "side": o.side, "qty": o.qty,
                                   "status": status, "error": error}
            if o.closing:
                row["close_reason"] = (o.meta or {}).get("close_reason")
            else:
                row["weight"] = (o.meta or {}).get("weight")
            sleeves[o.strategy_id].orders.append(row)

        for o in sell_orders + rr:
            sl = sleeves[o.strategy_id]
            if halted:
                _note(o, "skipped", SKIP_KILL_SWITCH)
                continue
            if not _may_persist():
                # An abandoned cycle places nothing more: a paper order is a
                # durable write too.
                _note(o, "skipped", SKIP_ABANDONED)
                continue
            if clock() - t0 > float(deadline_s):
                report.deferred += 1
                _note(o, "deferred", "step deadline: retried next cycle")
                continue
            px = float((o.meta or {}).get("price") or nan)
            if not o.closing:
                cost = o.qty * px
                if not (math.isfinite(cost) and math.isfinite(free_cash[o.strategy_id])
                        and cost <= free_cash[o.strategy_id] + 1e-9):
                    sl.skip(SKIP_SLEEVE_CASH)
                    _note(o, "skipped", SKIP_SLEEVE_CASH)
                    continue
                need = cost * (1.0 + SHORT_COLLATERAL_CUSHION)
                free = cash_now - ft_reserve
                if not (math.isfinite(need) and math.isfinite(free) and need <= free):
                    sl.skip(SKIP_ACCOUNT_CASH)
                    _note(o, "skipped", SKIP_ACCOUNT_CASH)
                    continue
            try:
                intent = OrderIntent(
                    strategy_id=o.strategy_id, symbol=o.symbol,
                    side=OrderSide.BUY if o.side == "buy" else OrderSide.SELL,
                    qty=o.qty, order_type=OrderType.MARKET,
                    priority=OrderPriority.URGENT if o.closing else OrderPriority.NORMAL,
                    target_qty=abs(o.target_qty), allow_short=False,
                )
                intent.experiment_arm = sl.experiment_arm
                intent.decision_context = (o.meta or {}).get("decision_context")
                await pacer.wait_for_slot()
                ts = now + timedelta(seconds=max(0.0, clock() - t0))
                risk_ctx = RiskContext(
                    macro=macro_dto,
                    open_positions=list(sl.positions),
                    account=account,
                    current_prices={o.symbol: px} if math.isfinite(px) else {},
                    start_of_day_equity=start_of_day_equity,
                    timestamp=ts,
                    is_premium_sell_strategy=False,
                )
                res = await om.submit_order_with_idempotency(intent, timestamp=now,
                                                             risk_context=risk_ctx)
                _note(o, res.status.value, res.error_message)
                status = str(res.status.value).lower()
                try:
                    filled = float(res.filled_qty or 0.0)
                except (TypeError, ValueError):
                    filled = nan
                try:
                    fpx = float(res.filled_avg_price) if res.filled_avg_price else px
                except (TypeError, ValueError):
                    fpx = px
                ok = status in ("accepted", "filled", "partially_filled", "pending")
                has_fill = math.isfinite(filled) and filled > 0
                if o.side == "buy" and (ok or has_fill):
                    spent = max(o.qty * px, (filled if has_fill else 0.0) * fpx)
                    spent = spent if math.isfinite(spent) else float("inf")
                    cash_now -= spent
                    free_cash[o.strategy_id] -= spent
                elif o.side == "sell" and has_fill and math.isfinite(fpx):
                    cash_now += filled * fpx
            except KillSwitchActiveError as exc:
                logger.critical("rule-arm sleeves %s: kill switch active (%s)", o.strategy_id, exc)
                _note(o, "kill_switch", str(exc))
                halted = True
            except Exception as exc:  # noqa: BLE001 - one order never stops the rest
                logger.error("rule-arm sleeves %s %s: order failed: %s", o.strategy_id, o.symbol, exc)
                _note(o, "error", str(exc))

        report.ran = True
        _fill_report(report, sleeves, sids)
        n_sent = sum(1 for s in report.sleeves for r in s["orders"]
                     if r["status"] not in ("skipped", "deferred"))
        logger.info("rule-arm sleeves: %d sleeves, %d orders submitted, %d deferred (session %s)",
                    len(sids), n_sent, report.deferred, session)
        if foreign:
            logger.debug("rule-arm sleeves: left untouched (not entry-study sleeves): %s",
                         ", ".join(sorted(foreign)))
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
        report.sleeves.append({
            "strategy_id": sid, "study": sl.study.study_id, "arm": sl.arm,
            "experiment_arm": sl.experiment_arm, "entries_allowed": sl.entries_allowed,
            "sleeve_equity": _json_num(sl.equity), "realized_pnl": _json_num(sl.realized),
            "unrealized_pnl": _json_num(sl.unrealized), "gross": _json_num(sl.gross),
            "held": sorted(str(p.symbol).upper() for p in sl.held_longs()),
            "held_no_row": sorted(sl.held_no_row), "exits": list(sl.exits),
            "orders": list(sl.orders), "skips": dict(sorted(sl.skips.items())),
        })
