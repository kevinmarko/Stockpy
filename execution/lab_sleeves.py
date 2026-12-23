"""The paper lab's sleeves on the separate lab ledger (C1 PR 3: ``LabSleeveStep``).

Plan ``.claude/lab_sleeves_c1_implementation_plan.md`` section 3; operator
answers of 2026-11-27 (recorded in ``docs/experiments/lab_README.md`` by #1533).

What it trades
--------------
Each sleeve ``eligibility`` says trades (``execution/lab_eligibility.py``, the
gate only), from ``PAPER_LAB_START_DATE``, toward the target book the nightly
builder froze for that fill day (``OUTPUT_DIR/lab_sleeves/targets/<group>/<arm>/
<signal_day>.json``, the backtest's own schedule entry). It trades nothing
else: no signal, no sizing rule of its own.

When
----
The first **regular-hours** cycle on or after the fill day (the study files:
"rebalanced on the first regular-hours cycle"); never pre/post, never before the
start, never while ``execution/lab_safety_stops.py::trading_status`` says no
(paused, the stops not current for the last finished session, or, after an
un-pause, a target signalled before it: it resumes at its next scheduled
rebalance).

How (frozen per fill day, retry-safe)
-------------------------------------
On the first eligible cycle of a fill day the sleeve's plan is frozen once to
``OUTPUT_DIR/lab_sleeves/plans/<group>/<arm>/<fill_day>.json``: the sleeve's NAV
(``PAPER_LAB_ARM_CASH`` + realized P&L + dividend income + unrealized P&L), each
name's live quote, and the target quantity ``weight x NAV / quote``. Entries
and exits always trade. A kept name (held before and after) is rebalanced only
when it is off its target by at least ``REBALANCE_BAND_FRAC`` (5%) of the
target quantity (operator decision of 2026-12-09); smaller differences are left
alone, except in-band trims needed to fund the entries when the sleeve has no
free cash. ``simulate_book`` (and the replay twin) still rebalance every name
exactly, so the band is a small, disclosed paper tracking difference. A target name with no live quote is dropped and its weight is
spread over the rest (the backtest's rule for a name it cannot buy). Each cycle
then sends only ``target - held`` for every name, sells first, so a retry can
never double a fill; ``OrderManager`` gives every order its deterministic
``client_order_id`` (``make_client_order_id``) and the paper store treats a
FILLED id as a no-op. When every name is within tolerance the plan is done and
the book is left to drift until the next fill day (buy and hold, as in the
backtest). An unfinished plan keeps retrying on later sessions, with its lag,
until a newer target supersedes it. What could not be done (no cash, a risk-gate
block, the step deadline) is recorded in the plan's status file for C2's
fidelity read.

Isolation
---------
Only the lab ledger: ``paper_lab_ledger.open_lab_broker()`` (its own database
and cash; the lab store accepts only ``lab/`` ids and never bridges to
``transactions_store``, so nothing reaches Kelly, the feature-freeze count or
main_pipeline's risk context). ``OrderManager`` with the global kill switch and
a ``PreTradeRiskGate`` whose ``RiskContext`` is the lab account, the sleeve's own
lab positions and the lab start-of-day equity (``ledger="lab"``), with the
lab-only order rate ``PAPER_LAB_MAX_ORDER_RATE_PER_MIN`` (the main
``MAX_ORDER_RATE_PER_MIN`` is untouched) and the sleeves' regime-veto skip (which keeps
the macro check on when the cycle's macro data is unavailable).
Gates: ``LAB_SLEEVES_ENABLED``, ``ADVISORY_ONLY`` off, ``resolve_broker_backend()``
(None when going live: nothing is placed), and ``may_persist`` re-checked before
every write and every order (synthetic or abandoned cycle: nothing). Paper only.
Never raises (CONSTRAINT #6).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time as _time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from execution import lab_files
from execution.lab_registry import requires_complete_book
from settings import settings

logger = logging.getLogger("LabSleeves")

SLEEVES_DIRNAME = "lab_sleeves"
TARGETS_DIRNAME = "targets"
PLANS_DIRNAME = "plans"
STATUS_FILE = "lab_sleeves_status.json"

#: Each C1 arm's rebalance cadence (the study files; ``scripts/lab_sleeve_build.py::ARMS``
#: carries the same, pinned by a test).
CADENCE: Dict[str, str] = {
    "lab/l1_momentum/raw": "monthly",
    "lab/l1_momentum/managed": "monthly",
    "lab/l3_quality/multifactor": "quarterly",
    "lab/l3_quality/quality": "quarterly",
    "lab/l5_short_term_reversal/losers": "weekly",
    "lab/l6_low_volatility/low_vol": "monthly",
    "lab/control/equal_weight": "monthly",
    "lab/control/random": "monthly",
    # Lab plan PR 4: L7 trades on any session its set of open positions
    # changes ("event": every session may be a signal day; the builder writes a
    # ``no_change`` record for a session with nothing to trade); L8 quarterly.
    "lab/l7_earnings_drift/all_reporters": "event",
    "lab/l7_earnings_drift/top_surprise": "event",
    "lab/l8_value/cheap": "quarterly",
}
#: A cadence whose every session is a signal day (L7's event books).
EVENT_CADENCE = "event"
# --- L4 (ETF trend vs 60/40; operator OK 2026-11-30): "Both rebalance on the first
# regular-hours cycle of each month" (docs/experiments/l4_etf_trend.md).
CADENCE.update({"lab/l4_etf_trend/sixty_forty": "monthly", "lab/l4_etf_trend/trend": "monthly"})
# --- end L4
# --- L2 (ML ranker; operator OK 2026-11-30): both arms rebalance monthly
# (docs/experiments/l2_ml_ranker.md, "hold the top 20% ... monthly").
CADENCE.update({"lab/l2_ml_ranker/blend": "monthly", "lab/l2_ml_ranker/gbm": "monthly"})
# --- end L2
# --- L17 (losers kept until they recover; registered 2026-12-23): weekly, like L5's losers, its control.
CADENCE["lab/l17_low_turnover_reversal/patient_losers"] = "weekly"
# --- end L17

#: A remaining difference this small is done (shares; and notional dollars).
#: Exits are the exception: a name leaving the book sells all of it, dust included.
QTY_TOL = 1e-6
NOTIONAL_TOL = 0.01
#: A holding above this is a position to exit (the paper store deletes a
#: position whose quantity falls under 1e-9: ``paper_account_store._QTY_EPSILON``).
_HELD_EPS = 1e-9
#: A plan whose only remainder is cash-limited buys worth at most this share of
#: the sleeve's NAV is done (price drift between the plan's quotes and the fills;
#: batch review #10). A larger shortfall keeps retrying.
CASH_LIMITED_TOL_FRAC = 0.005
#: Rebalance band (operator decision of 2026-12-09, lab_README dated note): a
#: name held before and after the fill day whose remaining difference is under
#: this share of its target quantity is left as it is. Entries and exits always
#: trade; an in-band trim is added only to fund entries (``remaining_orders``).
#: A module constant, not a setting: a lab method changes only through a dated
#: lab_README amendment.
REBALANCE_BAND_FRAC = 0.05
#: Share of PIPELINE_STEP_TIMEOUT_SECONDS the order loop may use.
_DEADLINE_FRACTION = 0.8

TradingDayFn = Callable[[date], Optional[bool]]


# ---------------------------------------------------------------------------
# Calendar (NYSE holiday calendar; no network)
# ---------------------------------------------------------------------------

def is_signal_day(d: date, cadence: str, is_trading_day: TradingDayFn) -> Optional[bool]:
    """Whether session ``d`` is a signal day for ``cadence`` (its next session is
    in another week, month, or quarter-end month); None = calendar unavailable."""
    from execution import lab_eligibility as le

    ok = is_trading_day(d)
    if ok is None:
        return None
    if not ok:
        return False
    if cadence == EVENT_CADENCE:
        return True
    n = le.next_session(d, is_trading_day)
    if n is None:
        return None
    if cadence == "weekly":
        return tuple(n.isocalendar())[:2] != tuple(d.isocalendar())[:2]
    month_end = (n.year, n.month) != (d.year, d.month)
    if cadence == "quarterly":
        return month_end and d.month in (3, 6, 9, 12)
    return month_end


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def sleeves_dir(output_dir: Path) -> Path:
    return Path(output_dir) / SLEEVES_DIRNAME


def _parts(sleeve_id: str) -> Tuple[str, str]:
    _, group, arm = sleeve_id.split("/")
    return group, arm


def read_targets(output_dir: Path, sleeve_id: str) -> Dict[date, Dict[str, Any]]:
    """``{fill_day: target record}`` from the builder's write-once files. An
    unreadable or malformed file is skipped (never traded)."""
    group, arm = _parts(sleeve_id)
    folder = sleeves_dir(output_dir) / TARGETS_DIRNAME / group / arm
    out: Dict[date, Dict[str, Any]] = {}
    if not folder.is_dir():
        return out
    for p in sorted(folder.glob("*.json")):
        try:
            rec = lab_files.read_json(p)
            w = rec["weights"]
            if not isinstance(w, dict) or rec.get("sleeve_id", sleeve_id) != sleeve_id:
                raise ValueError("malformed target")
            weights = {str(k): float(v) for k, v in w.items()}
            if any(not math.isfinite(v) or v < 0 for v in weights.values()) or sum(weights.values()) > 1 + 1e-9:
                raise ValueError("target weights are not a long-only book")
            rec["weights"] = weights
            rec["_path"] = str(p)
            rec["_sha256"] = hashlib.sha256(p.read_bytes()).hexdigest()
            out[date.fromisoformat(str(rec["fill_day"]))] = rec
        except Exception as exc:  # noqa: BLE001 -- an unreadable target is never traded
            logger.warning("lab sleeves: target %s unreadable (%s); not traded", p, exc)
    return out


def plan_path(output_dir: Path, sleeve_id: str, fill_day: date) -> Path:
    group, arm = _parts(sleeve_id)
    return sleeves_dir(output_dir) / PLANS_DIRNAME / group / arm / f"{fill_day.isoformat()}.json"


def status_path(output_dir: Path, sleeve_id: str, fill_day: date) -> Path:
    group, arm = _parts(sleeve_id)
    return sleeves_dir(output_dir) / PLANS_DIRNAME / group / arm / f"{fill_day.isoformat()}.status.json"


def read_plan(output_dir: Path, sleeve_id: str, fill_day: date) -> Optional[Dict[str, Any]]:
    try:
        rec = lab_files.read_json(plan_path(output_dir, sleeve_id, fill_day))
        return rec if isinstance(rec, dict) else None
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001 -- an unreadable plan is never traded or replaced
        logger.warning("lab sleeves: plan for %s %s unreadable (%s)", sleeve_id, fill_day, exc)
        return {"_unreadable": True}


def read_status(output_dir: Path, sleeve_id: str, fill_day: date) -> Dict[str, Any]:
    try:
        rec = lab_files.read_json(status_path(output_dir, sleeve_id, fill_day))
        return rec if isinstance(rec, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


# ---------------------------------------------------------------------------
# Planning (pure)
# ---------------------------------------------------------------------------

def _qty(x: float) -> float:
    return math.trunc(x * 1e6) / 1e6


def plan_targets(weights: Mapping[str, float], quotes: Mapping[str, float], nav: float) -> Tuple[Dict[str, float], List[str]]:
    """Target quantities ``weight x nav / quote``. A name with no usable quote
    is dropped and its weight spread over the rest (``simulate_book``'s rule).
    Pure. Returns ``(target_qty, unfillable)``."""
    usable = {s: float(w) for s, w in weights.items()
              if w > 0 and s in quotes and math.isfinite(float(quotes[s])) and float(quotes[s]) > 0}
    unfillable = sorted(s for s, w in weights.items() if w > 0 and s not in usable)
    want = float(sum(float(w) for w in weights.values() if w > 0))
    got = float(sum(usable.values()))
    scale = (want / got) if (got > 0 and want > 0) else 0.0
    out = {s: _qty(w * scale * nav / float(quotes[s])) for s, w in usable.items()}
    return {s: q for s, q in out.items() if q > 0}, unfillable


def _cash_limited_remainder(orders: Sequence[Tuple[str, str, float]], results: Sequence[Mapping[str, Any]],
                            quotes: Mapping[str, float], nav: float) -> bool:
    """True when every order left this cycle is a buy that was cash-limited or
    skipped for lack of cash, and their whole planned notional is at most
    ``CASH_LIMITED_TOL_FRAC`` of the sleeve's NAV. Anything else (a sell, an
    order that did not run, a missing quote, a non-finite NAV) is not done."""
    if not orders or len(results) != len(orders) or not (math.isfinite(nav) and nav > 0):
        return False
    short = 0.0
    for (sym, side, qty), rec in zip(orders, results):
        if side != "buy":
            return False
        if not (rec.get("cash_limited") or rec.get("status") == "skipped: lack of cash"):
            return False
        px = quotes.get(sym)
        if px is None or not (math.isfinite(float(px)) and float(px) > 0):
            return False
        short += float(qty) * float(px)
    return short <= CASH_LIMITED_TOL_FRAC * nav


async def _settled_after_fills(store: Any, sid: str, plan: Mapping[str, Any],
                               results: Sequence[Mapping[str, Any]], prices: Mapping[str, float],
                               free_cash: float) -> bool:
    """True when every order this cycle sent for ``sid`` filled AND the lab
    ledger's own open quantities for it (``open_positions_by_strategy``: a
    table read, no quote fetch) leave :func:`remaining_orders` nothing to send.

    Anything else is False and the next cycle checks as before: no order, an
    order not filled (deferred, skipped, rejected, errored, partial), or a
    ledger read that fails (logged at DEBUG; never raises)."""
    if not results or any(str(r.get("status", "")).lower() != "filled" for r in results):
        return False
    reader = getattr(store, "open_positions_by_strategy", None)
    if reader is None:
        return False
    try:
        rows = (await asyncio.to_thread(reader, [sid]) or {}).get(sid, [])
        held_after: Dict[str, float] = {}
        for r in rows:
            sym = str(r["symbol"]).upper()
            held_after[sym] = held_after.get(sym, 0.0) + float(r["qty"])
    except Exception as exc:  # noqa: BLE001 -- unknown holdings: leave it to the next cycle
        logger.debug("lab sleeves %s: post-fill position read failed (%s); the next cycle checks", sid, exc)
        return False
    left = remaining_orders(plan.get("target_qty") or {}, held_after, prices,
                            free_cash=free_cash, band_frac=REBALANCE_BAND_FRAC)
    return not left


def remaining_orders(target_qty: Mapping[str, float], held: Mapping[str, float],
                     prices: Mapping[str, float], *, free_cash: Optional[float] = None,
                     band_frac: float = REBALANCE_BAND_FRAC) -> List[Tuple[str, str, float]]:
    """``[(symbol, side, qty)]`` taking ``held`` toward ``target_qty`` (0 for a
    held name not in the target), sells first then buys, each sorted by symbol.

    A difference under ``QTY_TOL`` shares or ``NOTIONAL_TOL`` dollars is done.
    Entries (nothing held) and exits (target 0) always trade; an exit sells
    exactly the held quantity, untruncated, even a sub-tolerance dust. A kept name
    (held before and after) trades only when its difference is at least
    ``band_frac`` of its target quantity; an in-band difference is left alone,
    with one exception: when the must-trade buys cost more than the must-trade
    sells bring in plus ``free_cash`` (unknown or not finite counts as 0),
    in-band trims (sells down to target) are added, largest notional first,
    until the shortfall is covered (to within ``NOTIONAL_TOL``), so entries are
    never starved by the band. With no must-trade buy no trim is ever added
    (an overdraft alone is not a reason to sell a name inside its band).
    In-band top-up buys are never sent. A name with no finite price is never
    banded away (its notional is unknown)."""
    sells, buys, trims = [], [], []
    must_buy = must_sell = 0.0
    for s in sorted(set(target_qty) | set(held)):
        tq = float(target_qty.get(s, 0.0))
        hq = float(held.get(s, 0.0))
        diff = tq - hq
        px = prices.get(s)
        pxf = float(px) if px is not None else float("nan")
        known = math.isfinite(pxf)
        notional = abs(diff) * pxf if known else float("inf")
        if tq < QTY_TOL and hq > _HELD_EPS:
            # An exit sells exactly what is held, whatever its size. Never
            # ``_qty`` (truncation to 1e-6) here: a held 4.0217159999 then sold
            # 4.021715 and left ~1e-6 of dust that both tolerances below skip
            # forever (CMCSA, L5, 2026-12-14; the sleeve runners' twin: #1686).
            # The same rule clears dust already held: it is sold, not skipped.
            sells.append((s, "sell", hq))
            must_sell += abs(diff) * pxf if known else 0.0
            continue
        if abs(diff) < QTY_TOL or notional < NOTIONAL_TOL:
            continue
        order = (s, "buy" if diff > 0 else "sell", _qty(abs(diff)))
        kept = abs(hq) >= QTY_TOL and abs(tq) >= QTY_TOL
        if kept and known and abs(diff) < band_frac * abs(tq) - 1e-12:
            if diff < 0:
                trims.append((notional, order))
            continue
        if diff > 0:
            buys.append(order)
            must_buy += notional if known else 0.0
        else:
            sells.append(order)
            must_sell += notional if known else 0.0
    free = float(free_cash) if free_cash is not None else 0.0
    if not math.isfinite(free):
        free = 0.0
    shortfall = must_buy - must_sell - free
    # Trims only fund entries: with no must-trade buy (an overdraft of a few cents
    # after a fill above the prelude quote, or float noise) nothing is sold, and a
    # shortfall of a cent or less is covered. A negative ``free`` still counts
    # when there ARE entries (the overdraft has to be covered to afford them).
    if must_buy > 0:
        for notional, order in sorted(trims, key=lambda t: (-t[0], t[1][0])):
            if shortfall <= NOTIONAL_TOL:
                break
            sells.append(order)
            shortfall -= notional
    sells.sort(key=lambda o: o[0])
    return [o for o in sells + buys if o[2] > 0]


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

@dataclass
class LabSleeveReport:
    ran: bool
    reason: Optional[str]
    generated_at: str
    session_date: Optional[str] = None
    preview: bool = False
    deferred: int = 0
    sleeves: List[Dict[str, Any]] = field(default_factory=list)
    #: ``(once-key, title, message)``: each key is pushed once (a write-once marker).
    pushes: List[Tuple[str, str, str]] = field(default_factory=list)
    #: Seconds per phase of a cycle with work (the injected ``clock``): ``mark_s`` (the one
    #: live mark of the lab book), ``ledger_reads_s`` (the closed-trade and income reads
    #: of the lab DB that follow it, batch review 26 br007), ``quotes_s`` (the serial quote
    #: prelude), ``orders_s`` (plans and the paced order loop) and ``step_s``, with ``positions_marked``,
    #: ``quotes_fetched`` and ``quotes_needed``. Empty when nothing had work.
    timings: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def summary_line(report: LabSleeveReport) -> str:
    """The one INFO line a lab run with work logs (2026-12-07: the step logged nothing of
    its own, so a 6-minute wait before the first fill could not be told apart in the log).
    Same shape as the rule-arm and module sleeves' lines, plus the phase timings."""
    statuses: Dict[str, int] = {}
    not_sent: Dict[str, int] = {}
    for row in report.sleeves:
        for o in row.get("orders") or []:
            st = str(o.get("status", ""))
            key = st.split(":", 1)[0]  # "skipped: lack of cash" -> "skipped"
            # Batch review 26 br006: a kill-switch refusal or an exception before the
            # broker answered never reached the broker, so it is not a submission.
            bucket = not_sent if o.get("sent") is False else statuses
            bucket[key] = bucket.get(key, 0) + 1
    submitted = sum(n for k, n in statuses.items() if k not in ("skipped", "deferred", "preview"))
    unsent = ""
    if not_sent:
        unsent = (f", {sum(not_sent.values())} not sent ("
                  + ", ".join(f"{k} {n}" for k, n in sorted(not_sent.items())) + ")")
    with_work = sum(1 for row in report.sleeves if "orders" in row)
    detail = ", ".join(f"{k} {n}" for k, n in sorted(statuses.items())) or "none"
    t = report.timings

    def _s(key: str) -> str:
        v = t.get(key)
        return f"{v:.1f} s" if isinstance(v, (int, float)) and math.isfinite(v) else "n/a"

    n_reused = t.get("quotes_reused")
    reused_note = f", {n_reused} reused" if n_reused else ""
    return (f"lab sleeves: {len(report.sleeves)} sleeves, {with_work} with work, {submitted} orders submitted "
            f"({detail}){unsent}, {report.deferred} deferred; mark {_s('mark_s')} ({t.get('positions_marked', 'n/a')} positions), "
            f"ledger reads {_s('ledger_reads_s')}, quotes {_s('quotes_s')} ({t.get('quotes_fetched', 'n/a')} of {t.get('quotes_needed', 'n/a')}"
            f"{reused_note}), "
            f"orders {_s('orders_s')}; step {_s('step_s')} (session {report.session_date}"
            f"{', preview' if report.preview else ''})")


