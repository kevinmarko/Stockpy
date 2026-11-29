"""Rule-study shadow ledger: virtual legs that mirror main_pipeline's paper entries.

Design: ``.claude/abc_rule_testing_pr_b_implementation_plan.md`` (Revision 2)
and the pre-registration in each study's doc (``docs/experiments/s2_atr_stop.md``).

Every new main_pipeline paper entry (ET entry date on or after a study's
``start_date``) opens one leg per study arm in ``rule_shadow_legs``
(``data/rule_shadow_store.py``), anchored on main_pipeline's own
``avg_entry_price`` and its entry-snapshot ATR. Each regular-hours cycle then
evaluates every open leg on the cycle's dashboard row, the SAME row for every
arm:

1. **Signal exit** -- the first row for the symbol has an upper-cased
   ``Action Signal`` in :data:`EXIT_SIGNALS` (the set main_pipeline acts on).
   The leg closes at the row ``Price`` with ``close_reason`` ``signal_<x>``.
2. **ATR stop** -- otherwise
   ``execution/paper_entry_rules.py::evaluate_atr_stop`` at the arm's
   multiple, anchored on the leg's entry price and entry ATR; closes at the
   row ``Price`` with ``close_reason`` ``stop_atr``.

Exits are evaluated on the legs that were open BEFORE this cycle's new legs
are opened. A leg with no row this cycle stays open and counts one missing
ET session (once per session); after
``data.rule_shadow_store.ROW_LOST_AFTER_SESSIONS`` consecutive sessions it
becomes ``row_lost``. A leg with no ATR at all (no entry snapshot ATR and no
row ATR at open) is stop-ineligible: signal exits only, never a guessed stop.

That is how EXIT studies (``kind="exit"``, S2) open legs. ENTRY studies
(``kind="entry"``, S3) never open legs from main_pipeline's entries: each arm
decides its own entries from the cycle's BUY candidates
(``entry_candidates``, the entry-decision recorder's rows) via
``execution/entry_rule_arms.py::plan_entry_arm_legs``. Their legs open at the
recorded decision price, keyed on the cycle's decision time, with a sizing
``weight``, only in the decision's own ET session, under the same
``may_persist`` / regular-hours / ``pause_reason`` gates; they then exit
through the same loop as every other leg (the study's one shared ATR
multiple). Their entry ATR is the decision row's ``ATR`` (what a live entry
snapshot would record), else none (the stop then reads the current row ATR).
Each cycle in which an entry study's arms evaluated the candidates (unpaused,
regular hours, persist allowed, no error; also a session with no BUY
candidate) records one ``rule_study_runs`` row, written in the SAME
transaction as that cycle's legs (``RuleShadowStore.open_legs_and_record_run``,
one ``may_persist`` check right before it), so the report knows which
sessions were observed and no cycle's legs exist without their marker. Its
status is ``"ok"``, or ``"unmeasured:<cause>"`` when the cycle state the arms
need was unknown (kill switch state unknown, live entry count unavailable):
such a session is not counted as observed.

Each cycle reads a bounded part of the ledger, not all of it
(``RuleShadowStore.read_ledger_window``): open legs, legs entered since the
previous ET day, stop closes inside the cooldown window, and every leg of a
symbol main_pipeline holds.

Nothing here places an order or touches the paper account: the paper store
is only read. Returns are priced with the paper broker's own cost model
(``execution/cost_model.py::TieredCostModel.calculate_cost``, one buy at
the entry price and one sell at the exit price, ``market`` orders, the
row's ``Market Cap`` tier or the model's unknown-cap fallback), and
``net_ret`` follows ``paper_closed_trades.realized_pnl_pct``'s definition:
P&L net of both legs' costs over the entry notional.

DEFERRAL studies (``kind="deferral"``, S4, study automation D2,
``.claude/study_automation_d2_s4_implementation_plan.md``) open an arm A leg
for each main_pipeline entry made in the pre/post session, in that session,
at the real fill (:func:`plan_deferral_entries`: the entry's ``entry_decisions``
row must say the same extended session), with a ``pending`` row in
``rule_shadow_deferrals`` written in the SAME transaction. Arm B is resolved
in the regular session (:func:`_resolve_deferrals`): A gone before the cycle
(``a_exited_first`` / ``a_lost``), the target session passed
(``b_missed_session`` / ``b_unpriced``), else on the first cycle that STARTED
at or after the target session's 09:30 ET open plus the bars-cache TTL (no
pre-open quote can price it) with a usable row ``Price``: cancelled when the
row is an exit or its ``Action Signal`` is not BUY / STRONG BUY, otherwise B
opens at that ``Price`` with A's entry ATR and qty. Both arms stop at the LIVE
``PAPER_PIPELINE_ATR_STOP_MULTIPLE`` each cycle (the one at open is recorded
per leg); a B leg's ``holding_days`` counts from its own ``opened_at``.

SIZING studies (``kind="sizing"``, S6, study automation D2,
``.claude/study_automation_d2_s6_implementation_plan.md``) open two legs (A
and B) for each main_pipeline entry, in the entry's own session and cycle
(regular, pre or post), at the real fill and the REAL qty, so both legs have
the same return (:func:`plan_sizing_entries`). The weights go in
``rule_shadow_sizing``, written in the SAME transaction: arm A's is the matched
``entry_decisions`` taken row's ``effective_weight`` (what live sizing logged
that cycle; never recomputed, so no Kelly is read here), arm B's the probe as
live applies it (``execution/paper_probe.py::probe_weight_for_row`` on the
same cycle's row: base x min(Regime_Multiplier, 1), 0 with a reason where live
would withhold it; equal to A on a probe-sized entry). Both legs stop at the
LIVE ``PAPER_PIPELINE_ATR_STOP_MULTIPLE`` each cycle (the one at open is
recorded) and count holding time from the real entry.

EXIT-RULES studies (``kind="exit_rules"``, S5, study automation D2,
``.claude/study_automation_d2_s5_implementation_plan.md`` sections 2.3-2.7)
open legs exactly as an exit study does (:func:`plan_new_legs`: one per arm,
at the real fill and the entry-snapshot ATR, in the entry's own session, any
paper session), at the multiple in force at activation (k_act, the resolved
``arms``), plus per-leg state: the high-water mark (starts at the entry
price) for every arm and, for an arm with a time stop, its due date
(``paper_entry_rules.time_stop_due``; NULL while the calendar is unknown,
recomputed at the start of each later phase 1). Each cycle every S5 leg is
evaluated by :func:`evaluate_exit_rules_leg` on the same row as every other
leg: the signal exit, the fixed stop, then the arm's trailing stop (B: mark -
k_act x ATR; ``stop_atr`` when A's level fires too, else ``stop_trailing``) or
its time stop (C: the first cycle in any session on or after the due date, at a
usable, guard-passing price; otherwise it waits and the wait is counted). The
mark is raised AFTER the exit check, from the price the cycle marks the leg
at, only for a leg still open and priced, behind the bad-price guard (a
guard-failing price is counted instead), in the same transaction as the
sighting; so cycle t's stop uses the mark through t - 1. In pre/post an
unpriced leg may close on the old quote for ``stop_atr`` / ``stop_trailing``
only, never for a time stop. From the hard-stop instant no new S5 legs open.

:func:`run_rule_shadow` never raises: any failure is logged and returned in
the summary's ``error`` field. Every write is preceded by a ``may_persist()``
call; the first False stops all further writes for the cycle.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import pandas as pd

logger = logging.getLogger(__name__)

# Must equal main_orchestrator.EXIT_SIGNALS (pinned by
# tests/test_rule_shadow.py); copied so this module stays off the
# orchestrator import chain.
EXIT_SIGNALS = frozenset({"SELL", "TRIM", "RISK REDUCE", "AVOID"})
# Must equal execution.trade_context.EXIT_SIGNAL_CLOSE_REASONS (pinned by a test).
SIGNAL_CLOSE_REASONS: Dict[str, str] = {
    "SELL": "signal_sell",
    "TRIM": "signal_trim",
    "RISK REDUCE": "signal_risk_reduce",
    "AVOID": "signal_avoid",
}
STOP_ATR_CLOSE_REASON = "stop_atr"
#: Exit-rules studies (S5): arm B's trailing stop (when A's fixed level did not
#: fire in the same cycle) and arm C's time stop.
STOP_TRAILING_CLOSE_REASON = "stop_trailing"
TIME_STOP_CLOSE_REASON = "time_stop"
#: The close reasons an S5 leg may take on the extended session's standing
#: (old) quote: the two price stops, never a signal exit or a time stop.
EXIT_RULES_OLD_QUOTE_REASONS = frozenset({STOP_ATR_CLOSE_REASON, STOP_TRAILING_CLOSE_REASON})
#: An S5 leg's time-stop state in one cycle (:func:`evaluate_exit_rules_leg`).
TIME_STOP_OFF = "off"  # the arm has no time stop
TIME_STOP_NOT_DUE = "not_due"
TIME_STOP_CALENDAR_UNAVAILABLE = "calendar_unavailable"  # due date NULL: no time stop yet
TIME_STOP_DUE = "due"  # due this cycle (a stop or signal closed it first, or it is about to be priced)
TIME_STOP_WAIT = "wait"  # due, but no usable, guard-passing price: holds, counted
TIME_STOP_FIRED = "fired"
#: Must equal execution.paper_entry_rules.STOP_SKIP_IMPLAUSIBLE_PRICE_RATIO
#: (pinned by a test): evaluate_atr_stop's reason when its bad-price guard
#: skipped the stop.
STOP_SKIP_IMPLAUSIBLE_PRICE_RATIO = "implausible_price_ratio"
PIPELINE_STRATEGY_ID = "main_pipeline"

ATR_SOURCE_ENTRY_SNAPSHOT = "entry_snapshot"
ATR_SOURCE_UNAVAILABLE = "unavailable"

SKIP_STOP_INELIGIBLE = "stop_ineligible_no_atr"

#: Deferral studies (S4): B opens only while the row's upper-cased
#: ``Action Signal`` is still one of these (operator answer 2: the literal column).
DEFERRAL_BUY_SIGNALS = frozenset({"BUY", "STRONG BUY"})
#: An entry's decision is the latest taken entry_decisions row decided at or
#: before ``entry_ts`` plus this (the fill lands just after the decision).
DEFERRAL_DECISION_SLACK = timedelta(seconds=1)
#: Margin on top of ``MARKET_DATA_BARS_TTL_SECONDS`` before B may open: a bars
#: fetch in flight across 09:30 is cached when it RETURNS, so its expiry can be
#: a little later than 09:30 + TTL.
DEFERRAL_FETCH_MARGIN_SECONDS = 60.0


@dataclass(frozen=True)
class LegExit:
    close_reason: str
    exit_price: Optional[float]
    detail: str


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
    try:
        ts = pd.Timestamp(dt)
    except (TypeError, ValueError):
        return None
    if pd.isna(ts):
        return None
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    return ts.to_pydatetime()


def _et_date(dt: datetime):
    from shared.market_hours import et_session_date

    return et_session_date(dt)


# ---------------------------------------------------------------------------
# Pure evaluation
# ---------------------------------------------------------------------------

def rows_by_symbol(dashboard_df: Optional[pd.DataFrame]) -> Dict[str, Mapping[str, Any]]:
    """``{SYMBOL: row}``; with duplicate rows the FIRST row wins (as in
    ``main_orchestrator._execute_broker_orders``'s ``rows_by_symbol``)."""
    out: Dict[str, Mapping[str, Any]] = {}
    if dashboard_df is None or getattr(dashboard_df, "empty", True):
        return out
    for row in dashboard_df.to_dict("records"):
        sym = str(row.get("Symbol", "") or "").strip().upper()
        if sym:
            out.setdefault(sym, row)
    return out


def exit_rows_by_symbol(dashboard_df: Optional[pd.DataFrame]) -> Dict[str, Mapping[str, Any]]:
    """``{SYMBOL: first row carrying an exit signal}``. The live path exits a
    symbol when ANY of its dashboard rows has an exit signal
    (``main_orchestrator``'s ``signal_exit_symbols`` and its per-record exit
    loop), so a duplicate HOLD row ahead of a SELL row must not hide the exit."""
    out: Dict[str, Mapping[str, Any]] = {}
    if dashboard_df is None or getattr(dashboard_df, "empty", True):
        return out
    for row in dashboard_df.to_dict("records"):
        sym = str(row.get("Symbol", "") or "").strip().upper()
        if sym and sym not in out and signal_exit_reason(row) is not None:
            out[sym] = row
    return out


def signal_exit_reason(row: Optional[Mapping[str, Any]]) -> Optional[str]:
    """``signal_<x>`` when the row's upper-cased Action Signal is an exit signal."""
    if row is None:
        return None
    sig = str(row.get("Action Signal", "") or "").strip().upper()
    if sig in EXIT_SIGNALS:
        return SIGNAL_CLOSE_REASONS[sig]
    return None


def evaluate_leg_exit(leg: Mapping[str, Any], row: Mapping[str, Any]) -> Tuple[Optional[LegExit], str]:
    """``(exit, reason)`` for one open leg on its symbol's dashboard row.

    Signal exit first (closes at the row Price; a missing/unusable Price
    still closes, with ``exit_price`` None so its return is unmeasured, never
    guessed). Otherwise the arm's ATR stop, with the live rule's ATR choice:
    the entry-snapshot ATR when the leg has one, else the CURRENT row ATR on
    every cycle (``paper_entry_rules.evaluate_atr_stop``).
    """
    from execution.paper_entry_rules import evaluate_atr_stop

    price = _positive_finite(row.get("Price"))
    reason = signal_exit_reason(row)
    if reason is not None:
        return LegExit(reason, price, "signal"), "signal"
    entry_atr = _positive_finite(leg.get("entry_atr"))  # None -> current row ATR
    mult = _positive_finite(leg.get("atr_multiple"))
    if mult is None:
        return None, SKIP_STOP_INELIGIBLE
    decision, why = evaluate_atr_stop(
        symbol=str(leg.get("symbol", "")),
        entry_price=leg.get("source_entry_price"),
        price=row.get("Price"),
        entry_atr=entry_atr,
        current_atr=row.get("ATR"),
        multiple=mult,
    )
    if decision is None:
        return None, why
    return LegExit(
        STOP_ATR_CLOSE_REASON, decision.price_at_decision,
        f"stop_level={decision.stop_level:.6g} atr={decision.atr:.6g} x{decision.multiple:g} "
        f"atr_source={decision.atr_source}",
    ), "triggered"


def guard_blocked_stop(leg: Mapping[str, Any], row: Mapping[str, Any]) -> Optional[float]:
    """The price / entry ratio when the ATR stop's bad-price guard
    (``paper_entry_rules.STOP_MIN_PRICE_RATIO``) blocked a stop that the arm's
    multiple would otherwise have fired on this row; else None.

    Backlog F3 (execution sweep P7). The guard itself is unchanged: the leg
    stays open, exactly as the live rule holds the position, and this only
    lets the ledger record the case so the S2 read can count it honestly
    (neither a stop hit nor silently dropped). None also when the stop could
    not have fired anyway (no ATR, no multiple, a signal exit, the price above
    the stop level, or the guard's upper band: a long above 2x entry is never
    stopped). Mirrors :func:`evaluate_leg_exit`'s ATR choice. Never raises.
    """
    from execution.paper_entry_rules import STOP_MIN_PRICE_RATIO

    try:
        if signal_exit_reason(row) is not None:
            return None
        entry = _positive_finite(leg.get("source_entry_price"))
        px = _positive_finite(row.get("Price"))
        mult = _positive_finite(leg.get("atr_multiple"))
        if entry is None or px is None or mult is None:
            return None
        ratio = px / entry
        if not ratio < STOP_MIN_PRICE_RATIO:
            return None
        atr = _positive_finite(leg.get("entry_atr"))
        if atr is None:
            atr = _positive_finite(row.get("ATR"))
        if atr is None:
            return None
        return ratio if px <= entry - mult * atr else None
    except Exception:  # noqa: BLE001 -- a disclosure, never a reason to fail the cycle
        return None


def _iso_date(value: Any) -> Optional[date]:
    """A ``date`` from a date / ``YYYY-MM-DD`` string; None otherwise (NaN,
    None, malformed)."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def _exit_profile(profiles: Mapping[str, Any], arm: Any) -> Any:
    """The arm's :class:`execution.rule_studies.ExitArmProfile`; the live rule
    (no trailing, no time stop) for an arm the study does not list."""
    from execution.rule_studies import ExitArmProfile

    prof = profiles.get(str(arm)) if profiles else None
    return prof if prof is not None else ExitArmProfile()


def _time_stop_state(leg: Mapping[str, Any], profile: Any, session_date: Any) -> Tuple[str, Optional[date]]:
    """``(state, due)`` of an S5 leg's time stop before the price check:
    off, calendar_unavailable (due date NULL), not_due, or due."""
    if getattr(profile, "time_stop_sessions", None) is None:
        return TIME_STOP_OFF, None
    due = _iso_date(leg.get("time_stop_due_date"))
    if due is None:
        return TIME_STOP_CALENDAR_UNAVAILABLE, None
    today = _iso_date(session_date)
    if today is None or today < due:
        return TIME_STOP_NOT_DUE, due
    return TIME_STOP_DUE, due


def evaluate_exit_rules_leg(
    leg: Mapping[str, Any],
    row: Mapping[str, Any],
    profile: Any,
    *,
    session_date: Any,
) -> Tuple[Optional[LegExit], str, str]:
    """``(exit, reason, time_stop_state)`` for one open exit-rules (S5) leg on
    its symbol's row, in a fixed order:

    1. the signal exit (closes at the row Price; an unusable Price still
       closes, unmeasured, as :func:`evaluate_leg_exit`);
    2. the fixed stop at entry - k x ATR (``stop_atr``; the leg's stored
       multiple, the live rule's ATR choice and guard);
    3. arm B (``profile.trailing``): the trailing stop at high-water mark -
       k x ATR (``stop_trailing``; the mark is the leg's stored one, so the
       mark through the PREVIOUS cycle). Checked after the fixed level, so
       a cycle where both fire closes ``stop_atr`` as A does;
    4. arm C (``profile.time_stop_sessions``): on or after the leg's due date
       (``session_date`` is the cycle's ET date), the time stop closes at the
       row Price when it is usable and passes the bad-price guard
       (``time_stop``); otherwise it waits (``TIME_STOP_WAIT``, no exit). A
       NULL due date is ``TIME_STOP_CALENDAR_UNAVAILABLE``: no time stop yet.
       It needs no ATR.

    ``reason`` is the fixed stop's skip reason when nothing fires (as
    :func:`evaluate_leg_exit`'s). Pure; never raises on a malformed leg."""
    from execution.paper_entry_rules import (STOP_MAX_PRICE_RATIO, STOP_MIN_PRICE_RATIO, evaluate_atr_stop,
                                             evaluate_trailing_stop)

    price = _positive_finite(row.get("Price"))
    state, due = _time_stop_state(leg, profile, session_date)
    reason = signal_exit_reason(row)
    if reason is not None:
        return LegExit(reason, price, "signal"), "signal", state
    entry_atr = _positive_finite(leg.get("entry_atr"))  # None -> current row ATR
    mult = _positive_finite(leg.get("atr_multiple"))
    why = SKIP_STOP_INELIGIBLE
    if mult is not None:
        decision, why = evaluate_atr_stop(
            symbol=str(leg.get("symbol", "")), entry_price=leg.get("source_entry_price"),
            price=row.get("Price"), entry_atr=entry_atr, current_atr=row.get("ATR"), multiple=mult,
        )
        if decision is not None:
            return LegExit(
                STOP_ATR_CLOSE_REASON, decision.price_at_decision,
                f"stop_level={decision.stop_level:.6g} atr={decision.atr:.6g} x{decision.multiple:g} "
                f"atr_source={decision.atr_source}",
            ), "triggered", state
        if getattr(profile, "trailing", False) is True:
            trail, _twhy = evaluate_trailing_stop(
                symbol=str(leg.get("symbol", "")), entry_price=leg.get("source_entry_price"),
                high_water=leg.get("high_water_price"), price=row.get("Price"), entry_atr=entry_atr,
                current_atr=row.get("ATR"), multiple=mult,
            )
            if trail is not None:
                return LegExit(
                    STOP_TRAILING_CLOSE_REASON, trail.price_at_decision,
                    f"stop_level={trail.stop_level:.6g} high_water={trail.high_water:.6g} "
                    f"atr={trail.atr:.6g} x{trail.multiple:g} atr_source={trail.atr_source}",
                ), "triggered", state
    if state != TIME_STOP_DUE:
        return None, why, state
    entry = _positive_finite(leg.get("source_entry_price"))
    if price is not None and entry is not None and STOP_MIN_PRICE_RATIO <= price / entry <= STOP_MAX_PRICE_RATIO:
        return LegExit(
            TIME_STOP_CLOSE_REASON, price,
            f"due={due.isoformat() if due else None} sessions={getattr(profile, 'time_stop_sessions', None)}",
        ), "triggered", TIME_STOP_FIRED
    return None, why, TIME_STOP_WAIT


def exit_rules_guard_blocked(leg: Mapping[str, Any], row: Mapping[str, Any], profile: Any) -> Optional[float]:
    """:func:`guard_blocked_stop` for an S5 leg: the price / entry ratio when
    the bad-price guard blocked a stop that the arm's highest level (A's fixed
    level; for arm B its trailing level, high-water mark - k x ATR, which is
    never below it) would otherwise have fired on this row; else None. A
    disclosure only (the leg stays open). Never raises."""
    from execution.paper_entry_rules import STOP_MIN_PRICE_RATIO

    try:
        if getattr(profile, "trailing", False) is not True:
            return guard_blocked_stop(leg, row)
        if signal_exit_reason(row) is not None:
            return None
        entry = _positive_finite(leg.get("source_entry_price"))
        px = _positive_finite(row.get("Price"))
        mult = _positive_finite(leg.get("atr_multiple"))
        if entry is None or px is None or mult is None:
            return None
        ratio = px / entry
        if not ratio < STOP_MIN_PRICE_RATIO:
            return None
        atr = _positive_finite(leg.get("entry_atr"))
        if atr is None:
            atr = _positive_finite(row.get("ATR"))
        if atr is None:
            return None
        mark = max(_positive_finite(leg.get("high_water_price")) or entry, entry)
        return ratio if px <= mark - mult * atr else None
    except Exception:  # noqa: BLE001 -- a disclosure, never a reason to fail the cycle
        return None


def leg_returns(
    entry_price: Any,
    exit_price: Any,
    *,
    qty: Any = None,
    market_cap: Any = None,
    cost_model: Any = None,
) -> Tuple[Optional[float], Optional[float]]:
    """``(gross_ret, net_ret)`` of a long round trip; ``(None, None)`` when
    either price is unusable. ``net_ret`` deducts the paper broker's cost
    model on both sides over the entry notional (``realized_pnl_pct``'s
    definition). ``qty`` only affects the per-share terms (FINRA TAF); an
    unknown qty prices one share."""
    entry = _positive_finite(entry_price)
    exit_ = _positive_finite(exit_price)
    if entry is None or exit_ is None:
        return None, None
    gross = exit_ / entry - 1.0
    q = _positive_finite(qty) or 1.0
    mc = _positive_finite(market_cap)
    try:
        if cost_model is None:
            from execution.cost_model import TieredCostModel

            cost_model = TieredCostModel()
        buy = float(cost_model.calculate_cost("buy", q, entry, "market", mc)["total_dollars"])
        sell = float(cost_model.calculate_cost("sell", q, exit_, "market", mc)["total_dollars"])
    except Exception as exc:  # noqa: BLE001 -- net unmeasured, gross still honest
        logger.warning("Rule shadow: cost model failed (%s); net return unavailable.", exc)
        return gross, None
    notional = entry * q
    if notional < 1e-12:
        return gross, None
    net = ((exit_ - entry) * q - buy - sell) / notional
    return gross, (net if math.isfinite(net) else None)


def holding_days(source_entry_ts: Any, exit_ts: Any) -> Optional[float]:
    a, b = _utc(source_entry_ts), _utc(exit_ts)
    if a is None or b is None:
        return None
    return (b - a).total_seconds() / 86400.0


def _is_sizing_study(study: Any) -> bool:
    from execution.rule_studies import KIND_SIZING

    return getattr(study, "kind", None) == KIND_SIZING


def _is_exit_rules_study(study: Any) -> bool:
    from execution.rule_studies import KIND_EXIT_RULES

    return getattr(study, "kind", None) == KIND_EXIT_RULES


def plan_new_legs(
    study: Any,
    *,
    positions: Iterable[Mapping[str, Any]],
    entry_ts_by_symbol: Mapping[str, Any],
    entry_indicators_by_symbol: Mapping[str, Any],
    rows: Mapping[str, Mapping[str, Any]],
    existing_entries: Set[Tuple[str, str, datetime]],
    now: Optional[datetime] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    """Legs to open for one study: one per arm for each main_pipeline long
    position whose ET entry date is on/after the study start and that has
    no leg yet. Returns ``(legs, skipped {symbol: reason})``.

    With ``now``, a leg opens only in its entry's own ET session. An entry
    whose legs could not open that day (step disabled, paused or failing)
    is skipped as ``late_open``: by then the arms may already have missed
    exit rows, and its entry may have been made under a different live rule,
    so it would not be a clean pair.

    Exit studies only: an entry study (``kind="entry"``) gets no legs here
    (its arms decide their own entries, :func:`_open_entry_study_legs`).

    An exit-rules study (S5) gets the same legs, at its resolved multiple
    (k_act), each with its exit state: ``high_water_price`` = the entry price
    (``high_water_at`` = ``opened_at``, set by the store) and no guard skip
    yet; an arm with a time stop also gets ``time_stop_due_date``
    (``paper_entry_rules.time_stop_due``; None while the calendar is unknown)
    and no wait yet."""
    from execution.paper_entry_rules import entry_atr_from_indicators, time_stop_due

    legs: List[Dict[str, Any]] = []
    skipped: Dict[str, str] = {}
    if _is_entry_study(study) or _is_deferral_study(study) or _is_sizing_study(study):
        return legs, skipped
    exit_rules = _is_exit_rules_study(study)
    profiles = dict(getattr(study, "exit_profiles", None) or {}) if exit_rules else {}
    for pos in positions:
        sym = str(pos.get("symbol", "") or "").strip().upper()
        if not sym:
            continue
        qty = _positive_finite(pos.get("qty"))
        if qty is None:
            skipped[sym] = "not_long"
            continue
        entry_ts = _utc(entry_ts_by_symbol.get(sym))
        if entry_ts is None:
            skipped[sym] = "entry_ts_unavailable"
            continue
        if _et_date(entry_ts) < study.start_date:
            skipped[sym] = "before_study_start"
            continue
        key = (study.study_id, sym, entry_ts.replace(tzinfo=None))
        if key in existing_entries:
            continue
        if now is not None and _et_date(entry_ts) < _et_date(now):
            skipped[sym] = "late_open"
            continue
        entry_price = _positive_finite(pos.get("avg_entry_price"))
        if entry_price is None:
            skipped[sym] = "entry_price_unavailable"
            continue
        row = rows.get(sym) or {}
        # Entry-snapshot ATR only (the live rule's frozen ATR). Without one the
        # leg keeps entry_atr None and its stop reads the CURRENT row ATR each
        # cycle, exactly like evaluate_atr_stops; never freeze the row ATR here.
        atr = entry_atr_from_indicators(entry_indicators_by_symbol.get(sym))
        atr_source = ATR_SOURCE_ENTRY_SNAPSHOT if atr is not None else ATR_SOURCE_UNAVAILABLE
        for arm in study.arm_ids:
            leg = {
                "study_id": study.study_id,
                "arm": arm,
                "symbol": sym,
                "source_entry_ts": entry_ts,
                "source_entry_price": entry_price,
                "qty": qty,
                "market_cap": _positive_finite(row.get("Market Cap")),
                "atr_multiple": float(study.arms[arm]),
                "entry_atr": atr,
                "atr_source": atr_source,
            }
            if exit_rules:
                prof = _exit_profile(profiles, arm)
                leg["high_water_price"] = entry_price
                leg["high_water_guard_skips"] = 0
                n_sessions = getattr(prof, "time_stop_sessions", None)
                if n_sessions is not None:
                    due = time_stop_due(entry_ts, n_sessions)
                    leg["time_stop_due_date"] = due.isoformat() if due is not None else None
                    leg["time_stop_wait_cycles"] = 0
            legs.append(leg)
    return legs, skipped


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

class _PersistBlocked(Exception):
    pass


#: ``summary["settling"]`` / a study's ``info["settling"]``: its shadow read is
#: frozen (``execution/rule_study_queue.py::read_is_frozen``), so it opens no
#: new legs; its open legs still exit.
SETTLING_READ_FROZEN = "read_frozen"
#: ``summary["hard_stopped"]`` / a study's ``info["hard_stopped"]``: a deferral
#: (S4) or sizing (S6) study past its hard-stop instant opens no new legs (its
#: read's cohort ends there; batch review 11). Pending B deferrals still
#: resolve and open legs still exit.
HARD_STOP_REACHED = "hard_stop_reached"


def _settling(study: Any) -> bool:
    """True when the study's shadow read is frozen and usable. An unreadable,
    stale or pending frozen file is not frozen (the study keeps collecting)."""
    try:
        from execution.rule_study_queue import read_is_frozen  # noqa: PLC0415

        return bool(read_is_frozen(study))
    except Exception as exc:  # noqa: BLE001 -- unknown: keep collecting, as before
        logger.warning("Rule shadow %s: frozen-read check failed (%s); still collecting.",
                       getattr(study, "study_id", "?"), exc)
        return False


def _is_entry_study(study: Any) -> bool:
    from execution.rule_studies import KIND_ENTRY

    return getattr(study, "kind", None) == KIND_ENTRY


def _is_deferral_study(study: Any) -> bool:
    from execution.rule_studies import KIND_DEFERRAL

    return getattr(study, "kind", None) == KIND_DEFERRAL


def _setting(settings_obj: Any, name: str) -> Any:
    """``settings_obj.<name>``, else the live ``settings`` singleton's."""
    if settings_obj is not None and hasattr(settings_obj, name):
        return getattr(settings_obj, name)
    from settings import settings as live

    return getattr(live, name, None)


def _live_regime_floor(study: Any, settings_obj: Any) -> float:
    """The live paper size-down floor (``rule_studies.paper_regime_floor``:
    the paper-only floor when set, else HMM_BEAR_MIN_SIZE_MULTIPLIER); the
    control arm's registered floor when it is missing or non-finite (the
    study pauses on a mismatch)."""
    from execution.rule_studies import paper_regime_floor

    control = float(study.entry_profiles[study.control_arm].regime_size_floor)
    try:
        live = settings_obj
        if live is None:
            from settings import settings as live  # noqa: PLC0415
        v = paper_regime_floor(live)
    except Exception:  # noqa: BLE001 -- unreadable: the registered floor
        v = None
    return v if v is not None else control


def _stop_cooldown_since(now_utc: datetime, settings_obj: Any) -> Optional[datetime]:
    """Start (naive UTC) of the live stop re-entry cooldown window, or None
    when the live cooldown is off. Same rule as main_orchestrator: the
    cooldown applies only while the ATR stop is on, and a stop on ET day D
    blocks re-entry through D + N (``paper_entry_rules.cooldown_since_utc``).
    An unreadable setting fails closed to the registered default window."""
    from execution.paper_entry_rules import cooldown_since_utc

    try:
        atr = float(_setting(settings_obj, "PAPER_PIPELINE_ATR_STOP_MULTIPLE") or 0.0)
        days = int(_setting(settings_obj, "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS") or 0)
    except (TypeError, ValueError):
        atr, days = 1.0, 5
    if not (atr > 0) or days <= 0:
        return None
    return cooldown_since_utc(now_utc, days)


def _ledger_window_start(now_utc: datetime) -> datetime:
    """Start (UTC) of the previous ET calendar day: the earliest
    ``source_entry_ts`` the entry arms' session counts can need (they read
    this ET session; one day of margin, as ``arm_states_from_legs`` keeps)."""
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    day = _et_date(now_utc)
    start = datetime(day.year, day.month, day.day, tzinfo=et)
    return (start - timedelta(days=1)).astimezone(timezone.utc)


def _existing_entry_keys(all_legs: pd.DataFrame, symbols: Set[str]) -> Set[Tuple[str, str, datetime]]:
    """``{(study_id, SYMBOL, naive-UTC source_entry_ts)}`` of the ledger's
    legs for ``symbols`` (``plan_new_legs``'s ``existing_entries``)."""
    if all_legs is None or not len(all_legs) or not symbols:
        return set()
    d = all_legs.assign(_sym=all_legs["symbol"].astype(str).str.upper())
    d = d[d["_sym"].isin(symbols)]
    if d.empty:
        return set()
    d = d.assign(_ts=pd.to_datetime(d["source_entry_ts"], utc=True, errors="coerce"))
    d = d[d["_ts"].notna()]
    naive = d["_ts"].dt.tz_localize(None)
    return {(str(sid), sym, t.to_pydatetime())
            for sid, sym, t in zip(d["study_id"], d["_sym"], naive)}


def _closed_entry_ts_this_session(paper_store: Any, symbol: str, session_day: Any) -> Optional[datetime]:
    """``entry_ts`` (UTC) of ``symbol``'s main_pipeline ``paper_closed_trades``
    row closed in ET session ``session_day`` (the latest one), or None when
    there is none or it cannot be read. Read only."""
    try:
        rows = paper_store.get_full_closed_trades(symbol=symbol, limit=20) or []
    except Exception as exc:  # noqa: BLE001 -- unresolved; the caller takes the stricter reading
        logger.warning("Rule shadow: closed trades for %s unreadable (%s).", symbol, exc)
        return None
    for r in rows:  # most recent exit first
        if not isinstance(r, Mapping) or str(r.get("strategy_id") or "") != PIPELINE_STRATEGY_ID:
            continue
        exit_ts = _utc(r.get("exit_ts"))
        if exit_ts is None or _et_date(exit_ts) != session_day:
            continue
        ts = _utc(r.get("entry_ts"))
        if ts is not None:
            return ts
    return None


def _pre_study_open_symbols(
    study: Any,
    entry_candidates: Mapping[str, Any],
    *,
    positions: Sequence[Mapping[str, Any]],
    entry_ts_by_symbol: Mapping[str, Any],
    paper_store: Any,
    decided: datetime,
    control_open_symbols: Set[str] = frozenset(),
) -> Tuple[List[str], List[str], Dict[str, Any]]:
    """main_pipeline's real positions open at the START of the cycle that
    the arms' own legs do not stand for. They count toward every arm's sector
    cap, as they do toward the live one. Returns ``(symbols,
    entered_today, info)``.

    Two kinds count:

    * **pre-study**: entered before ``study.start_date``, or with an entry
      time that cannot be resolved (the stricter reading,
      ``info["unresolved"]``);
    * **exogenous post-start**: entered on/after the start, but with no open
      leg of this study's CONTROL arm (``control_open_symbols``). The study
      opened no legs in the cycle live bought it (a step timeout, an S3
      error, ``late_open``, a pause, a skipped step), so no arm counts it
      through its own legs (``info["exogenous_post_start"]``). Without this
      arm A would enter a same-sector name live skipped at ``sector_cap``.
      A symbol with an open control-arm leg is already counted through the
      arms' own legs.

    ``entered_today`` is the exogenous ones live entered earlier in this ET
    session (before this decision): they also count toward the arms' daily
    caps (``plan_entry_arm_legs(exogenous_entries_today=...)``).

    From ``entry_candidates["open_at_start"]`` (``[{"symbol", "entry_ts"}]``,
    the live loop's view before this cycle's sells). A missing ``entry_ts``
    is resolved from the paper store: the open position's ``entry_ts`` when
    still open (and entered before this decision), else the matching
    main_pipeline ``paper_closed_trades`` row closed in this ET session (sold
    this cycle). Without the key (or with a malformed one) it falls back to
    the paper store's CURRENT open positions, read after this cycle's sells,
    and logs that."""
    from execution.rule_studies import is_on_or_after_start

    info: Dict[str, Any] = {"source": "open_at_start", "unresolved": [], "exogenous_post_start": []}
    session_day = _et_date(decided)
    control_open = {str(s).upper() for s in control_open_symbols}
    out: List[str] = []
    today: List[str] = []

    def _classify(sym: str, ts: Optional[datetime]) -> None:
        if ts is None:
            info["unresolved"].append(sym)
            out.append(sym)
        elif not is_on_or_after_start(study, ts):
            # Before the study's start instant (its start session's midnight
            # ET, or its re-base cutoff inside that session): a pre-study
            # holding for every arm.
            out.append(sym)
        elif sym not in control_open:
            info["exogenous_post_start"].append(sym)
            out.append(sym)
            if _et_date(ts) == session_day and ts < decided:
                today.append(sym)

    raw = entry_candidates.get("open_at_start")
    if not isinstance(raw, (list, tuple)):
        info["source"] = "paper_store_fallback"
        logger.warning(
            "Rule shadow %s: entry_candidates has no usable open_at_start; pre-study holdings "
            "read from the paper store's current positions (after this cycle's sells).",
            study.study_id,
        )
        for pos in positions:
            sym = str(pos.get("symbol", "") or "").strip().upper()
            if sym:
                ts = _utc(entry_ts_by_symbol.get(sym))
                # A position bought this cycle is not a holding the cycle started with.
                if ts is None or ts < decided:
                    _classify(sym, ts)
    else:
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            sym = str(item.get("symbol") or "").strip().upper()
            if not sym:
                continue
            ts = _utc(item.get("entry_ts"))
            if ts is None:
                open_ts = _utc(entry_ts_by_symbol.get(sym))
                # An open position entered at/after this decision is a re-buy
                # this cycle, not the holding the cycle started with.
                ts = open_ts if open_ts is not None and open_ts < decided else None
            if ts is None:
                ts = _closed_entry_ts_this_session(paper_store, sym, session_day)
            _classify(sym, ts)
    if info["unresolved"]:
        logger.warning(
            "Rule shadow %s: entry time unresolved for %s; counted as pre-study holdings.",
            study.study_id, ", ".join(info["unresolved"]),
        )
    if info["exogenous_post_start"]:
        logger.warning(
            "Rule shadow %s: live positions with no control-arm leg (the study missed their "
            "entry cycle) counted like pre-study holdings: %s",
            study.study_id, ", ".join(info["exogenous_post_start"]),
        )
    return out, today, info


def _control_open_symbols(study: Any, open_before: pd.DataFrame) -> Set[str]:
    """Symbols with an open leg of the study's control arm (before exits),
    entered at or after the study's start instant (a leg of the arms before a
    re-base stands for no arm of the re-based study)."""
    from execution.rule_studies import study_rebased_at

    if open_before is None or not len(open_before):
        return set()
    d = open_before[(open_before["study_id"].astype(str) == str(study.study_id))
                    & (open_before["arm"].astype(str) == str(study.control_arm))]
    cut = study_rebased_at(study)
    if cut is not None and len(d):
        ts = pd.to_datetime(d["source_entry_ts"], utc=True, errors="coerce")
        d = d[~(ts.notna() & (ts < pd.Timestamp(cut)))]
    return set(d["symbol"].astype(str).str.upper())


def _run_status(plan: Any) -> str:
    """The ``rule_study_runs`` status of a cycle whose arms evaluated the
    candidates: ``"ok"``, or ``"unmeasured:<cause>"`` when the cycle state
    the arms need could not be measured (the kill switch state unknown, or
    today's live entry count unavailable), so the session is not counted as
    observed. A known, active kill switch is a measured state: ``"ok"``."""
    from data.rule_shadow_store import RUN_STATUS_OK, RUN_STATUS_UNMEASURED_PREFIX
    from execution.entry_rule_arms import CYCLE_BLOCK_KILL_SWITCH_UNKNOWN, ENTRY_COUNT_UNAVAILABLE

    if getattr(plan, "cycle_block", None) == CYCLE_BLOCK_KILL_SWITCH_UNKNOWN:
        return f"{RUN_STATUS_UNMEASURED_PREFIX}{CYCLE_BLOCK_KILL_SWITCH_UNKNOWN}"
    if getattr(plan, "entry_count_unavailable", False):
        return f"{RUN_STATUS_UNMEASURED_PREFIX}{ENTRY_COUNT_UNAVAILABLE}"
    return RUN_STATUS_OK


def _open_entry_study_legs(
    study: Any,
    info: Dict[str, Any],
    summary: Dict[str, Any],
    *,
    entry_candidates: Optional[Mapping[str, Any]],
    store: Any,
    open_before: pd.DataFrame,
    all_legs: pd.DataFrame,
    positions: Sequence[Mapping[str, Any]],
    entry_ts_by_symbol: Mapping[str, Any],
    paper_store: Any,
    rows: Mapping[str, Mapping[str, Any]],
    now_utc: datetime,
    cycle: str,
    gate: Callable[[], None],
    settings_obj: Any,
) -> None:
    """Open one entry study's arm legs for this cycle (``info["entry"]``
    records why nothing opened). When the arms evaluated the cycle's
    candidates without error, also record the ``rule_study_runs`` marker
    (behind the same single gate check as the legs). A persist block
    propagates; any other failure is recorded and the cycle goes on (no legs
    and no marker for this study)."""
    entry = info["entry"]
    try:
        from execution.entry_rule_arms import arm_states_from_legs, plan_entry_arm_legs

        if not entry_candidates:
            entry["skipped_reason"] = "no_candidates"
            return
        cands = entry_candidates.get("candidates") if isinstance(entry_candidates, Mapping) else None
        decided = _utc(entry_candidates.get("decided_at")) if isinstance(entry_candidates, Mapping) else None
        if not isinstance(cands, (list, tuple)) or decided is None:
            entry["skipped_reason"] = "candidates_malformed"
            return
        entry["candidates"] = len(cands)
        decided_day = _et_date(decided)
        from execution.rule_studies import is_on_or_after_start

        if not is_on_or_after_start(study, decided):
            # Before the start instant (a re-base cutoff inside the start
            # session included): the cycle belongs to no arm of this study.
            entry["skipped_reason"] = "before_study_start"
            return
        if decided_day != _et_date(now_utc):
            # Stale candidates: legs open only in the decision's own session.
            entry["skipped_reason"] = "late_open"
            logger.warning("Rule shadow %s: candidates from %s are outside this session (late_open).",
                           study.study_id, decided_day.isoformat())
            return
        session = _et_date(now_utc).isoformat()
        if not cands:
            # The live loop ran this session and had no BUY candidate: an
            # observed session in which no arm can enter (a measured zero).
            entry["skipped_reason"] = "no_candidates"
            gate()
            store.open_legs_and_record_run(
                [], opened_at=now_utc, opened_cycle_id=cycle, study_id=study.study_id,
                session_date=session, cycle_id=cycle, ran_at=now_utc,
            )
            entry["run_recorded"] = True
            entry["run_status"] = "ok"
            return
        pre_study, exog_today, pre_info = _pre_study_open_symbols(
            study, entry_candidates, positions=positions, entry_ts_by_symbol=entry_ts_by_symbol,
            paper_store=paper_store, decided=decided,
            control_open_symbols=_control_open_symbols(study, open_before),
        )
        entry["pre_study_source"] = pre_info["source"]
        entry["pre_study_unresolved"] = len(pre_info["unresolved"])
        entry["pre_study_exogenous_post_start"] = len(pre_info["exogenous_post_start"])
        states = arm_states_from_legs(
            study, open_before, all_legs, session_date=_et_date(now_utc), exclude_source_ts=decided,
            cooldown_since=_stop_cooldown_since(now_utc, settings_obj),
        )
        plan = plan_entry_arm_legs(
            study, cands, states, decided_at=decided,
            cycle_id=str(entry_candidates.get("cycle_id") or cycle),
            pre_study_open_symbols=pre_study, rows_by_symbol=rows,
            max_position_weight=_setting(settings_obj, "MAX_POSITION_WEIGHT"),
            live_regime_floor=_live_regime_floor(study, settings_obj),
            # A missing key or None is unknown: the planner withholds every
            # arm-only entry (fail closed).
            kill_switch_active=entry_candidates.get("kill_switch_active"),
            exogenous_entries_today=exog_today,
        )
        entry["cycle_block"] = plan.cycle_block
        entry["entry_count_unavailable"] = bool(plan.entry_count_unavailable)
        if plan.error is not None:
            entry["error"] = plan.error
            return
        for arm in study.arm_ids:
            planned = sum(1 for leg in plan.legs if leg["arm"] == arm)
            entry["arms"][arm] = {"planned": planned, "opened": 0, "skipped": dict(plan.skipped.get(arm, {}))}
        status = _run_status(plan)
        # ONE gate check right before ONE transaction holding every arm's legs
        # AND the run marker: an abandon between per-arm writes would leave
        # some arms with this cycle's legs and the others without (breaking
        # the pairing), and a failed marker write must not leave legs behind.
        gate()
        n = int(store.open_legs_and_record_run(
            plan.legs, opened_at=now_utc, opened_cycle_id=cycle, study_id=study.study_id,
            session_date=session, cycle_id=cycle, ran_at=now_utc, status=status,
        ) or 0)
        entry["run_recorded"] = True
        entry["run_status"] = status
        if plan.legs:
            info["opened"] += n
            summary["opened"] += n
            # Per-arm counts: the planned legs whose key was not in the ledger
            # read this cycle (insert-or-ignore skips those). Every planned
            # leg is keyed on this cycle's decision time, so only the ledger
            # rows at that time can match.
            existing: Set[Tuple[str, str]] = set()
            if all_legs is not None and len(all_legs):
                ts = pd.to_datetime(all_legs["source_entry_ts"], utc=True, errors="coerce")
                same = all_legs[(all_legs["study_id"].astype(str) == str(study.study_id))
                                & (ts == pd.Timestamp(decided))]
                existing = set(zip(same["arm"].astype(str), same["symbol"].astype(str).str.upper()))
            for leg in plan.legs:
                if (leg["arm"], leg["symbol"]) not in existing:
                    entry["arms"][leg["arm"]]["opened"] += 1
            if sum(a["opened"] for a in entry["arms"].values()) != n:
                # A concurrent writer inserted some: the total is the store's count.
                logger.info("Rule shadow %s: per-arm opened counts are estimates this cycle (%d inserted).",
                            study.study_id, n)
    except _PersistBlocked:
        raise
    except Exception as exc:  # noqa: BLE001 -- this study opens nothing more; the cycle goes on
        logger.warning("Rule shadow %s: entry legs failed this cycle: %s", study.study_id, exc, exc_info=True)
        entry["error"] = f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Deferral studies (S4): arm A at the extended fill, arm B at the next open
# ---------------------------------------------------------------------------

@dataclass
class DeferralPlan:
    """:func:`plan_deferral_entries`' result: arm A legs, their ``pending``
    deferral rows (same keys, same order), ``skipped`` ``{SYMBOL: reason}``,
    and ``cycle_skip`` when nothing could be planned this cycle."""

    legs: List[Dict[str, Any]]
    deferrals: List[Dict[str, Any]]
    skipped: Dict[str, str]
    cycle_skip: Optional[str] = None


def deferral_target_session(entry_ts: Any, session: Any) -> Optional[date]:
    """The ET date of the regular session arm B targets: the entry's own ET
    date for a ``pre`` entry, the next NYSE trading day for a ``post`` entry
    (the half-day 13:00-17:00 post window included). None when the calendar
    is unavailable (never guessed; the row stays pending and is recomputed)."""
    from shared.market_hours import is_nyse_trading_day

    ts = _utc(entry_ts)
    if ts is None or session not in ("pre", "post"):
        return None
    day = _et_date(ts)
    if session == "pre":
        return day if is_nyse_trading_day(day) is True else None
    for k in range(1, 15):
        d = day + timedelta(days=k)
        trading = is_nyse_trading_day(d)
        if trading is None:
            return None
        if trading:
            return d
    return None


def deferral_b_eligible_from(target_day: date, settings_obj: Any = None) -> Optional[datetime]:
    """The earliest cycle START (aware UTC) whose dashboard may price arm B on
    ``target_day``: 09:30 ET plus ``MARKET_DATA_BARS_TTL_SECONDS`` (the
    in-process daily-bars cache the dashboard ``Price`` is read through, so no
    frame fetched before the open can be served) plus
    :data:`DEFERRAL_FETCH_MARGIN_SECONDS`. None when the TTL is unreadable
    (B waits; fail closed)."""
    from zoneinfo import ZoneInfo

    try:
        ttl = float(_setting(settings_obj, "MARKET_DATA_BARS_TTL_SECONDS"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ttl) or ttl < 0:
        return None
    et = ZoneInfo("America/New_York")
    open_et = datetime(target_day.year, target_day.month, target_day.day, 9, 30, tzinfo=et)
    return (open_et + timedelta(seconds=ttl + DEFERRAL_FETCH_MARGIN_SECONDS)).astimezone(timezone.utc)


def _in_extended_window(ts: datetime) -> bool:
    """Whether ``ts`` falls in its own ET date's pre or post paper window."""
    from shared.market_hours import paper_session_window

    for sess in ("pre", "post"):
        w = paper_session_window(ts, sess)
        if w is not None and w[0] <= ts < w[1]:
            return True
    return False


def plan_deferral_entries(
    study: Any,
    *,
    positions: Iterable[Mapping[str, Any]],
    entry_ts_by_symbol: Mapping[str, Any],
    entry_indicators_by_symbol: Mapping[str, Any],
    rows: Mapping[str, Mapping[str, Any]],
    existing_entries: Set[Tuple[str, str, datetime]],
    now: datetime,
    session: Any,
    load_decisions: Callable[[str, List[str]], pd.DataFrame],
    live_multiple: Optional[float],
) -> DeferralPlan:
    """Arm A legs (and their pending deferrals) for one deferral study.

    Only in a ``pre``/``post`` cycle, for main_pipeline long positions whose
    ``entry_ts`` is inside today's window of THIS session
    (``paper_session_window``), ET date on/after ``start_date``, not yet
    keyed. A not-yet-keyed position entered in an EARLIER extended window
    (the step missed its session) is ``late_open``. Each candidate's decision
    is the latest taken ``entry_decisions`` row of that trading date decided
    at or before ``entry_ts`` + :data:`DEFERRAL_DECISION_SLACK`
    (``load_decisions(trading_date, symbols)``, ONE query, only when there is
    a candidate): none -> ``decision_unmatched``; rows of different sessions
    at that instant, or a pre/post session other than this one ->
    ``decision_ambiguous``; a ``regular`` or None session -> not an S4 entry
    (skipped silently). The A leg opens at the position's ``avg_entry_price``
    with its entry-snapshot ATR, at the live multiple (recorded)."""
    from execution.paper_entry_rules import entry_atr_from_indicators
    from shared.market_hours import paper_session_window

    plan = DeferralPlan([], [], {})
    if session not in ("pre", "post"):
        plan.cycle_skip = "not_extended_session"
        return plan
    now_utc = _utc(now)
    window = paper_session_window(now_utc, session) if now_utc is not None else None
    if window is None:
        plan.cycle_skip = "session_window_unavailable"
        return plan
    candidates: Dict[str, Tuple[datetime, Mapping[str, Any], float]] = {}
    for pos in positions:
        sym = str(pos.get("symbol", "") or "").strip().upper()
        if not sym:
            continue
        qty = _positive_finite(pos.get("qty"))
        if qty is None:
            plan.skipped[sym] = "not_long"
            continue
        entry_ts = _utc(entry_ts_by_symbol.get(sym))
        if entry_ts is None:
            plan.skipped[sym] = "entry_ts_unavailable"
            continue
        if _et_date(entry_ts) < study.start_date:
            plan.skipped[sym] = "before_study_start"
            continue
        if (study.study_id, sym, entry_ts.replace(tzinfo=None)) in existing_entries:
            continue
        if not (window[0] <= entry_ts < window[1]):
            if entry_ts < window[0] and _in_extended_window(entry_ts):
                plan.skipped[sym] = "late_open"  # an extended entry whose own session passed
            continue  # a regular-session entry: not an S4 entry
        candidates[sym] = (entry_ts, pos, qty)
    if not candidates:
        return plan
    if live_multiple is None:
        for sym in candidates:
            plan.skipped[sym] = "control_setting_unavailable"
        return plan
    trading_date = _et_date(now_utc).isoformat()
    decisions = _prepare_decisions(load_decisions(trading_date, sorted(candidates)))
    for sym, (entry_ts, pos, qty) in candidates.items():
        top = _match_taken_decision(decisions, sym, entry_ts)
        if top is None:
            plan.skipped[sym] = "decision_unmatched"
            continue
        sessions = {(None if (v is None or (isinstance(v, float) and math.isnan(v))) else str(v))
                    for v in top["session"].tolist()}
        if len(sessions) > 1:
            plan.skipped[sym] = "decision_ambiguous"
            continue
        dec_session = next(iter(sessions))
        if dec_session not in ("pre", "post"):
            continue  # a regular-session (or pre-2026-11-25) decision: not an S4 entry
        if dec_session != session:
            plan.skipped[sym] = "decision_ambiguous"
            continue
        entry_price = _positive_finite(pos.get("avg_entry_price"))
        if entry_price is None:
            plan.skipped[sym] = "entry_price_unavailable"
            continue
        dec = top.iloc[-1]
        row = rows.get(sym) or {}
        atr = entry_atr_from_indicators(entry_indicators_by_symbol.get(sym))
        target = deferral_target_session(entry_ts, dec_session)
        plan.legs.append({
            "study_id": study.study_id,
            "arm": study.control_arm,
            "symbol": sym,
            "source_entry_ts": entry_ts,
            "source_entry_price": entry_price,
            "qty": qty,
            "market_cap": _positive_finite(row.get("Market Cap")),
            "atr_multiple": float(live_multiple),
            "entry_atr": atr,
            "atr_source": ATR_SOURCE_ENTRY_SNAPSHOT if atr is not None else ATR_SOURCE_UNAVAILABLE,
        })
        plan.deferrals.append({
            "study_id": study.study_id,
            "symbol": sym,
            "source_entry_ts": entry_ts,
            "decision_session": dec_session,
            "decided_at": dec["_at"].to_pydatetime(),
            "decision_cycle_id": dec.get("cycle_id"),
            "decision_price": dec.get("decision_price"),
            "ext_spread_bps": dec.get("ext_spread_bps"),
            "target_session_date": target.isoformat() if target is not None else None,
        })
    return plan


def _prepare_decisions(decisions: Optional[pd.DataFrame]) -> pd.DataFrame:
    """``taken_decisions`` rows with ``_sym`` (upper-cased) and ``_at`` (UTC)."""
    if decisions is None:
        decisions = pd.DataFrame(columns=["symbol", "decided_at", "session"])
    if len(decisions):
        decisions = decisions.assign(
            _sym=decisions["symbol"].astype(str).str.upper(),
            _at=pd.to_datetime(decisions["decided_at"], utc=True, errors="coerce"),
        )
    return decisions


def _match_taken_decision(decisions: pd.DataFrame, sym: str, entry_ts: datetime) -> Optional[pd.DataFrame]:
    """An entry's decision (rule studies S4 and S6): the taken rows of
    ``sym`` decided at the LATEST instant at or before ``entry_ts`` +
    :data:`DEFERRAL_DECISION_SLACK` (every row at that instant, so a caller
    can see a conflict), or None when there is none. ``decisions`` comes from
    :func:`_prepare_decisions`. A row decided after the fill is never matched."""
    d = decisions[decisions["_sym"] == sym] if len(decisions) else decisions
    if len(d):
        d = d[d["_at"].notna() & (d["_at"] <= pd.Timestamp(entry_ts + DEFERRAL_DECISION_SLACK))]
    if not len(d):
        return None
    return d[d["_at"] == d["_at"].max()]


def _deferral_info() -> Dict[str, Any]:
    return {"pending_at_start": 0, "opened_a": 0, "opened_b": 0, "resolved": {}, "waiting": 0,
            "unpriced_cycles": 0, "calendar_unavailable": 0, "multiple_unavailable": 0,
            "skipped_reason": None, "error": None}


def _cycle_count(value: Any) -> int:
    """A stored per-row cycle counter as an int; NULL / NaN / unreadable = 0."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return 0
    return int(f) if math.isfinite(f) and f > 0 else 0


class _LazyEntryDecisionStore:
    """One read-only ``EntryDecisionStore`` shared by every study in a cycle
    (S4 and S6 both match entries to decision rows), opened on first use
    only. Wraps an injected store unchanged (tests). A failed open raises to
    the calling study (recorded as its error) and is retried by the next."""

    def __init__(self, store: Any = None) -> None:
        self._store = store

    def taken_decisions(self, *args: Any, **kwargs: Any) -> Any:
        if self._store is None:
            from data.entry_decision_store import EntryDecisionStore  # noqa: PLC0415

            self._store = EntryDecisionStore(readonly=True)
        return self._store.taken_decisions(*args, **kwargs)


def _shared_decision_store(store: Any) -> Any:
    """``store`` when it is already the cycle's lazy wrapper, else one."""
    return store if isinstance(store, _LazyEntryDecisionStore) else _LazyEntryDecisionStore(store)


def _past_hard_stop(study: Any, now_utc: datetime) -> bool:
    """True once ``now_utc`` is at or after the study's hard-stop instant
    (:func:`execution.rule_studies.hard_stop_instant`). Unknown = False."""
    from execution.rule_studies import hard_stop_instant  # noqa: PLC0415

    try:
        at = hard_stop_instant(study)
        now = _utc(now_utc)
        return at is not None and now is not None and now >= at
    except Exception:  # noqa: BLE001 -- unknown: collection goes on, the read still cuts at it
        return False


def _open_deferral_entries(
    study: Any,
    info: Dict[str, Any],
    summary: Dict[str, Any],
    *,
    store: Any,
    positions: Sequence[Mapping[str, Any]],
    entry_ts_by_symbol: Mapping[str, Any],
    indicators: Mapping[str, Any],
    rows: Mapping[str, Mapping[str, Any]],
    existing: Set[Tuple[str, str, datetime]],
    now_utc: datetime,
    session: Any,
    cycle: str,
    gate: Callable[[], None],
    settings_obj: Any,
    entry_decision_store: Any,
) -> None:
    """Open this extended cycle's arm A legs and their pending deferrals,
    behind ONE gate check and in ONE transaction. A persist block propagates;
    any other failure is recorded in ``info["deferral"]["error"]``."""
    from execution.rule_studies import live_deferral_multiple

    dinfo = info["deferral"]
    try:
        decisions_store = _shared_decision_store(entry_decision_store)

        def _load(trading_date: str, symbols: List[str]) -> pd.DataFrame:
            return decisions_store.taken_decisions(trading_date, symbols, strict=True)

        plan = plan_deferral_entries(
            study, positions=positions, entry_ts_by_symbol=entry_ts_by_symbol,
            entry_indicators_by_symbol=indicators, rows=rows, existing_entries=existing,
            now=now_utc, session=session, load_decisions=_load,
            live_multiple=live_deferral_multiple(settings_obj),
        )
        dinfo["skipped_reason"] = plan.cycle_skip
        info["skipped"] = {k: v for k, v in plan.skipped.items() if v != "before_study_start"}
        if info["skipped"]:
            logger.info("Rule shadow %s: extended entries skipped: %s", study.study_id, info["skipped"])
        if not plan.legs:
            return
        gate()
        res = store.open_legs_and_deferrals(plan.legs, plan.deferrals, opened_at=now_utc,
                                            opened_cycle_id=cycle) or {}
        n = int(res.get("legs", 0) or 0)
        info["opened"] += n
        summary["opened"] += n
        dinfo["opened_a"] += n
    except _PersistBlocked:
        raise
    except Exception as exc:  # noqa: BLE001 -- this study opens nothing more; the cycle goes on
        logger.warning("Rule shadow %s: deferral entries failed this cycle: %s", study.study_id, exc,
                       exc_info=True)
        dinfo["error"] = f"{type(exc).__name__}: {exc}"


def _resolve_deferrals(
    study: Any,
    info: Dict[str, Any],
    summary: Dict[str, Any],
    *,
    store: Any,
    open_before: pd.DataFrame,
    rows: Mapping[str, Mapping[str, Any]],
    exit_rows: Mapping[str, Mapping[str, Any]],
    now_utc: datetime,
    cycle_started_at: Any,
    session: Any,
    cycle: str,
    gate: Callable[[], None],
    settings_obj: Any,
) -> None:
    """Resolve the study's pending B deferrals in a REGULAR cycle, in order
    (plan section 2.4): A not open at the cycle's start -> ``a_exited_first``
    (A closed) or ``a_lost``; the cycle's ET date past the target ->
    ``b_unpriced`` (eligible cycles found no price), ``b_multiple_unavailable``
    (priced BUY cycles but the live ATR multiple unreadable) or
    ``b_missed_session``;
    no cycle start, a start before :func:`deferral_b_eligible_from`, or
    ``now`` not after the decision -> wait; no row / no usable ``Price`` ->
    wait (counted on the row); an exit row or a non-BUY ``Action Signal`` ->
    ``deferred_cancelled``; else B opens at the row ``Price`` with A's entry
    ATR, atr_source and qty at the live multiple. Each resolution is one
    gate check and one transaction. Runs while the study is paused (it only
    completes existing pairs). A persist block propagates; any other failure
    is recorded in ``info["deferral"]["error"]``."""
    from data.rule_shadow_store import (DEFERRAL_A_EXITED_FIRST, DEFERRAL_A_LOST, DEFERRAL_B_MISSED_SESSION,
                                        DEFERRAL_B_MULTIPLE_UNAVAILABLE, DEFERRAL_B_UNPRICED, DEFERRAL_CANCELLED,
                                        DEFERRAL_OPENED, STATUS_CLOSED, naive_utc)
    from execution.rule_studies import live_deferral_multiple

    dinfo = info["deferral"]
    if session != "regular":
        return
    try:
        pending = store.pending_deferrals(study.study_id, strict=True)
        if pending is None or not len(pending):
            return
        dinfo["pending_at_start"] = int(len(pending))
        ctl = study.control_arm
        treat = study.treatment_arms[0]
        a_open: Dict[Tuple[str, datetime], Mapping[str, Any]] = {}
        if open_before is not None and len(open_before):
            ob = open_before[(open_before["study_id"].astype(str) == str(study.study_id))
                             & (open_before["arm"].astype(str) == str(ctl))]
            for leg in ob.to_dict("records"):
                t = naive_utc(leg.get("source_entry_ts"))
                if t is not None:
                    a_open[(str(leg.get("symbol") or "").upper(), t)] = leg
        recs = pending.to_dict("records")
        gone = [(str(r["symbol"]).upper(), naive_utc(r["source_entry_ts"])) for r in recs
                if (str(r["symbol"]).upper(), naive_utc(r["source_entry_ts"])) not in a_open]
        a_status: Dict[Tuple[str, datetime], str] = {}
        if gone:
            hist = store.legs_for_entries(study.study_id, ctl, gone, strict=True)
            for leg in hist.to_dict("records"):
                a_status[(str(leg["symbol"]).upper(), naive_utc(leg["source_entry_ts"]))] = str(leg["status"])
        today = _et_date(now_utc)
        started = _utc(cycle_started_at)
        live_mult = live_deferral_multiple(settings_obj)
        resolved = dinfo["resolved"]

        def _resolve(rec: Mapping[str, Any], status: str, **kw: Any) -> None:
            gate()
            if store.resolve_deferral(int(rec["id"]), status, resolved_at=now_utc, resolved_cycle_id=cycle,
                                      b_cycle_started_at=started, **kw):
                resolved[status] = resolved.get(status, 0) + 1

        for rec in recs:
            sym = str(rec["symbol"]).upper()
            key = (sym, naive_utc(rec["source_entry_ts"]))
            a_leg = a_open.get(key)
            if a_leg is None:
                # A was not open when this cycle started: it exited (or was
                # lost) BEFORE the cycle in which B could open.
                st = a_status.get(key)
                _resolve(rec, DEFERRAL_A_EXITED_FIRST if st == STATUS_CLOSED else DEFERRAL_A_LOST)
                continue
            tgt_raw = rec.get("target_session_date")
            tgt: Optional[date] = None
            if isinstance(tgt_raw, str) and len(tgt_raw) >= 10:
                tgt = date.fromisoformat(tgt_raw[:10])
            else:
                tgt = deferral_target_session(rec.get("source_entry_ts"), rec.get("decision_session"))
                if tgt is None:
                    dinfo["calendar_unavailable"] += 1  # still unknown: stays pending, never guessed
                    continue
                gate()
                store.set_deferral_target(int(rec["id"]), tgt.isoformat())
            if today > tgt:
                # The target session's eligible cycles each counted why B
                # could not open: no usable price first, then an unreadable
                # live multiple; neither counted = no eligible cycle at all.
                if _cycle_count(rec.get("b_unpriced_cycles")) > 0:
                    missed = DEFERRAL_B_UNPRICED
                elif _cycle_count(rec.get("b_multiple_unavailable_cycles")) > 0:
                    missed = DEFERRAL_B_MULTIPLE_UNAVAILABLE
                else:
                    missed = DEFERRAL_B_MISSED_SESSION
                _resolve(rec, missed)
                continue
            eligible_from = deferral_b_eligible_from(tgt, settings_obj) if today == tgt else None
            decided = _utc(rec.get("decided_at"))
            if (eligible_from is None or started is None or started < eligible_from
                    or decided is None or not now_utc > decided):
                # Before the target date, a cycle that started too early (its
                # dashboard may hold a pre-open price), or an unknown start.
                dinfo["waiting"] += 1
                continue
            row = exit_rows.get(sym) or rows.get(sym)
            px = _positive_finite(row.get("Price")) if row is not None else None
            if px is None:
                # This cycle cannot price B: it does not count (plan 2.4 step 4).
                gate()
                store.bump_deferral_unpriced(int(rec["id"]))
                dinfo["unpriced_cycles"] += 1
                continue
            sig = str(row.get("Action Signal", "") or "").strip().upper()
            pre_raw = row.get("Action_Signal_Pre_Macro")
            pre = str(pre_raw).strip().upper() if isinstance(pre_raw, str) and pre_raw.strip() else None
            if sym in exit_rows or sig not in DEFERRAL_BUY_SIGNALS:
                _resolve(rec, DEFERRAL_CANCELLED, b_action_signal=sig or None, b_pre_macro_signal=pre,
                         b_price=px)
                continue
            if live_mult is None:
                # Never a guessed stop multiple: wait, counted on the row so a
                # session that ends this way resolves b_multiple_unavailable.
                gate()
                store.bump_deferral_multiple_unavailable(int(rec["id"]))
                dinfo["multiple_unavailable"] += 1
                continue
            entry_atr = _positive_finite(a_leg.get("entry_atr"))
            b_leg = {
                "study_id": study.study_id,
                "arm": treat,
                "symbol": sym,
                "source_entry_ts": key[1],  # the pair key: A's real entry time
                "source_entry_price": px,
                "qty": _positive_finite(a_leg.get("qty")),
                "market_cap": _positive_finite(row.get("Market Cap")),
                "atr_multiple": float(live_mult),
                "entry_atr": entry_atr,
                "atr_source": (a_leg.get("atr_source") if entry_atr is not None else ATR_SOURCE_UNAVAILABLE),
            }
            gate()
            if store.resolve_deferral(int(rec["id"]), DEFERRAL_OPENED, resolved_at=now_utc,
                                      resolved_cycle_id=cycle, b_action_signal=sig, b_pre_macro_signal=pre,
                                      b_price=px, b_cycle_started_at=started, b_leg=b_leg):
                resolved[DEFERRAL_OPENED] = resolved.get(DEFERRAL_OPENED, 0) + 1
                dinfo["opened_b"] += 1
                info["opened"] += 1
                summary["opened"] += 1
    except _PersistBlocked:
        raise
    except Exception as exc:  # noqa: BLE001 -- the study resolves nothing more; the cycle goes on
        logger.warning("Rule shadow %s: deferral resolution failed this cycle: %s", study.study_id, exc,
                       exc_info=True)
        dinfo["error"] = f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Sizing studies (S6): the live weight against the flat probe, same entries
# ---------------------------------------------------------------------------

#: Two weights closer than this are the same weight (a non-divergent pair).
SIZING_DIVERGENCE_TOL = 1e-9
#: ``w_b_reason`` on a probe- or floor-sized entry: arm B's weight is A's.
SIZING_B_PROBE_ENTRY = "probe_entry"


@dataclass
class SizingPlan:
    """:func:`plan_sizing_entries`' result: both arms' legs, the sizing rows
    (one per entry, same keys), ``skipped`` ``{SYMBOL: reason}``, the symbols
    whose entry-snapshot weight disagrees with the logged one (a disclosure;
    the log is the source), and ``cycle_skip`` when nothing could be planned."""

    legs: List[Dict[str, Any]]
    sizing: List[Dict[str, Any]]
    skipped: Dict[str, str]
    snapshot_mismatches: List[str]
    cycle_skip: Optional[str] = None


class _SettingsView:
    """Attribute reads through :func:`_setting` (the given object, else live)."""

    def __init__(self, settings_obj: Any) -> None:
        self._settings_obj = settings_obj

    def __getattr__(self, name: str) -> Any:
        return _setting(self._settings_obj, name)


def _entry_clock_session(ts: datetime) -> str:
    """The paper session ``ts`` falls in on its own ET date: ``pre`` / ``post``
    inside that window (``paper_session_window``), else ``regular`` (fills
    happen only in a session; the decision row's session is checked too)."""
    from shared.market_hours import paper_session_window

    for sess in ("pre", "post"):
        w = paper_session_window(ts, sess)
        if w is not None and w[0] <= ts < w[1]:
            return sess
    return "regular"


def _num_or_none(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _str_or_none(value: Any) -> Optional[str]:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    out = str(value).strip()
    return out or None


def plan_sizing_entries(
    study: Any,
    *,
    positions: Iterable[Mapping[str, Any]],
    entry_ts_by_symbol: Mapping[str, Any],
    entry_indicators_by_symbol: Mapping[str, Any],
    rows: Mapping[str, Mapping[str, Any]],
    existing_entries: Set[Tuple[str, str, datetime]],
    now: datetime,
    session: Any,
    cycle_started_at: Any,
    load_decisions: Callable[[str, List[str]], pd.DataFrame],
    live_multiple: Optional[float],
    live_probe: Optional[float],
    floor_on: Optional[bool] = None,
    settings_obj: Any = None,
) -> SizingPlan:
    """Arm A and arm B legs (and their sizing rows) for one sizing study (S6).

    In any paper session, for main_pipeline long positions with an ET entry
    date on/after ``start_date`` that are not yet keyed and were entered in
    THIS session today (else ``late_open``: the cycle that entered them
    passed). Each candidate's decision is matched as for S4
    (:func:`_match_taken_decision`, ONE ``load_decisions`` query, only when
    there is a candidate): none -> ``decision_unmatched``; rows at that
    instant that disagree (session, sizing source or weight), or a session
    other than this one -> ``decision_ambiguous``; decided before this
    cycle started (``cycle_started_at``; unknown -> ``cycle_start_unknown``)
    -> ``late_open``, since arm B's weight is read from THIS cycle's row; an
    ``effective_weight`` missing or <= 0 -> ``weight_unavailable``; a
    ``sizing_source`` outside kelly / probe / probe_floor ->
    ``sizing_source_unavailable``.

    w_A is the logged ``effective_weight``. w_B: on a probe or floor entry,
    w_A (the probe already sized it); on a Kelly entry,
    ``probe_weight_for_row(row, live_probe)`` on this cycle's row (no row ->
    ``row_unavailable``), 0 with the withholding reason when live would
    withhold it. Both legs open at the position's ``avg_entry_price`` with
    its qty, entry-snapshot ATR, the row's market cap and the live multiple.
    The entry snapshot's ``effective_weight`` is recorded as a cross-check
    only (a mismatch is listed, never used). No Kelly is computed here."""
    from data.rule_shadow_store import SIZING_SOURCES
    from execution.paper_entry_rules import entry_atr_from_indicators
    from execution.paper_probe import probe_weight_for_row

    plan = SizingPlan([], [], {}, [])
    if session not in ("regular", "pre", "post"):
        plan.cycle_skip = "market_closed"
        return plan
    now_utc = _utc(now)
    if now_utc is None:
        plan.cycle_skip = "clock_unavailable"
        return plan
    today = _et_date(now_utc)
    candidates: Dict[str, Tuple[datetime, Mapping[str, Any], float]] = {}
    for pos in positions:
        sym = str(pos.get("symbol", "") or "").strip().upper()
        if not sym:
            continue
        qty = _positive_finite(pos.get("qty"))
        if qty is None:
            plan.skipped[sym] = "not_long"
            continue
        entry_ts = _utc(entry_ts_by_symbol.get(sym))
        if entry_ts is None:
            plan.skipped[sym] = "entry_ts_unavailable"
            continue
        if _et_date(entry_ts) < study.start_date:
            plan.skipped[sym] = "before_study_start"
            continue
        if (study.study_id, sym, entry_ts.replace(tzinfo=None)) in existing_entries:
            continue
        if _et_date(entry_ts) != today or _entry_clock_session(entry_ts) != session:
            plan.skipped[sym] = "late_open"  # entered in an earlier session: not a clean pair
            continue
        candidates[sym] = (entry_ts, pos, qty)
    if not candidates:
        return plan
    started = _utc(cycle_started_at)
    for sym in list(candidates):
        if started is None:
            plan.skipped[sym] = "cycle_start_unknown"
        elif live_multiple is None:
            plan.skipped[sym] = "control_setting_unavailable"
        elif live_probe is None:
            plan.skipped[sym] = "probe_weight_off"
        else:
            continue
        candidates.pop(sym)
    if not candidates:
        return plan
    decisions = _prepare_decisions(load_decisions(today.isoformat(), sorted(candidates)))
    probe_settings = _SettingsView(settings_obj)
    for sym, (entry_ts, pos, qty) in candidates.items():
        top = _match_taken_decision(decisions, sym, entry_ts)
        if top is None:
            plan.skipped[sym] = "decision_unmatched"
            continue
        keys = set()
        for rec in top.to_dict("records"):
            w = _num_or_none(rec.get("effective_weight"))
            keys.add((_str_or_none(rec.get("session")), _str_or_none(rec.get("sizing_source")),
                      None if w is None else round(w, 12)))
        if len(keys) > 1:
            plan.skipped[sym] = "decision_ambiguous"
            continue
        dec = top.iloc[-1]
        if _str_or_none(dec.get("session")) != session:
            plan.skipped[sym] = "decision_ambiguous"
            continue
        decided = dec["_at"].to_pydatetime()
        if decided < started:
            plan.skipped[sym] = "late_open"  # an earlier cycle's entry: its row is gone
            continue
        w_a = _positive_finite(dec.get("effective_weight"))
        if w_a is None:
            plan.skipped[sym] = "weight_unavailable"
            continue
        source = _str_or_none(dec.get("sizing_source"))
        if source not in SIZING_SOURCES:
            plan.skipped[sym] = "sizing_source_unavailable"
            continue
        entry_price = _positive_finite(pos.get("avg_entry_price"))
        if entry_price is None:
            plan.skipped[sym] = "entry_price_unavailable"
            continue
        row = rows.get(sym)
        if source in ("probe", "probe_floor"):
            # The probe (or its floor) sized this entry: flat sizing is the
            # same weight (operator answer 1), d = 0.
            w_b, w_b_reason = w_a, SIZING_B_PROBE_ENTRY
        else:
            if row is None:
                plan.skipped[sym] = "row_unavailable"
                continue
            w, why = probe_weight_for_row(row, float(live_probe), probe_settings)
            if why is None:
                w_b = _num_or_none(w)
                if w_b is None or w_b < 0:
                    plan.skipped[sym] = "probe_weight_unavailable"
                    continue
                w_b_reason = None
            else:
                w_b, w_b_reason = 0.0, str(why)
        snap_raw = entry_indicators_by_symbol.get(sym)
        snap = _num_or_none(snap_raw.get("effective_weight")) if isinstance(snap_raw, Mapping) else None
        if snap is not None and abs(snap - w_a) > SIZING_DIVERGENCE_TOL:
            plan.snapshot_mismatches.append(sym)
        atr = entry_atr_from_indicators(snap_raw)
        base_leg = {
            "study_id": study.study_id,
            "symbol": sym,
            "source_entry_ts": entry_ts,
            "source_entry_price": entry_price,
            "qty": qty,
            "market_cap": _positive_finite((row or {}).get("Market Cap")),
            "atr_multiple": float(live_multiple),
            "entry_atr": atr,
            "atr_source": ATR_SOURCE_ENTRY_SNAPSHOT if atr is not None else ATR_SOURCE_UNAVAILABLE,
        }
        plan.legs.append({**base_leg, "arm": study.control_arm, "weight": w_a})
        plan.legs.append({**base_leg, "arm": study.treatment_arms[0], "weight": w_b})
        dec_id = dec.get("id")
        plan.sizing.append({
            "study_id": study.study_id,
            "symbol": sym,
            "source_entry_ts": entry_ts,
            "decision_id": None if dec_id is None or pd.isna(dec_id) else int(dec_id),
            "decision_cycle_id": _str_or_none(dec.get("cycle_id")),
            "decided_at": decided,
            "session": session,
            "kelly_target": _num_or_none(dec.get("kelly_target")),
            "sizing_source": source,
            "regime_multiplier": _num_or_none(dec.get("regime_multiplier")),
            "w_a": w_a,
            "probe_setting": float(live_probe),
            "w_b": w_b,
            "w_b_reason": w_b_reason,
            "floor_on": floor_on if isinstance(floor_on, bool) else None,
            "snapshot_weight": snap,
            "atr_multiple_at_open": float(live_multiple),
            "sizing_path": _str_or_none(dec.get("sizing_path")),
        })
    return plan


def _exit_rules_info() -> Dict[str, Any]:
    """An exit-rules (S5) study's ``info["exit_rules"]`` section: collection
    counts only (no return, level, mark value or exit price)."""
    return {"legs_opened": 0, "marks_raised": 0, "mark_guard_skips": 0, "time_stops_fired": 0,
            "time_stop_waits": 0, "time_stop_calendar_unavailable": 0, "time_stop_due_set": 0,
            "error": None}


def _sizing_info() -> Dict[str, Any]:
    return {"entries_opened": 0, "divergent_opened": 0, "skipped": {}, "snapshot_mismatches": 0,
            "skipped_reason": None, "error": None}


def _open_sizing_entries(
    study: Any,
    info: Dict[str, Any],
    summary: Dict[str, Any],
    *,
    store: Any,
    positions: Sequence[Mapping[str, Any]],
    entry_ts_by_symbol: Mapping[str, Any],
    indicators: Mapping[str, Any],
    rows: Mapping[str, Mapping[str, Any]],
    existing: Set[Tuple[str, str, datetime]],
    now_utc: datetime,
    session: Any,
    cycle_started_at: Any,
    cycle: str,
    gate: Callable[[], None],
    settings_obj: Any,
    entry_decision_store: Any,
) -> None:
    """Open this cycle's sizing-study legs (both arms) and their sizing rows,
    behind ONE gate check and in ONE transaction. A persist block propagates;
    any other failure is recorded in ``info["sizing"]["error"]``."""
    from execution.rule_studies import live_deferral_multiple, live_probe_weight

    sinfo = info["sizing"]
    try:
        decisions_store = _shared_decision_store(entry_decision_store)

        def _load(trading_date: str, symbols: List[str]) -> pd.DataFrame:
            return decisions_store.taken_decisions(trading_date, symbols, strict=True)

        floor_raw = _setting(settings_obj, "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY")
        plan = plan_sizing_entries(
            study, positions=positions, entry_ts_by_symbol=entry_ts_by_symbol,
            entry_indicators_by_symbol=indicators, rows=rows, existing_entries=existing,
            now=now_utc, session=session, cycle_started_at=cycle_started_at, load_decisions=_load,
            live_multiple=live_deferral_multiple(settings_obj), live_probe=live_probe_weight(settings_obj),
            floor_on=floor_raw if isinstance(floor_raw, bool) else None, settings_obj=settings_obj,
        )
        sinfo["skipped_reason"] = plan.cycle_skip
        info["skipped"] = {k: v for k, v in plan.skipped.items() if v != "before_study_start"}
        for why in info["skipped"].values():
            sinfo["skipped"][why] = sinfo["skipped"].get(why, 0) + 1
        sinfo["snapshot_mismatches"] = len(plan.snapshot_mismatches)
        if info["skipped"]:
            logger.info("Rule shadow %s: entries skipped: %s", study.study_id, info["skipped"])
        if plan.snapshot_mismatches:
            logger.info("Rule shadow %s: entry-snapshot weight differs from the decision log for %s "
                        "(the log is used).", study.study_id, plan.snapshot_mismatches)
        if not plan.sizing:
            return
        gate()
        res = store.open_legs_and_sizing(plan.legs, plan.sizing, opened_at=now_utc, opened_cycle_id=cycle,
                                         arms=(study.control_arm, study.treatment_arms[0])) or {}
        n = int(res.get("legs", 0) or 0)
        n_sz = int(res.get("sizing", 0) or 0)
        info["opened"] += n
        summary["opened"] += n
        sinfo["entries_opened"] += n_sz
        if n_sz:
            sinfo["divergent_opened"] += sum(
                1 for r in plan.sizing if abs(float(r["w_b"]) - float(r["w_a"])) > SIZING_DIVERGENCE_TOL)
    except _PersistBlocked:
        raise
    except Exception as exc:  # noqa: BLE001 -- this study opens nothing more; the cycle goes on
        logger.warning("Rule shadow %s: sizing entries failed this cycle: %s", study.study_id, exc,
                       exc_info=True)
        sinfo["error"] = f"{type(exc).__name__}: {exc}"


def _recompute_time_stop_due(
    open_df: pd.DataFrame,
    profiles: Mapping[str, Mapping[str, Any]],
    counts: Mapping[str, Dict[str, Any]],
    *,
    store: Any,
    gate: Callable[[], None],
) -> Dict[int, str]:
    """Fill the NULL time-stop due dates of open S5 legs whose arm has a time
    stop (the calendar was unknown when they opened), at the start of phase
    1. ``{leg id: ISO due date}`` for this cycle's evaluation; a due date
    still unknown leaves the leg without a time stop this cycle (counted by
    the loop as ``time_stop_calendar_unavailable``), never a weekday guess.
    Each write is behind ``gate``; a failed write is logged (the leg keeps the
    computed date this cycle: it depends only on the entry date and the
    published calendar) and retried next cycle."""
    from execution.paper_entry_rules import time_stop_due

    out: Dict[int, str] = {}
    for rec in open_df.to_dict("records"):
        sid = str(rec.get("study_id"))
        if sid not in profiles or _iso_date(rec.get("time_stop_due_date")) is not None:
            continue
        n_sessions = getattr(_exit_profile(profiles[sid], rec.get("arm")), "time_stop_sessions", None)
        if n_sessions is None:
            continue
        due = time_stop_due(rec.get("source_entry_ts"), n_sessions)
        if due is None:
            continue
        leg_id = int(rec["id"])
        out[leg_id] = due.isoformat()
        gate()
        try:
            if store.set_time_stop_due(leg_id, due.isoformat()):
                counts[sid]["time_stop_due_set"] += 1
        except Exception as exc:  # noqa: BLE001 -- recomputed next cycle
            logger.warning("Rule shadow %s: could not store the time-stop due date of leg %s (%s).",
                           sid, leg_id, exc)
            counts[sid]["error"] = f"{type(exc).__name__}: {exc}"
    return out


def _high_water_split(ids: Sequence[int], entry: Mapping[int, Optional[float]],
                      price: Optional[float]) -> Tuple[List[int], List[int]]:
    """``(raise_ids, guard_skip_ids)`` of S5 legs at this cycle's evaluated
    ``price``: a price whose ratio to the leg's entry price is outside the bad-
    price guard [``STOP_MIN_PRICE_RATIO``, ``STOP_MAX_PRICE_RATIO``] never
    raises the mark and is counted; no price (or no entry price) does neither."""
    from execution.paper_entry_rules import STOP_MAX_PRICE_RATIO, STOP_MIN_PRICE_RATIO

    raise_ids: List[int] = []
    skip_ids: List[int] = []
    if price is None:
        return raise_ids, skip_ids
    for i in ids:
        e = entry.get(i)
        if e is None:
            continue
        ratio = price / e
        (raise_ids if STOP_MIN_PRICE_RATIO <= ratio <= STOP_MAX_PRICE_RATIO else skip_ids).append(i)
    return raise_ids, skip_ids


def _study_of_legs(open_df: pd.DataFrame, ids: Iterable[int]) -> Dict[int, str]:
    want = {int(i) for i in ids}
    if open_df is None or open_df.empty or not want:
        return {}
    d = open_df[open_df["id"].astype(int).isin(want)]
    return {int(i): str(s) for i, s in zip(d["id"], d["study_id"])}


def _add_mark_stats(counts: Mapping[str, Dict[str, Any]], open_df: pd.DataFrame, ids: Sequence[int],
                    stats: Mapping[str, int]) -> None:
    """Attribute one ``mark_seen`` call's S5 counts to the study of its legs
    (a symbol's legs may belong to one S5 study; with several, the counts go
    to the first, which only matters for a test registry with two S5s)."""
    by_leg = _study_of_legs(open_df, ids)
    sids = [by_leg[i] for i in ids if i in by_leg and by_leg[i] in counts]
    if not sids:
        return
    c = counts[sids[0]]
    c["marks_raised"] += int(stats.get("high_water_raised", 0) or 0)
    c["mark_guard_skips"] += int(stats.get("high_water_guard_skips", 0) or 0)
    c["time_stop_waits"] += int(stats.get("time_stop_waits", 0) or 0)


def _add_unpriced_waits(counts: Mapping[str, Dict[str, Any]], open_df: pd.DataFrame, ids: Sequence[int],
                        n: int) -> None:
    by_leg = _study_of_legs(open_df, ids)
    sids = [by_leg[i] for i in ids if i in by_leg and by_leg[i] in counts]
    if sids:
        counts[sids[0]]["time_stop_waits"] += int(n)


@dataclass(frozen=True)
class _BidOnly:
    """A bid-only stand-in for ``ExtQuote`` (``ext_price_rows`` reads ``.bid``)."""

    bid: float


class _MainDecisionQuotes:
    """Memo-only quote source for an extended-session shadow cycle: a symbol
    main_pipeline held at the cycle start answers with main_pipeline's own
    decision-time bid and reason (``main_ext_quotes``), never a later quote,
    so a leg that mirrors main_pipeline cannot be repriced away from the
    decision main_pipeline acted on. A held name whose exit or stop was not
    sent (no usable bid at submission) or not marketable reads as unpriced:
    main_pipeline still holds it, so the legs hold too. Every other symbol
    falls through to the shared book's memo (``peek``)."""

    def __init__(self, main: Mapping[str, Any], book: Any) -> None:
        from execution import extended_quotes as eq

        self._eq = eq
        self._book = book
        reasons = main.get("reasons") if isinstance(main.get("reasons"), Mapping) else {}
        bids = main.get("bids") if isinstance(main.get("bids"), Mapping) else {}
        not_sent = main.get("not_sent") if isinstance(main.get("not_sent"), Mapping) else {}
        # Exits / stops main_pipeline SENT with a bid taken at submission (its
        # prefetched bid was unusable): that bid, as main_pipeline acted on it.
        sent = main.get("sent_bids") if isinstance(main.get("sent_bids"), Mapping) else {}
        self.held = {str(k).strip().upper() for k in reasons} | {str(k).strip().upper() for k in bids}
        self.held.discard("")
        self._reasons = {str(k).strip().upper(): v for k, v in reasons.items()}
        self._bids = {str(k).strip().upper(): _positive_finite(v) for k, v in bids.items()}
        self._not_sent = {str(k).strip().upper(): v for k, v in not_sent.items()}
        self._sent = {str(k).strip().upper(): _positive_finite(v) for k, v in sent.items()}

    def peek(self, symbol: str, *, not_before: Optional[datetime] = None,
             exit: bool = False) -> Tuple[Any, Optional[str]]:
        sym = str(symbol or "").strip().upper()
        if sym not in self.held:
            return self._eq.call_with_exit(self._book.peek, sym, not_before=not_before) \
                if exit else self._book.peek(sym, not_before=not_before)
        if sym in self._not_sent:
            return None, str(self._not_sent[sym] or self._eq.EXT_NO_QUOTE)
        sent = self._sent.get(sym)
        if sent is not None:
            return _BidOnly(sent), None
        bid = self._bids.get(sym)
        if self._reasons.get(sym) is None and bid is not None:
            return _BidOnly(bid), None
        return None, self._reasons.get(sym) or self._eq.EXT_NO_QUOTE

    def get(self, symbol: str, *, not_before: Optional[datetime] = None,
            exit: bool = False) -> Tuple[Any, Optional[str]]:
        return self.peek(symbol, not_before=not_before, exit=exit)


def run_rule_shadow(
    *,
    dashboard_df: Optional[pd.DataFrame],
    store: Any,
    paper_store: Any,
    now: datetime,
    may_persist: Callable[[], bool],
    market_open: bool,
    studies: Optional[Sequence[Any]] = None,
    settings_obj: Any = None,
    cycle_id: Optional[str] = None,
    cost_model: Any = None,
    entry_candidates: Optional[Mapping[str, Any]] = None,
    paper_session: Any = "unset",
    quote_book: Any = None,
    main_ext_quotes: Optional[Mapping[str, Any]] = None,
    cycle_started_at: Any = None,
    entry_decision_store: Any = None,
) -> Dict[str, Any]:
    """Advance every active study's shadow ledger by one cycle. Never raises.

    Paper sessions: with ``paper_session`` given (the broker step's reading:
    "regular" / "pre" / "post" / None = closed) it decides, not
    ``market_open``; the ledger is evaluated in the regular AND the extended
    sessions, so main_pipeline's pre/post entries get their legs in their own
    session (no ``late_open``). In "pre"/"post" every open leg's row is priced
    at the shared ``quote_book``'s BID (its signal exit and ATR stop close
    there; no usable bid -> Price NaN, so that leg is not closed this cycle,
    never at the stale close); S3 arm entries open at the candidates' recorded
    ``decision_price``, which is the ask in those sessions.
    ``main_ext_quotes`` (``main_orchestrator._execute_broker_orders(
    ext_quotes_out=)``: ``{"session", "bids", "reasons", "not_sent"}``) are
    main_pipeline's decision-time bids for the names it held: a leg on one of
    them is priced from those (memo only, never refetched, so arm A exits
    exactly where main_pipeline did; an exit main_pipeline could not send
    holds), and only the other symbols are prefetched from the book. Used
    only when its ``session`` is this cycle's.

    ``store`` is a write-mode ``RuleShadowStore``; ``paper_store`` a
    ``PaperAccountStore`` (read only: ``open_positions_by_strategy``,
    ``open_position_entry_ts_by_strategy``, ``open_position_entry_indicators``).
    ``may_persist`` is called before every write; the first False (or a
    raise) stops the cycle's writes. ``market_open`` False -> nothing is
    evaluated or written. ``cycle_id`` defaults to ``now``'s ISO string.

    ``entry_candidates`` (entry studies only): None, or
    ``{"cycle_id", "decided_at", "candidates": [EntryDecision fields, in the
    live loop's processing order], "kill_switch_active": bool | None,
    "open_at_start": [{"symbol", "entry_ts"}]}`` (``main_orchestrator.
    _publish_entry_candidates``). Without it an entry study opens nothing
    this cycle (its existing legs still exit). A missing or None
    ``kill_switch_active`` withholds every arm-only entry (fail closed);
    ``open_at_start`` gives the pre-study holdings as the cycle started
    (:func:`_pre_study_open_symbols`). Each entry study's summary entry
    carries an ``"entry"`` section: candidates seen, why nothing was planned,
    ``cycle_block``, ``entry_count_unavailable``, ``pre_study_source`` /
    ``pre_study_unresolved`` / ``pre_study_exogenous_post_start`` (live
    positions bought after the start in a cycle the study missed),
    ``run_recorded`` and ``run_status`` (the ``rule_study_runs`` marker),
    and per-arm ``planned``/``opened``/``skipped`` counts. An
    ``entry_candidates`` of None or ``{}`` (not handed off) writes no
    marker; a well-formed one with ``candidates == []`` does (a measured
    zero-entry session).
    ``summary["paused"]`` maps each paused study to its reason (also logged
    as a WARNING once per cycle). ``summary["settling"]`` maps each study
    whose shadow read is frozen to ``"read_frozen"``: it opens no new legs
    (no run marker either) while its open legs still exit (D1 PR 2).
    ``summary["hard_stopped"]`` maps each deferral, sizing or exit-rules
    study past its hard-stop instant to ``"hard_stop_reached"``: no new legs,
    since its read's cohort ends there (open legs still exit, S4's B still
    resolves).
    ``summary["unsupported"]`` lists studies of a kind outside
    ``rule_studies.SUPPORTED_KINDS``, which are skipped entirely.

    Deferral studies (S4): ``cycle_started_at`` is the cycle's start
    (``RunContext.started_at``); arm B opens only in a regular cycle that
    started at or after :func:`deferral_b_eligible_from` (unknown = wait).
    ``entry_decision_store`` (default: a read-only ``EntryDecisionStore``,
    opened only when an extended cycle has a candidate entry) matches each
    entry to its decision row. Each deferral study's summary entry carries a
    ``"deferral"`` section (A legs opened, B resolutions by status, waits,
    unpriced cycles, errors).

    Sizing studies (S6): in every paper session, each main_pipeline entry
    made in THIS cycle (decided at or after ``cycle_started_at``) gets an A
    and a B leg plus its ``rule_shadow_sizing`` row (:func:`plan_sizing_entries`).
    Each sizing study's summary entry carries a ``"sizing"`` section (entries
    opened, divergent opened, skips by reason, entry-snapshot mismatches,
    errors).

    Exit-rules studies (S5): legs open as for an exit study, with their exit
    state; phase 1 recomputes NULL due dates, evaluates each S5 leg with
    :func:`evaluate_exit_rules_leg`, then marks it seen with the high-water
    raise and the time-stop waits in one transaction (unpriced waits via
    ``bump_time_stop_wait``), then ``bump_missing``. Each S5 study's summary
    entry carries an ``"exit_rules"`` section of counts (legs opened, marks
    raised, guard skips, time stops fired / waiting, calendar-unavailable
    legs, due dates set, errors); it stays in the cycle summary and the logs.
    """
    now_utc = _utc(now) or datetime.now(timezone.utc)
    session_given = paper_session != "unset"
    if session_given:
        market_open = paper_session in ("regular", "pre", "post")
    summary: Dict[str, Any] = {
        "ran": False,
        "market_open": bool(market_open),
        "paper_session": paper_session if session_given else ("regular" if market_open else None),
        "cycle_id": cycle_id or now_utc.isoformat(),
        "legs_evaluated": 0,
        "closed": 0,
        "closed_by_reason": {},
        # Legs whose ATR stop the bad-price guard blocked this cycle (recorded
        # on the leg, which stays open; backlog F3).
        "guard_blocked": 0,
        "seen": 0,
        "missing_bumped": 0,
        "row_lost": 0,
        "opened": 0,
        "studies": {},
        "persist_blocked": False,
        "paused": {},
        # Studies whose shadow read is frozen: no new legs (D1 PR 2).
        "settling": {},
        # S4/S6/S5 studies past their hard stop: no new legs (batch review 11).
        "hard_stopped": {},
        "error": None,
    }
    cycle = summary["cycle_id"]

    def _gate() -> None:
        try:
            ok = bool(may_persist())
        except Exception as exc:  # noqa: BLE001
            logger.warning("Rule shadow: may_persist raised (%s); writing nothing more.", exc)
            ok = False
        if not ok:
            summary["persist_blocked"] = True
            raise _PersistBlocked()

    try:
        if not market_open:
            summary["skipped_reason"] = "market_closed"
            return summary
        if studies is None:
            from execution.rule_studies import active_studies

            studies = active_studies()
        from execution.rule_studies import is_supported_kind

        unsupported = {s.study_id: getattr(s, "kind", None) for s in studies if not is_supported_kind(s)}
        if unsupported:
            # A kind with no collection code would otherwise run as an exit
            # study (arms read as ATR multiples): skipped, never guessed.
            summary["unsupported"] = unsupported
            logger.warning("Rule shadow: skipping studies of a kind with no collection code: %s", unsupported)
        studies = [s for s in studies if is_supported_kind(s)]
        if not studies:
            summary["skipped_reason"] = "no_active_studies"
            return summary
        from execution.rule_studies import pause_reason

        by_id = {s.study_id: s for s in studies}
        rows = rows_by_symbol(dashboard_df)
        # The dashboard rows as the cycle's sizing saw them (before any
        # extended-session bid pricing below): a sizing study's arm B weight.
        dash_rows = rows
        exit_rows = exit_rows_by_symbol(dashboard_df)
        session_date = _et_date(now_utc).isoformat()
        summary["ran"] = True

        # -- Phase 1: exits on the legs open BEFORE this cycle's new legs ----
        open_df = store.open_legs_frame(strict=True)
        if not open_df.empty:
            open_df = open_df[open_df["study_id"].isin(by_id.keys())]
        # Deferral (S4) and sizing (S6) studies stop at the LIVE multiple each
        # cycle (S4 operator answer 1; S6 by analogy, D1 answer 2); the leg
        # keeps the one it opened at for audit. Unreadable -> no stop check
        # this cycle (signal exits still run). Exit and entry studies keep
        # their stored multiple.
        deferral_ids = {sid for sid, st in by_id.items() if _is_deferral_study(st)}
        live_mult_ids = deferral_ids | {sid for sid, st in by_id.items() if _is_sizing_study(st)}
        deferral_controls = {sid: by_id[sid].control_arm for sid in deferral_ids}
        live_mult: Optional[float] = None
        if live_mult_ids:
            from execution.rule_studies import live_deferral_multiple

            live_mult = live_deferral_multiple(settings_obj)

        def _eval_leg(leg_: Mapping[str, Any]) -> Mapping[str, Any]:
            if str(leg_.get("study_id")) in live_mult_ids:
                return {**dict(leg_), "atr_multiple": live_mult}
            return leg_

        def _hold_from(leg_: Mapping[str, Any]) -> Any:
            # A deferral B leg's holding period starts at its own open.
            sid_ = str(leg_.get("study_id"))
            if sid_ in deferral_ids and str(leg_.get("arm")) != str(deferral_controls.get(sid_)):
                return leg_.get("opened_at")
            return leg_.get("source_entry_ts")
        # Exit-rules (S5) studies: each arm's profile, the cycle's counts, the
        # cycle's ET date (the time stop's clock) and, before any exit, the
        # due dates that were NULL (calendar unknown at open) recomputed.
        er_profiles = {sid: dict(getattr(st, "exit_profiles", None) or {})
                       for sid, st in by_id.items() if _is_exit_rules_study(st)}
        er_counts: Dict[str, Dict[str, Any]] = {sid: _exit_rules_info() for sid in er_profiles}
        session_day = _et_date(now_utc)
        er_due: Dict[int, str] = {}
        if er_profiles and not open_df.empty:
            er_due = _recompute_time_stop_due(open_df, er_profiles, er_counts, store=store, gate=_gate)
        er_entry: Dict[int, Optional[float]] = {}  # S5 leg id -> its entry price (the mark's guard)
        er_wait_seen: Set[int] = set()  # seen S5 legs whose due time stop waited this cycle
        er_wait_unpriced: List[int] = []  # unpriced S5 legs whose due time stop waited
        unpriced: Set[str] = set()
        # Old-quote stop exits (operator 2026-11-25), as live: an unpriced
        # leg's ATR stop may be judged and closed on the session's standing
        # quote (ExtendedQuoteBook.peek_stop_exit); signal exits never are.
        old_quote_book: Any = None
        old_quote_nb: Any = None
        old_quote_held: Set[str] = set()
        old_quote_bids: Dict[str, Optional[float]] = {}
        if session_given and paper_session in ("pre", "post"):
            # Extended session: every open leg is priced at the shared book's
            # bid (the same quote the paper orders used).
            from execution import extended_quotes as eq

            book = quote_book if quote_book is not None else eq.ExtendedQuoteBook()
            nb = eq.session_not_before(now_utc, paper_session)
            leg_syms = sorted({str(x).upper() for x in open_df.get("symbol", pd.Series(dtype=str))
                               .dropna().tolist()}) if not open_df.empty else []
            source: Any = book
            if isinstance(main_ext_quotes, Mapping) and main_ext_quotes.get("session") == paper_session:
                # main_pipeline's held names: its own decision-time bids.
                source = _MainDecisionQuotes(main_ext_quotes, book)
                summary["ext_main_priced"] = sorted(s_ for s_ in leg_syms if s_ in source.held)
            fetch_syms = [s_ for s_ in leg_syms if not (source is not book and s_ in source.held)]
            if fetch_syms:
                book.prefetch(fetch_syms, deadline_seconds=eq.prefetch_deadline_seconds(book),
                              not_before=nb, may_continue=may_persist)
            # Open legs are priced for their exits: the exit spread cap, as
            # main_pipeline and the sleeves use for a SELL.
            rows, reasons = eq.ext_price_rows(rows, source, leg_syms, not_before=nb, peek=True, exit=True)
            exit_rows, _ = eq.ext_price_rows(exit_rows, source, leg_syms, not_before=nb, peek=True,
                                             exit=True)
            unpriced = {s_ for s_, r_ in reasons.items() if r_ is not None}
            summary["ext_unpriced"] = sorted(unpriced)
            if (unpriced and hasattr(book, "peek_stop_exit")
                    and bool(_setting(settings_obj, "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED"))):
                old_quote_book, old_quote_nb = book, nb
                # A name main_pipeline held whose exit or stop it did not send:
                # the legs hold with it (no repricing away from main's decision).
                if source is not book:
                    old_quote_held = {s_ for s_ in source.held if s_ in source._not_sent}
        # Entry arms count open legs as the live budget counts positions: at
        # cycle start, before this cycle's exits.
        open_before = open_df.copy()
        seen: Dict[str, List[int]] = {}
        missing: List[int] = []
        for leg_rec in open_df.to_dict("records"):
            summary["legs_evaluated"] += 1
            leg = _eval_leg(leg_rec)
            sym = str(leg.get("symbol") or "").upper()
            row = exit_rows.get(sym) or rows.get(sym)
            if row is None:
                missing.append(int(leg["id"]))
                continue
            sid = str(leg.get("study_id"))
            if sid in er_profiles:
                leg_id = int(leg["id"])
                if leg_id in er_due:
                    leg = {**dict(leg), "time_stop_due_date": er_due[leg_id]}
                profile = _exit_profile(er_profiles[sid], leg.get("arm"))
                counts = er_counts[sid]
                if sym in unpriced:
                    # Extended session, no usable bid: held, unless a price stop
                    # fires on the standing quote; a time stop never uses it.
                    bid = None
                    if old_quote_book is not None and sym not in old_quote_held:
                        if sym not in old_quote_bids:
                            try:
                                q_, _w = old_quote_book.peek_stop_exit(sym, not_before=old_quote_nb)
                                old_quote_bids[sym] = _positive_finite(getattr(q_, "bid", None)) \
                                    if q_ is not None else None
                            except Exception:  # noqa: BLE001 - no standing quote: held
                                old_quote_bids[sym] = None
                        bid = old_quote_bids[sym]
                    ex = None
                    state = _time_stop_state(leg, profile, session_day)[0]
                    if bid is not None:
                        ex, _why, state = evaluate_exit_rules_leg(leg, {**dict(row), "Price": bid}, profile,
                                                                  session_date=session_day)
                        if ex is not None and ex.close_reason not in EXIT_RULES_OLD_QUOTE_REASONS:
                            ex = None
                    if ex is None:
                        if state in (TIME_STOP_DUE, TIME_STOP_WAIT, TIME_STOP_FIRED):
                            er_wait_unpriced.append(leg_id)
                        elif state == TIME_STOP_CALENDAR_UNAVAILABLE:
                            counts["time_stop_calendar_unavailable"] += 1
                        continue
                    summary.setdefault("ext_old_quote_stops", []).append(leg_id)
                else:
                    ex, _why, state = evaluate_exit_rules_leg(leg, row, profile, session_date=session_day)
                if ex is None:
                    if _why == STOP_SKIP_IMPLAUSIBLE_PRICE_RATIO:
                        ratio = exit_rules_guard_blocked(leg, row, profile)
                        if ratio is not None:
                            _gate()
                            try:
                                if store.mark_guard_blocked(leg_id, price_ratio=ratio, at=now_utc):
                                    summary["guard_blocked"] += 1
                            except Exception as exc:  # noqa: BLE001 -- a disclosure write never stops exits
                                logger.warning("Rule shadow: could not record the guard-blocked stop of leg %s "
                                               "(%s).", leg_id, exc)
                    if state == TIME_STOP_WAIT:
                        er_wait_seen.add(leg_id)
                    elif state == TIME_STOP_CALENDAR_UNAVAILABLE:
                        counts["time_stop_calendar_unavailable"] += 1
                    er_entry[leg_id] = _positive_finite(leg.get("source_entry_price"))
                    seen.setdefault(sym, []).append(leg_id)
                    continue
                gross, net = leg_returns(
                    leg.get("source_entry_price"), ex.exit_price,
                    qty=leg.get("qty"), market_cap=leg.get("market_cap"), cost_model=cost_model,
                )
                _gate()
                if store.close_leg(
                    leg_id, exit_ts=now_utc, exit_price=ex.exit_price,
                    close_reason=ex.close_reason, exit_cycle_id=cycle,
                    gross_ret=gross, net_ret=net,
                    holding_days=holding_days(_hold_from(leg), now_utc),
                    exit_session=summary["paper_session"],
                ):
                    summary["closed"] += 1
                    cbr = summary["closed_by_reason"]
                    cbr[ex.close_reason] = cbr.get(ex.close_reason, 0) + 1
                    if ex.close_reason == TIME_STOP_CLOSE_REASON:
                        counts["time_stops_fired"] += 1
                continue
            if sym in unpriced:
                # Extended session, no usable bid: held this cycle, as the
                # live exit is (no close at an unmeasured or stale price),
                # unless the leg's ATR stop fires on the standing quote.
                bid = None
                if old_quote_book is not None and sym not in old_quote_held:
                    if sym not in old_quote_bids:
                        try:
                            q_, _w = old_quote_book.peek_stop_exit(sym, not_before=old_quote_nb)
                            old_quote_bids[sym] = _positive_finite(getattr(q_, "bid", None)) \
                                if q_ is not None else None
                        except Exception:  # noqa: BLE001 - no standing quote: held
                            old_quote_bids[sym] = None
                    bid = old_quote_bids[sym]
                if bid is None:
                    continue
                ex, _why = evaluate_leg_exit(leg, {**dict(row), "Price": bid})
                if ex is None or ex.close_reason != STOP_ATR_CLOSE_REASON:
                    continue
                summary.setdefault("ext_old_quote_stops", []).append(int(leg["id"]))
            else:
                ex, _why = evaluate_leg_exit(leg, row)
            if ex is None:
                if _why == STOP_SKIP_IMPLAUSIBLE_PRICE_RATIO:
                    ratio = guard_blocked_stop(leg, row)
                    if ratio is not None:
                        _gate()
                        try:
                            if store.mark_guard_blocked(int(leg["id"]), price_ratio=ratio, at=now_utc):
                                summary["guard_blocked"] += 1
                        except Exception as exc:  # noqa: BLE001 -- a disclosure write never stops exits
                            logger.warning("Rule shadow: could not record the guard-blocked stop of leg %s "
                                           "(%s).", leg.get("id"), exc)
                seen.setdefault(sym, []).append(int(leg["id"]))
                continue
            gross, net = leg_returns(
                leg.get("source_entry_price"), ex.exit_price,
                qty=leg.get("qty"), market_cap=leg.get("market_cap"), cost_model=cost_model,
            )
            _gate()
            if store.close_leg(
                int(leg["id"]), exit_ts=now_utc, exit_price=ex.exit_price,
                close_reason=ex.close_reason, exit_cycle_id=cycle,
                gross_ret=gross, net_ret=net,
                holding_days=holding_days(_hold_from(leg), now_utc),
            ):
                summary["closed"] += 1
                cbr = summary["closed_by_reason"]
                cbr[ex.close_reason] = cbr.get(ex.close_reason, 0) + 1
        for sym, ids in seen.items():
            _gate()
            er_ids = [i for i in ids if i in er_entry]
            if not er_ids:
                summary["seen"] += int(store.mark_seen(ids, price=rows[sym].get("Price"), seen_at=now_utc) or 0)
                continue
            # S5 legs: the high-water raise (behind the bad-price guard) and the
            # time-stop waits, in the sighting's transaction.
            px = _positive_finite(rows[sym].get("Price"))
            raise_ids, skip_ids = _high_water_split(er_ids, er_entry, px)
            stats: Dict[str, int] = {}
            summary["seen"] += int(store.mark_seen(
                ids, price=rows[sym].get("Price"), seen_at=now_utc, high_water_ids=raise_ids,
                high_water_skip_ids=skip_ids, time_stop_wait_ids=[i for i in er_ids if i in er_wait_seen],
                stats=stats,
            ) or 0)
            _add_mark_stats(er_counts, open_df, er_ids, stats)
        if er_wait_unpriced:
            _gate()
            n_wait = int(store.bump_time_stop_wait(er_wait_unpriced, at=now_utc) or 0)
            _add_unpriced_waits(er_counts, open_df, er_wait_unpriced, n_wait)
        if missing:
            _gate()
            res = store.bump_missing(missing, session_date=session_date, now=now_utc) or {}
            summary["missing_bumped"] += int(res.get("bumped", 0))
            summary["row_lost"] += int(res.get("row_lost", 0))

        # -- Phase 2: open legs for new main_pipeline entries ---------------
        positions = (paper_store.open_positions_by_strategy([PIPELINE_STRATEGY_ID]) or {}).get(
            PIPELINE_STRATEGY_ID, [])
        entry_ts_raw = paper_store.open_position_entry_ts_by_strategy([PIPELINE_STRATEGY_ID]) or {}
        entry_ts_by_symbol = {
            str(sym).upper(): ts for (sid, sym), ts in entry_ts_raw.items() if sid == PIPELINE_STRATEGY_ID
        }
        try:
            indicators = paper_store.open_position_entry_indicators(PIPELINE_STRATEGY_ID) or {}
        except Exception as exc:  # noqa: BLE001 -- no snapshot ATR: legs open with entry_atr None
            logger.warning(
                "Rule shadow: entry snapshots unavailable (%s); legs open without an entry ATR "
                "(stops use the current row ATR).", exc,
            )
            indicators = {}
        held = {str(p.get("symbol", "") or "").strip().upper() for p in positions}
        held.discard("")
        # A bounded read, not the whole ledger: open legs, legs entered since
        # the previous ET day (the arms' session counts, this cycle's keys),
        # stop closes inside the cooldown window, and every leg of a held
        # symbol (exit studies key legs on a held position's entry).
        all_legs = store.read_ledger_window(
            list(by_id.keys()), entries_since=_ledger_window_start(now_utc),
            stop_closes_since=_stop_cooldown_since(now_utc, settings_obj), symbols=held,
            strict=True,
        )
        existing = _existing_entry_keys(all_legs, held)
        # One lazily opened read-only decision store for every study this cycle.
        entry_decision_store = _shared_decision_store(entry_decision_store)
        for study in studies:
            info: Dict[str, Any] = {"paused": None, "opened": 0, "skipped": {}}
            summary["studies"][study.study_id] = info
            is_entry = _is_entry_study(study)
            is_deferral = _is_deferral_study(study)
            is_sizing = _is_sizing_study(study)
            if is_sizing:
                info["sizing"] = _sizing_info()
            if is_entry:
                info["entry"] = {"candidates": 0, "skipped_reason": None, "error": None,
                                 "arms": {}, "run_recorded": False}
            if is_deferral:
                info["deferral"] = _deferral_info()
            is_exit_rules = _is_exit_rules_study(study)
            if is_exit_rules:
                info["exit_rules"] = er_counts.get(study.study_id) or _exit_rules_info()
            if _settling(study):
                # The study's shadow read is frozen: no read uses a new leg, and
                # its slot is free for the next queued study. Open legs still
                # exit (phase 1). No run marker is written.
                info["settling"] = SETTLING_READ_FROZEN
                summary["settling"][study.study_id] = SETTLING_READ_FROZEN
                continue
            if is_deferral:
                # B resolves even while the study is paused: it completes
                # pairs whose A leg already exists (plan section 2.4).
                _resolve_deferrals(
                    study, info, summary, store=store, open_before=open_before, rows=rows,
                    exit_rows=exit_rows, now_utc=now_utc, cycle_started_at=cycle_started_at,
                    session=summary["paper_session"], cycle=cycle, gate=_gate, settings_obj=settings_obj,
                )
            why = pause_reason(study, settings_obj)
            if why is not None:
                info["paused"] = why
                summary["paused"][study.study_id] = why
                # Once per cycle per study: a paused study is silent otherwise.
                logger.warning("Rule shadow %s: paused (%s); no new legs this cycle, open legs still exit.",
                               study.study_id, why)
                continue
            if (is_deferral or is_sizing or is_exit_rules) and _past_hard_stop(study, now_utc):
                # The read's cohort ends at the hard-stop instant: a later leg
                # is never read. Open legs still exit (phase 1); S4's pending
                # B deferrals resolved above. S5 follows S4/S6 (S2 still
                # collects past its stop, #1553).
                info["hard_stopped"] = HARD_STOP_REACHED
                summary["hard_stopped"][study.study_id] = HARD_STOP_REACHED
                continue
            if is_deferral:
                _open_deferral_entries(
                    study, info, summary, store=store, positions=positions,
                    entry_ts_by_symbol=entry_ts_by_symbol, indicators=indicators, rows=rows,
                    existing=existing, now_utc=now_utc, session=summary["paper_session"], cycle=cycle,
                    gate=_gate, settings_obj=settings_obj, entry_decision_store=entry_decision_store,
                )
                continue
            if is_sizing:
                # Every main_pipeline entry in its own cycle: two legs at the
                # real fill, the weights in rule_shadow_sizing (one txn).
                _open_sizing_entries(
                    study, info, summary, store=store, positions=positions,
                    entry_ts_by_symbol=entry_ts_by_symbol, indicators=indicators, rows=dash_rows,
                    existing=existing, now_utc=now_utc, session=summary["paper_session"],
                    cycle_started_at=cycle_started_at, cycle=cycle, gate=_gate, settings_obj=settings_obj,
                    entry_decision_store=entry_decision_store,
                )
                continue
            if is_entry:
                # Entry studies never mirror main_pipeline's entries: their
                # arms decide from the cycle's BUY candidates.
                _open_entry_study_legs(
                    study, info, summary,
                    entry_candidates=entry_candidates, store=store,
                    open_before=open_before, all_legs=all_legs, positions=positions,
                    entry_ts_by_symbol=entry_ts_by_symbol, paper_store=paper_store,
                    rows=rows, now_utc=now_utc,
                    cycle=cycle, gate=_gate, settings_obj=settings_obj,
                )
                continue
            legs, skipped = plan_new_legs(
                study, positions=positions, entry_ts_by_symbol=entry_ts_by_symbol,
                entry_indicators_by_symbol=indicators, rows=rows, existing_entries=existing,
                now=now_utc,
            )
            info["skipped"] = {k: v for k, v in skipped.items() if v != "before_study_start"}
            late = sorted(k for k, v in skipped.items() if v == "late_open")
            if late:
                logger.warning(
                    "Rule shadow %s: entries outside their entry session get no legs (late_open): %s",
                    study.study_id, ", ".join(late),
                )
            if not legs:
                continue
            _gate()
            n = int(store.open_legs(legs, opened_at=now_utc, opened_cycle_id=cycle) or 0)
            info["opened"] = n
            summary["opened"] += n
            if is_exit_rules:
                info["exit_rules"]["legs_opened"] += n
        return summary
    except _PersistBlocked:
        logger.info("Rule shadow: may_persist() is False; stopped writing for this cycle.")
        return summary
    except Exception as exc:  # noqa: BLE001 -- never crash the cycle (CONSTRAINT #6)
        logger.warning("Rule shadow ledger failed this cycle: %s", exc, exc_info=True)
        summary["error"] = f"{type(exc).__name__}: {exc}"
        return summary