# ---------------------------------------------------------------------------
# Running against the lab broker
# ---------------------------------------------------------------------------

async def run_lab_sleeves(
    *,
    output_dir: Path,
    now: Optional[datetime] = None,
    market_open: Optional[Callable[[datetime], bool]] = None,
    may_persist: Optional[Callable[[], bool]] = None,
    macro_dto: Any = None,
    broker: Any = None,
    quote_book: Any = None,
    pacer: Any = None,
    clock: Callable[[], float] = _time.monotonic,
    deadline_s: Optional[float] = None,
    is_trading_day: Optional[TradingDayFn] = None,
    preview: bool = False,
    notify: Optional[Callable[[str, str, str], Any]] = None,
) -> LabSleeveReport:
    """Plan (once per fill day) and place the lab sleeves' paper orders on the
    lab ledger. ``preview`` plans with live quotes and writes, submits and
    pushes nothing (``scripts/lab_sleeves.py --preview``). Never raises."""
    now = now or datetime.now(timezone.utc)
    report = LabSleeveReport(False, None, now.isoformat(), preview=preview)
    t0 = clock()

    def _may_persist() -> bool:
        return not preview and (may_persist is None or bool(may_persist()))

    async def _finish() -> None:
        """Mark the run done, send the once-only pushes and write the status file."""
        report.ran = True
        if not preview and notify is not None and _may_persist():
            for key, title, msg in report.pushes:
                try:
                    marked = await asyncio.to_thread(
                        lab_files.write_once, sleeves_dir(output_dir) / ".pushed" / key, msg + "\n")
                    if marked:
                        # alerting.notify is a blocking HTTP POST: off the event loop.
                        await asyncio.to_thread(notify, title, msg, "high")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("lab sleeves: push failed: %s", exc)
        if not preview and _may_persist():
            lab_files.replace_atomic(sleeves_dir(output_dir) / STATUS_FILE,
                                     lab_files.to_json(report.to_dict()) + "\n")

    try:
        if not getattr(settings, "LAB_SLEEVES_ENABLED", True):
            report.reason = "LAB_SLEEVES_ENABLED is off"
            return report
        if getattr(settings, "ADVISORY_ONLY", True) and not preview:
            report.reason = "ADVISORY_ONLY: paper order submission is quarantined"
            return report
        from execution.broker_selection import resolve_broker_backend

        if resolve_broker_backend() is None and not preview:
            report.reason = "going live: the automated paper path places no orders"
            return report
        from execution import lab_eligibility as le
        from execution import lab_safety_stops as ss
        from execution import paper_lab_ledger
        from shared.market_hours import et_session_date

        if is_trading_day is None:
            from shared.market_hours import is_nyse_trading_day as is_trading_day  # noqa: N813
        start = paper_lab_ledger.start_date()
        if start is None:
            report.reason = "PAPER_LAB_START_DATE unreadable (fail closed)"
            return report
        today = et_session_date(now)
        report.session_date = today.isoformat()
        if today < start and not preview:
            report.reason = f"before the lab's start ({start})"
            return report
        if not preview:
            from execution import extended_quotes as eq

            sess = await asyncio.to_thread(eq.paper_session_or_regular, now, market_open, label="lab sleeves")
            if sess != "regular":
                report.reason = f"not the regular session ({sess or 'closed'}): the lab trades regular hours only"
                return report
        last_session = le.previous_session(today, is_trading_day)
        if last_session is None:
            report.reason = "NYSE holiday calendar unavailable (fail closed)"
            return report
        trading = {sid: ts for sid, ts in le.trading_sleeves(output_dir).items() if sid in CADENCE}
        if not trading:
            report.ran = True
            report.reason = "no lab sleeve trades (eligibility)"
            return report

        if broker is None:
            broker = paper_lab_ledger.open_lab_broker(quote_book=quote_book)
        if broker is None:
            report.reason = "the lab ledger is unavailable (nothing placed)"
            return report
        store = broker.store
        if getattr(store, "ledger", None) != paper_lab_ledger.LEDGER:
            report.reason = "refused: the broker is not on the lab ledger"
            return report
        # Positions, account, stats and income are read only once a sleeve is known to have
        # work (below): the lab broker's position/account reads MARK every open lab position at
        # a live quote (~430 names), which an idle cycle must not pay for.
        ids = sorted(trading)
        from execution.forward_test_sleeves import (
            sleeve_income_by_strategy, sleeve_risk_skip_keeping_missing_macro,
        )

        arm_cash = float(settings.PAPER_LAB_ARM_CASH)

        def _scan_targets(sid: str) -> Dict[date, Dict[str, Any]]:
            """The sleeve's targets (read and hashed) and, outside a preview,
            older unfinished plans marked superseded. File I/O: run in a thread."""
            # A preview also shows a target whose fill day is still ahead.
            targets = {f: r for f, r in read_targets(output_dir, sid).items()
                       if (preview or f <= today) and f >= trading[sid].start}
            # An event book's "no change" record says the builder ran for that
            # session and nothing is to be traded: it answers the missing-target
            # check below, never becomes a plan.
            seen.update(targets)
            targets = {f: r for f, r in targets.items() if not r.get("no_change")}
            if targets and not preview:
                fill = max(targets)
                # An older fill day's unfinished plan is superseded by this one (C2's fidelity input).
                for old in sorted(f for f in targets if f < fill):
                    st_old = read_status(output_dir, sid, old)
                    if st_old.get("done") or st_old.get("superseded_by"):
                        continue  # settled: no plan read
                    if read_plan(output_dir, sid, old) is not None and _may_persist():
                        st_old["superseded_by"] = fill.isoformat()
                        lab_files.replace_atomic(status_path(output_dir, sid, old), lab_files.to_json(st_old) + "\n")
            return targets

        work: List[Tuple[str, date, Dict[str, Any], Dict[str, Any]]] = []
        for sid in ids:
            row: Dict[str, Any] = {"strategy_id": sid, "start": trading[sid].start.isoformat()}
            report.sleeves.append(row)
            seen: Dict[date, Dict[str, Any]] = {}
            targets = await asyncio.to_thread(_scan_targets, sid)
            # Today is a fill day when the last session was a signal day. Its
            # target must exist whether or not older ones do (batch review #10:
            # checked only for an empty target set, the alert went silent after
            # a sleeve's first fill).
            due = (not preview and today >= trading[sid].start
                   and is_signal_day(last_session, CADENCE[sid], is_trading_day) is True)
            if due and today not in targets and today not in seen:
                report.pushes.append((f"targets_missing_{sid.replace('/', '_')}_{today}",
                                      "Lab sleeves: targets missing",
                                      f"{sid} has no target for its fill day {today}: nothing traded for it; "
                                      "check the lab scheduler's sleeve stage"))
                row["targets_missing"] = today.isoformat()
            if not targets:
                row["skip"] = "no target for a fill day on or before today"
                continue
            fill = max(targets)
            tgt = targets[fill]
            row.update({"fill_day": fill.isoformat(), "signal_day": tgt.get("signal_day")})
            first_fill = min(targets)
            try:
                signal = date.fromisoformat(str(tgt.get("signal_day")))
            except ValueError:
                row["skip"] = "the target has no signal day (not traded)"
                continue
            st = await asyncio.to_thread(ss.trading_status, sid, last_session=last_session,
                                         first_fill=first_fill, signal_day=signal)
            if not st.ok:
                row["skip"] = st.reason
                continue
            plan, fill_status = await asyncio.to_thread(
                lambda sid_=sid, f_=fill: (read_plan(output_dir, sid_, f_), read_status(output_dir, sid_, f_)))
            if plan and plan.get("_unreadable"):
                row["skip"] = "its plan file is unreadable (never replaced; not traded)"
                continue
            if plan is not None and fill_status.get("done"):
                row["skip"] = "rebalance done for this fill day"
                continue
            work.append((sid, fill, tgt, plan or {}))

        if not work:
            # Every sleeve is skipped (its row says why): nothing is planned or ordered, so
            # nothing is marked and no live quote is fetched.
            report.reason = "no lab sleeve has a plan or order this cycle (positions not marked)"
            logger.info("lab sleeves: %d sleeves, none with work this cycle (session %s): nothing marked or quoted",
                        len(report.sleeves), report.session_date)
            await _finish()
            return report

        # ONE live mark of the lab book (account and positions agree), only for a cycle with work.
        t_mark = clock()
        both = getattr(broker, "get_account_and_positions", None)
        if both is not None:
            account, open_pos = await both()
        else:
            open_pos = await broker.get_open_positions()
            account = await broker.get_account()
        pos_by: Dict[str, Dict[str, Any]] = {}
        for p in open_pos:
            if p.strategy_id in trading:
                pos_by.setdefault(p.strategy_id, {})[str(p.symbol).upper()] = p
        report.timings.update({"mark_s": clock() - t_mark, "positions_marked": len(open_pos)})
        # Timed apart from the mark (batch review 26 br007): a slow lab-DB read must not
        # read as a slow mark.
        t_reads = clock()
        stats = await asyncio.to_thread(store.closed_trade_stats_by_strategy, ids)
        income = await asyncio.to_thread(sleeve_income_by_strategy, store, ids)
        report.timings["ledger_reads_s"] = clock() - t_reads

        # Live quotes for every name a plan or an exit may need.
        need = set()
        for sid, _f, tgt, plan in work:
            need |= set(plan.get("target_qty") or tgt["weights"])
            need |= set(pos_by.get(sid, {}))
        quotes: Dict[str, float] = {}
        # Planning quotes only size the frozen plan (every order fetches its own fill quote),
        # so the cycle's own recent /quote answer -- the live mark above fetched most of these
        # names a minute ago -- is reused when the broker offers it (get_planning_quote),
        # instead of asking FMP again through the 0.25 s throttle. Each reused name is listed.
        planning_fn = getattr(broker, "get_planning_quote", None)
        quote_fn = getattr(broker, "get_live_quote_price", None)
        reused: set = set()
        # The same deadline the order loop uses (same clock, same t0, same value), now also
        # bounding the serial quote prelude: an FMP cooldown there must not use the whole step
        # timeout with nothing ordered or recorded.
        if deadline_s is None:
            deadline_s = _DEADLINE_FRACTION * float(getattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 1800) or 1800)
        prelude_cut = False
        t_quotes = clock()
        for sym in sorted(need):
            if quote_fn is None and planning_fn is None:
                break
            if not preview and clock() - t0 > deadline_s:
                prelude_cut = True
                break
            try:
                was_reused = False
                if planning_fn is not None:
                    px, was_reused = await planning_fn(sym)
                else:
                    px = await quote_fn(sym)
                px = float(px) if px is not None else float("nan")
                if was_reused and math.isfinite(px) and px > 0:
                    reused.add(sym)
            except Exception as exc:  # noqa: BLE001 -- no quote -> not planned / not sent
                logger.debug("lab sleeves: quote for %s failed (%s)", sym, exc)
                continue
            if math.isfinite(px) and px > 0:
                quotes[sym] = px

        report.timings.update({"quotes_s": clock() - t_quotes, "quotes_fetched": len(quotes),
                               "quotes_needed": len(need), "quotes_reused": len(reused)})
        t_orders = clock()
        from execution.broker_base import OrderIntent, OrderPriority, OrderSide, OrderType
        from execution.kill_switch import KillSwitchActiveError
        from execution.order_manager import OrderManager
        from execution.priority_queue import RateWindowPacer
        from execution.risk_gate import PreTradeRiskGate, RiskContext
        from execution import start_of_day_equity as sod

        rate = int(getattr(settings, "PAPER_LAB_MAX_ORDER_RATE_PER_MIN", 60))
        if preview:
            start_eq = None  # a preview submits nothing and writes nothing
        else:
            # The lab ledger's own start-of-day equity, same rule as the main
            # ledger (execution/unpriced_marks.py for cost-basis marks).
            def _record_sod():
                return sod.for_risk_gate(account, open_pos, now, ledger="lab",
                                         record=bool(_may_persist()))

            start_eq = await asyncio.to_thread(_record_sod)
        om = OrderManager(broker, dry_run=False, risk_gate=PreTradeRiskGate(max_order_rate_per_min=rate),
                          risk_skip=sleeve_risk_skip_keeping_missing_macro(macro_dto))
        pacer = pacer if pacer is not None else RateWindowPacer(rate)
        try:
            cash_now = float(getattr(account, "cash", float("nan")))
        except (TypeError, ValueError):
            cash_now = float("nan")
        halted = False
        prelude_skipped = 0

        for sid, fill, tgt, plan in work:
            row = next(r for r in report.sleeves if r["strategy_id"] == sid)
            held_pos = pos_by.get(sid, {})
            held = {s: float(p.qty) for s, p in held_pos.items()}
            mv = {s: float(p.market_value) for s, p in held_pos.items()}
            unreal = sum(float(p.unrealized_pl) for p in held_pos.values())
            realized = float((stats.get(sid) or {}).get("realized_pnl") or 0.0)
            inc = float(income.get(sid, 0.0))
            equity = arm_cash + realized + inc + unreal
            if not plan:
                if any(getattr(p, "mark_is_estimated", False) for p in held_pos.values()):
                    row["skip"] = "a held mark is estimated (no live quote): no plan this cycle"
                    continue
                if not (math.isfinite(equity) and equity > 0):
                    row["skip"] = "sleeve equity is not positive: no plan"
                    continue
                unquoted = (set(tgt["weights"]) | set(held)) - set(quotes)
                if prelude_cut and unquoted:
                    # The plan is write-once: a plan built from a partial quote set would freeze a
                    # degraded book. Nothing is quoted-and-guessed; the next cycle plans it whole.
                    # An unquoted name may also come from an earlier failed quote, so the text
                    # states both facts rather than blaming the cut alone.
                    row["skip"] = (f"step deadline reached during the quote prelude and {len(unquoted)} "
                                   "target/held name(s) have no quote: no plan this cycle; retries next cycle")
                    prelude_skipped += 1
                    continue
                target_qty, unfillable = plan_targets(tgt["weights"], quotes, equity)
                if tgt["weights"] and not target_qty:
                    row["skip"] = "no target name has a live quote: no plan this cycle"
                    continue
                if unfillable and requires_complete_book(sid):
                    # A degraded book is a different strategy (L4 decision 5): write nothing (the
                    # plan is write-once) and look again at the next cycle.
                    row["skip"] = ("no live quote for " + ", ".join(unfillable)
                                   + ": this group never trades a degraded book, no plan this cycle; retries next cycle")
                    continue
                plan = {
                    "strategy_id": sid, "fill_day": fill.isoformat(), "signal_day": tgt.get("signal_day"),
                    "planned_at": now.isoformat(), "planned_session": today.isoformat(),
                    "lag_sessions": _sessions_between(fill, today, is_trading_day),
                    "target_file": tgt["_path"], "target_sha256": tgt["_sha256"],
                    "nav": equity, "invested": float(sum(tgt["weights"].values())),
                    "prices": {s: quotes[s] for s in sorted(set(target_qty) | set(held)) if s in quotes},
                    "target_qty": target_qty, "unfillable": unfillable,
                    # Names whose plan price is the cycle's own earlier /quote answer
                    # (at most CYCLE_QUOTE_REUSE_SECONDS old) rather than a new request.
                    "quotes_reused": sorted(s for s in (set(target_qty) | set(held)) if s in reused),
                    "rule": ("target = weight x NAV / quote at plan time; entries/exits always traded; kept names "
                             "traded only when off target by >=5% of target (in-band trims added only to fund entries)"),
                }
                if not preview:
                    if not _may_persist():
                        row["skip"] = "cycle abandoned: no plan written"
                        continue
                    if not lab_files.write_once_json(plan_path(output_dir, sid, fill), plan):
                        plan = read_plan(output_dir, sid, fill) or {}
                        if not plan or plan.get("_unreadable"):
                            row["skip"] = "a concurrent plan could not be read"
                            continue
                row["plan_created"] = True
            row["nav"] = equity
            # Free sleeve cash: equity minus what it holds now (sells add their proceeds).
            free = equity - sum(mv.values())
            orders = remaining_orders(plan.get("target_qty") or {}, held, {**plan.get("prices", {}), **quotes},
                                      free_cash=free, band_frac=REBALANCE_BAND_FRAC)
            status = read_status(output_dir, sid, fill)
            status.setdefault("attempts", 0)
            status["attempts"] = int(status["attempts"]) + (0 if preview else 1)
            status.update({"last_cycle": now.isoformat(), "remaining": len(orders),
                           "lag_sessions": _sessions_between(fill, today, is_trading_day)})
            results: List[Dict[str, Any]] = []
            for sym, side, qty in orders:
                rec = {"symbol": sym, "side": side, "qty": qty}
                results.append(rec)
                if preview:
                    rec["status"] = "preview"
                    continue
                if halted:
                    rec["status"] = "skipped: kill switch active"
                    continue
                if not _may_persist():
                    rec["status"] = "skipped: cycle abandoned"
                    continue
                if clock() - t0 > deadline_s:
                    report.deferred += 1
                    rec["status"] = "deferred: step deadline"
                    continue
                px = quotes.get(sym, float("nan"))
                if not (math.isfinite(px) and px > 0):
                    rec["status"] = "skipped: no live quote"
                    continue
                if side == "buy":
                    need_cash = qty * px
                    if not (need_cash <= free + 1e-9 and math.isfinite(cash_now) and need_cash <= cash_now):
                        # Buy the share that fits rather than nothing (batch review
                        # #10): earlier buys are charged at their fill price, so
                        # drift across a fully invested basket leaves the last name
                        # a few dollars short of its plan-time cost.
                        room = min(free, cash_now) if math.isfinite(cash_now) else float("nan")
                        fit = _qty(room / px) if (math.isfinite(room) and room > 0) else 0.0
                        status.setdefault("cash_skips", []).append(
                            {"at": now.isoformat(), "symbol": sym, "need": need_cash, "sleeve_free": free,
                             "bought_qty": fit if fit * px >= NOTIONAL_TOL else 0.0})
                        if not (fit > QTY_TOL and fit * px >= NOTIONAL_TOL):
                            rec["status"] = "skipped: lack of cash"
                            continue
                        rec["qty"] = qty = fit
                        rec["cash_limited"] = True
                target_after = float((plan.get("target_qty") or {}).get(sym, 0.0))
                intent = OrderIntent(
                    strategy_id=sid, symbol=sym, side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
                    qty=qty, order_type=OrderType.MARKET, priority=OrderPriority.NORMAL,
                    target_qty=abs(target_after), allow_short=False)
                intent.session = "regular"
                intent.decision_context = {
                    "kind": "entry" if side == "buy" else "exit",
                    "provenance": "lab_sleeve", "provenance_tag": f"lab_sleeve:{sid}"[:100],
                    "close_reason": None if side == "buy" else "lab_rebalance",
                    "decision_rationale": (f"lab sleeve {sid}: rebalance to its {fill} target "
                                           f"(signal {plan.get('signal_day')})")[:500],
                    "key_indicators_json": json.dumps({"target_file": plan.get("target_file"),
                                                       "target_sha256": plan.get("target_sha256"),
                                                       "target_qty": target_after}),
                }
                try:
                    await pacer.wait_for_slot()
                    # Re-checked after the rate wait (up to a minute): it can
                    # outlast the step or the cycle.
                    if not _may_persist():
                        rec["status"] = "skipped: cycle abandoned"
                        continue
                    if clock() - t0 > deadline_s:
                        report.deferred += 1
                        rec["status"] = "deferred: step deadline"
                        continue
                    ts = now + timedelta(seconds=max(0.0, clock() - t0))
                    risk_ctx = RiskContext(
                        macro=macro_dto, open_positions=list(held_pos.values()), account=account,
                        current_prices={sym: px}, start_of_day_equity=start_eq, timestamp=ts,
                        is_premium_sell_strategy=False, paper_session=None)
                    res = await om.submit_order_with_idempotency(intent, timestamp=now, risk_context=risk_ctx)
                    st_ = str(res.status.value).lower()
                    rec["status"] = st_
                    rec["error"] = res.error_message
                    try:
                        filled = float(res.filled_qty or 0.0)
                    except (TypeError, ValueError):
                        filled = 0.0
                    try:
                        fpx = float(res.filled_avg_price) if res.filled_avg_price else px
                    except (TypeError, ValueError):
                        fpx = px
                    if side == "buy" and (filled > 0 or st_ in ("accepted", "pending")):
                        spent = max(qty, filled) * fpx
                        cash_now -= spent
                        free -= spent
                    elif side == "sell" and filled > 0:
                        cash_now += filled * fpx
                        free += filled * fpx
                    if st_ in ("error", "rejected") and res.error_message:
                        status.setdefault("blocks", []).append(
                            {"at": now.isoformat(), "symbol": sym, "side": side, "reason": res.error_message})
                except KillSwitchActiveError as exc:
                    logger.critical("lab sleeves %s: kill switch active (%s)", sid, exc)
                    rec["status"] = "kill_switch"
                    rec["sent"] = False
                    halted = True
                except Exception as exc:  # noqa: BLE001 - one order never stops the rest
                    logger.error("lab sleeves %s %s: order failed: %s", sid, sym, exc)
                    rec["status"] = "error"
                    rec["error"] = str(exc)
                    rec["sent"] = False  # raised before (or instead of) a broker answer
            row["orders"] = results
            if not preview:
                # Done when the next cycle would have nothing to send (re-read positions),
                # or when all that is left is buys the sleeve's cash cannot fund and
                # their shortfall is within CASH_LIMITED_TOL_FRAC of its NAV.
                if not orders:
                    status["done"] = True
                    status["done_at"] = now.isoformat()
                elif _cash_limited_remainder(orders, results, quotes, equity):
                    status["done"] = True
                    status["done_at"] = now.isoformat()
                    status["done_reason"] = "cash_limited_remainder"
                elif not halted and _may_persist() and await _settled_after_fills(
                        store, sid, plan, results, {**plan.get("prices", {}), **quotes}, free):
                    # Every order filled and the ledger's own quantities (re-read, no mark)
                    # leave nothing to send: the same check the next cycle would make, made
                    # now, so the next cycle does not mark and re-quote the book just to
                    # find nothing to do (2026-12-20 cycle profile: ~225-230 s at 11:16).
                    status["done"] = True
                    status["done_at"] = now.isoformat()
                    status["done_reason"] = "settled_in_cycle"
                    status["remaining"] = 0
                    row["settled_in_cycle"] = True
                if _may_persist():
                    lab_files.replace_atomic(status_path(output_dir, sid, fill), lab_files.to_json(status) + "\n")
            row["plan"] = {k: plan.get(k) for k in ("fill_day", "signal_day", "nav", "invested", "unfillable")}
            row["remaining"] = len(orders)
        report.timings.update({"orders_s": clock() - t_orders, "step_s": clock() - t0})
        logger.info("%s", summary_line(report))
        if prelude_cut:
            logger.warning(
                "lab sleeves: step deadline (%.0f s) reached during the quote prelude: %d of %d quotes fetched; "
                "%d orders deferred, %d sleeves not planned; the next cycle retries",
                deadline_s, len(quotes), len(need), report.deferred, prelude_skipped)
        await _finish()
        return report
    except Exception as exc:  # noqa: BLE001 - never crash the cycle
        logger.error("lab sleeves failed: %s", exc, exc_info=True)
        report.reason = f"failed: {type(exc).__name__}: {exc}"
        return report


def _sessions_between(a: date, b: date, is_trading_day: TradingDayFn) -> Optional[int]:
    """NYSE sessions after ``a`` up to and including ``b`` (0 on the same day)."""
    if b <= a:
        return 0
    n, d = 0, a
    for _ in range(400):
        d = d + timedelta(days=1)
        ok = is_trading_day(d)
        if ok is None:
            return None
        if ok:
            n += 1
        if d >= b:
            return n
    return None
