"""The agent paper test's runner (study A1; ``docs/experiments/a1_agent_picks.md``).

Two arms on the separate agent ledger (``execution/paper_agent_ledger.py``):
``agent/picks`` buys what the AI agent chose from the session's frozen candidate
packet, ``agent/twin`` buys the same candidates by score. The rules are in
``execution/agent_paper_rules.py``; this module is the I/O around them.

One cycle (``AgentPaperStep``, regular hours only, from :data:`START_DATE`):

1. shared exits (pipeline exit signal, or the entry-ATR stop on a live quote),
   both arms, with or without a decision;
2. the session's first cycle writes ``packet.json`` (once);
3. a later cycle that finds a valid ``decision.json`` before the entry cutoff
   freezes ``plan.json`` for BOTH arms before the first order;
4. the agent's sells, then the buys, in rounds that alternate between the arms;
5. from the cutoff on (or after the close), one mark line for both arms, tried
   again by later cycles until both arms have a NAV; one push when the session's
   decision was never planned.

How the arms stay comparable
----------------------------
* One quote answer per symbol per cycle, for sizing, stops and fills
  (``FMPPaperBroker.fill_quote_fn``), and a participation cap counted per arm
  (``cap_per_strategy``).
* A symbol both arms want is checked for both before either order goes out. No
  usable quote, or a refusal by a check that does not depend on the arm's own
  account, skips it in both; if the first order is not filled the second is not
  sent. A limit of one arm's own book (caps, cash, heat, daily loss) skips only
  that arm.
* Each arm has its own ``OrderManager``, risk gate, account, positions and
  start-of-day equity, so one arm's holdings or losses can never block the
  other. They share the order pacer. The arm that goes first alternates by
  session date.
* A held name in EITHER arm without a usable price (no live quote, or its splits
  not checked today) holds the entries of BOTH arms until a later cycle.
* A name either arm held overnight is sold by neither until its splits were checked
  today: the old share count at a post-split price would book a false loss.
* A held name priced below half its entry in either arm is not sold, valued or
  traded around by either arm until a later quote confirms it (``_judge_prices``):
  one bad print must not sell.
* The risk gate's limits are the study's own (:data:`RISK_LIMITS`), not settings.
* No valid decision by the cutoff: no entries in either arm.

Crash safety: quantities come from the frozen plan and every order id uses the
session's fixed timestamp, so a resend after a crash is the same
``client_order_id`` and the broker returns the stored fill.

Files: ``OUTPUT_DIR/agent_paper/<session>/{packet,decision,plan,fills}.json``,
``OUTPUT_DIR/agent_paper/marks.jsonl`` (the last line of a date is its mark),
``unconfirmed_prices.json`` and ``last_run.json``. Paper only.
:func:`run_agent_paper` never raises (CONSTRAINT #6) and, before
:data:`START_DATE`, opens and writes nothing.

``python -m execution.agent_paper status`` prints operations only, never an
arm's value or P&L (no peeking before the study's read). For the same reason the
logs, ``fills.json`` and ``status`` name the check that refused an order, never
its text, which can state an arm's equity or loss.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import re
import time as _time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from execution import agent_paper_rules as rules
from execution import lab_files
from execution.agent_paper_ids import ARMS, PICKS, TWIN
from settings import settings

logger = logging.getLogger(__name__)

#: Fixed by the study (not a setting). Nothing is opened or written before it.
START_DATE = date(2027, 1, 4)
HEALTH_CHECK_SESSIONS = 63
VERDICT_SESSIONS = 252

_ET = ZoneInfo("America/New_York")
ENTRY_CUTOFF, ENTRY_CUTOFF_HALF_DAY = time(15, 45), time(12, 45)
CLOSE, CLOSE_HALF_DAY = time(16, 0), time(13, 0)

#: The study's own risk-gate limits, so changing a main-account setting moves neither
#: arm: open loss 6% and daily loss 2% of the arm, position limit never binding.
MAX_UNPRICED_FRACTION = 0.005
RISK_LIMITS: Dict[str, Any] = {
    "max_portfolio_heat": 0.06, "daily_loss_limit_pct": 0.02, "max_position_size_pct": 1.0,
    "max_unpriced_equity_fraction": MAX_UNPRICED_FRACTION, "enforce_market_hours": True,
}
#: A held name below this fraction of its entry price needs a second sighting, in a
#: cycle at least this much later.
CONFIRM_BELOW_FRAC = 0.5
CONFIRM_AFTER = timedelta(minutes=5)

#: Cash kept free for a buy's own costs, as a fraction of its notional.
COST_BUFFER_FRAC = 0.01
#: The arms' cash must add up to the ledger's cash row within this many dollars.
CASH_TOLERANCE_USD = 1.0
QTY_STEP = 1e-6
_DEADLINE_FRACTION = 0.8
#: How far back a fill missing from its session's ``fills.json`` is looked for.
RECONCILE_DAYS = 10
_FILLED = ("filled", "partially_filled")
_DEFERRED = "deferred"
_SPLITS_WAIT = "splits not checked"
_PRICE_WAIT = "price not confirmed by a second quote"
_SECTOR_KEY = "agent_paper_sector"

MARKS_FILE = "marks.jsonl"
LAST_RUN_FILE = "last_run.json"
UNCONFIRMED_FILE = "unconfirmed_prices.json"
UNUSED_ALERT_FILE = "unused_decision_alert.json"


# ---------------------------------------------------------------------------
# Clock and files
# ---------------------------------------------------------------------------

def root_dir(output_dir: Optional[Path] = None) -> Path:
    return Path(output_dir if output_dir is not None else settings.OUTPUT_DIR) / "agent_paper"


def session_dir(session: date, output_dir: Optional[Path] = None) -> Path:
    return root_dir(output_dir) / session.isoformat()


def arm_order(session: date) -> Tuple[str, str]:
    """Which arm goes first this session (parity of the date)."""
    return (PICKS, TWIN) if session.toordinal() % 2 == 0 else (TWIN, PICKS)


def order_timestamp(session: date) -> datetime:
    """The fixed instant every order id of ``session`` is built from."""
    return datetime.combine(session, time(12, 0), tzinfo=_ET)


def _at(session: date, normal: time, half_day: time) -> datetime:
    from shared.market_hours import nyse_early_close

    # An unknown calendar takes the earlier time (fail closed).
    return datetime.combine(session, normal if nyse_early_close(session) is False else half_day, tzinfo=_ET)


def entry_cutoff(session: date) -> datetime:
    return _at(session, ENTRY_CUTOFF, ENTRY_CUTOFF_HALF_DAY)


def session_close(session: date) -> datetime:
    return _at(session, CLOSE, CLOSE_HALF_DAY)


def _read_dict(path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """``(data, None)``, ``(None, None)`` when absent, ``(None, reason)`` when unreadable."""
    try:
        data = lab_files.read_json(path)
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, RecursionError) as exc:
        return None, f"{path.name} unreadable ({type(exc).__name__})"
    return (data, None) if isinstance(data, dict) else (None, f"{path.name} is not an object")


def read_packet(directory: Path, session: date) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    packet, why = _read_dict(directory / "packet.json")
    if packet is None:
        return None, why
    if not rules.verify_packet(packet):
        return None, "packet.json does not verify"
    if packet.get("session") != session.isoformat():
        return None, "packet.json is for another session"
    return packet, None


def read_decision(directory: Path, session: date,
                  packet: Mapping[str, Any]) -> Tuple[Optional[rules.Decision], Optional[str]]:
    """This session's decision for this packet, re-validated from scratch."""
    record, why = _read_dict(directory / "decision.json")
    if record is None:
        return None, why
    if record.get("session") != session.isoformat():
        return None, "decision is for another session"
    if record.get("packet_hash") != packet.get("packet_hash"):
        return None, "decision is for another packet"
    try:
        text = json.dumps(record.get("decision"), ensure_ascii=False)
    except (TypeError, ValueError, RecursionError):
        return None, "decision is not serialisable"
    verdict = rules.validate_decision(text, dict(packet))
    if isinstance(verdict, rules.Rejection):
        return None, f"decision rejected: {verdict.code}"
    return verdict, None


def mark_gap(mark: Mapping[str, Any]) -> Optional[str]:
    """Why this mark gives no paired return, or None when both arms have a NAV."""
    arms = mark.get("arms") if isinstance(mark.get("arms"), dict) else {}
    navs = [(arms.get(a) or {}).get("nav") for a in ARMS]
    if all(isinstance(n, (int, float)) and math.isfinite(n) and n > 0 for n in navs):
        return None
    names = sorted({s for a in arms.values() for s in (a or {}).get("unpriced") or []})
    if mark.get("cash_problem"):
        return str(mark["cash_problem"])
    return f"no usable price: {', '.join(names)}" if names else "no NAV recorded"


def read_marks(output_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """The mark lines, oldest first; a torn line is skipped."""
    try:
        text = (root_dir(output_dir) / MARKS_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    out = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("date"), str):
            out.append(row)
    return out


def latest_marks(output_dir: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """``{date: mark}``: a session can have several lines, and its last one counts."""
    return {m["date"]: m for m in read_marks(output_dir)}


# ---------------------------------------------------------------------------
# Each arm's own book
# ---------------------------------------------------------------------------

@dataclass
class ArmBook:
    """One arm, from the ledger's per-strategy records only (no quote)."""
    arm: str
    holdings: List[rules.Holding]
    cash: float                 # spendable: excludes dividends not paid yet
    accrued: float
    sold_today: frozenset
    opened_today: int

    @property
    def symbols(self) -> frozenset:
        return frozenset(h.symbol for h in self.holdings)

    def get(self, symbol: str) -> Optional[rules.Holding]:
        return next((h for h in self.holdings if h.symbol == symbol), None)


@dataclass
class Books:
    arms: Dict[str, ArmBook]
    ledger_cash: Optional[float]

    def cash_problem(self) -> Optional[str]:
        """Why the arms' cash cannot be trusted (no entries then), or None."""
        total = sum(b.cash for b in self.arms.values())
        if self.ledger_cash is None or not math.isfinite(total) or not math.isfinite(self.ledger_cash):
            return "the ledger's cash or the arms' seeded cash could not be read"
        if abs(total - self.ledger_cash) > CASH_TOLERANCE_USD:
            # The size is left out: it could be one arm's result.
            return "the arms' cash does not add up to the ledger's cash"
        return None


def read_books(store: Any, now: datetime) -> Books:
    """Both arms' books. Blocking database reads; raises on a database error."""
    from sqlalchemy import func

    from data.paper_account_store import (
        CA_EFFECT_ACCRUED, CA_EFFECT_PAID, CORPORATE_ACTION_DIVIDEND, PaperAccount,
        PaperClosedTrade, PaperCorporateActionEffect, PaperPosition,
    )
    from db_config import session_scope
    from execution.paper_agent_ledger import seeded_arm_cash
    from execution.paper_entry_rules import entry_atr_from_indicators, et_day_bounds_utc
    from shared.market_hours import et_session_date

    start, end = et_day_bounds_utc(now)
    seeded = seeded_arm_cash(store)
    base = float("nan") if seeded is None else seeded   # not a number: cash_problem() says so
    positions = store.open_positions_by_strategy(ARMS)
    entry_ts = store.open_position_entry_ts_by_strategy(ARMS)
    stats = store.closed_trade_stats_by_strategy(ARMS)
    with session_scope(store.Session) as db:
        fees = {str(sid): float(v or 0.0) for sid, v in
                db.query(PaperPosition.strategy_id, func.sum(PaperPosition.entry_fees))
                .filter(PaperPosition.qty != 0, PaperPosition.strategy_id.in_(ARMS))
                .group_by(PaperPosition.strategy_id)}
        income = {(str(sid), str(status)): float(v or 0.0) for sid, status, v in
                  db.query(PaperCorporateActionEffect.strategy_id, PaperCorporateActionEffect.status,
                           func.sum(PaperCorporateActionEffect.amount))
                  .filter(PaperCorporateActionEffect.strategy_id.in_(ARMS),
                          PaperCorporateActionEffect.action_type == CORPORATE_ACTION_DIVIDEND)
                  .group_by(PaperCorporateActionEffect.strategy_id, PaperCorporateActionEffect.status)}
        sold = {(str(sid), str(sym).upper()) for sid, sym in
                db.query(PaperClosedTrade.strategy_id, PaperClosedTrade.symbol)
                .filter(PaperClosedTrade.strategy_id.in_(ARMS),
                        PaperClosedTrade.exit_ts >= start, PaperClosedTrade.exit_ts < end)}
        account = db.query(PaperAccount.cash_balance).filter(PaperAccount.id == 1).first()

    arms = {}
    for arm in ARMS:
        indicators = store.open_position_entry_indicators(arm)
        holdings, cost = [], 0.0
        for row in positions.get(arm, []):
            symbol = row["symbol"]
            info = indicators.get(symbol) or {}
            opened = entry_ts.get((arm, symbol))
            cost += row["qty"] * row["avg_entry_price"]
            holdings.append(rules.Holding(
                symbol=symbol, qty=row["qty"], entry_price=row["avg_entry_price"],
                # A split rescales both of these in the store, so they always agree.
                entry_atr=entry_atr_from_indicators(info),
                sector=info.get(_SECTOR_KEY) if isinstance(info.get(_SECTOR_KEY), str) else None,
                opened_session=et_session_date(opened).isoformat() if opened is not None else "",
            ))
        holdings.sort(key=lambda h: h.symbol)
        realized = float((stats.get(arm) or {}).get("realized_pnl") or 0.0)
        arms[arm] = ArmBook(
            arm=arm, holdings=holdings,
            cash=(base + realized + income.get((arm, CA_EFFECT_PAID), 0.0)
                  - cost - fees.get(arm, 0.0)),
            accrued=income.get((arm, CA_EFFECT_ACCRUED), 0.0),
            sold_today=frozenset(s for a, s in sold if a == arm),
            opened_today=store.count_filled_buys_between(arm, start, end),
        )
    return Books(arms, float(account[0]) if account is not None and account[0] is not None else None)


def account_view(book: ArmBook, prices: Mapping[str, Optional[float]]) -> Tuple[Any, List[Any]]:
    """The risk gate's ``(account, positions)`` for ONE arm. A name with no price
    is carried at cost and flagged, as the paper store does."""
    from execution.broker_base import AccountSnapshot, PositionSnapshot

    positions, unpriced, unpriced_value = [], [], 0.0
    for h in book.holdings:
        price = prices.get(h.symbol)
        mark = h.entry_price if price is None else price
        if price is None:
            unpriced.append(h.symbol)
            unpriced_value += abs(h.qty * mark)
        positions.append(PositionSnapshot(
            symbol=h.symbol, qty=h.qty, avg_entry_price=h.entry_price, market_value=h.qty * mark,
            unrealized_pl=h.qty * (mark - h.entry_price), strategy_id=book.arm,
            mark_is_estimated=price is None))
    account = AccountSnapshot(
        equity=book.cash + book.accrued + sum(p.market_value for p in positions),
        cash=book.cash, buying_power=book.cash, mark_is_estimated=bool(unpriced),
        unpriced_value=unpriced_value, unpriced_symbols=tuple(unpriced))
    return account, positions


# ---------------------------------------------------------------------------
# One quote per symbol per cycle
# ---------------------------------------------------------------------------

class QuoteMemo:
    """The cycle's one raw ``/quote`` answer (or error) per symbol."""

    def __init__(self, fetch: Callable[[str], Any]) -> None:
        self._fetch = fetch
        self._seen: Dict[str, Tuple[bool, Any]] = {}

    def __call__(self, symbol: str) -> Any:
        key = str(symbol).upper()
        if key not in self._seen:
            try:
                self._seen[key] = (True, self._fetch(key))
            except Exception as exc:  # noqa: BLE001 - replayed below, the same for both arms
                self._seen[key] = (False, exc)
        ok, value = self._seen[key]
        if not ok:
            raise value
        return value


def _default_fetch(symbol: str) -> Any:
    from execution import fmp_paper_broker

    return fmp_paper_broker._fetch_fill_quote(symbol)


def quote_time(memo: QuoteMemo, symbol: str) -> Optional[str]:
    """The quote's own time stamp, or None when it has none."""
    from data.market_data import parse_fmp_quote_timestamp

    try:
        stamp, _why = parse_fmp_quote_timestamp(memo(symbol)[0].get("timestamp"))
    except Exception:  # noqa: BLE001 - unknown
        return None
    return None if stamp is None else stamp.isoformat()


def mark_price(memo: QuoteMemo, symbol: str, session: date) -> Optional[float]:
    """The quote's price when it is stamped on this ET session, else None. No age
    limit within the day: a thin name's last trade is its close."""
    from data.market_data import parse_fmp_quote_timestamp
    from shared.market_hours import et_session_date

    try:
        row = memo(symbol)[0]
        price = float(row["price"])
        stamp, _why = parse_fmp_quote_timestamp(row.get("timestamp"))
    except Exception:  # noqa: BLE001 - no usable quote = unpriced
        return None
    if stamp is None or et_session_date(stamp) != session or not (math.isfinite(price) and price > 0):
        return None
    return price


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def buy_qty(usd: float, price: float) -> float:
    """Fractional shares for ``usd``, rounded down to 1e-6."""
    return round(math.floor(usd / price / QTY_STEP + 1e-6) * QTY_STEP, 6)


def signals_by_symbol(*frames: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """``{SYMBOL: Action Signal}``; an exit signal on any row wins."""
    from execution.rule_shadow import signal_exit_reason

    out: Dict[str, Any] = {}
    for rows in frames:
        for row in rows:
            symbol = str(row.get("Symbol") or "").strip().upper()
            if symbol and (symbol not in out or signal_exit_reason(row) is not None):
                out[symbol] = row.get("Action Signal")
    return out


def has_score_and_price(rows: Iterable[Mapping[str, Any]]) -> bool:
    """False when no row has both a price and a score: a data outage, not a day
    without buys."""
    def finite(value: Any) -> Optional[float]:
        try:
            out = float(value)
        except (TypeError, ValueError):
            return None
        return out if math.isfinite(out) else None

    return any(finite(r.get("Score")) is not None and (finite(r.get("Price")) or 0.0) > 0 for r in rows)


def safe_reason(message: Any) -> Optional[str]:
    """A refusal without account figures: the check's name for a gate refusal,
    else the text with every number masked."""
    if message is None:
        return None
    gate = re.match(r"PRE-TRADE GATE \[([^\]]+)\]", str(message))
    return gate.group(1) if gate else re.sub(r"[-+]?\$?\d(?:[\d,.]*\d)?%?", "#", str(message))[:200]


def packet_rows(dashboard: Sequence[Mapping[str, Any]], observe: Sequence[Mapping[str, Any]],
                picks_symbols: Iterable[str]) -> List[Dict[str, Any]]:
    """The packet's rows: the dashboard, plus the observe-only rows of the PICKS
    arm's own holdings with no score (so they are never candidates). No other
    observe-only name is passed on: it could be one the twin holds."""
    known = {str(r.get("Symbol") or "").strip().upper() for r in dashboard}
    wanted = set(picks_symbols) - known
    return [dict(r) for r in dashboard] + [
        {**r, "Score": None} for r in observe
        if str(r.get("Symbol") or "").strip().upper() in wanted]


def interleave(first: Sequence[str], second: Sequence[str]) -> List[str]:
    """Symbols in rounds, first arm then second, each symbol once. A symbol both
    arms want is therefore handled for both at its earlier turn."""
    out: List[str] = []
    for i in range(max(len(first), len(second))):
        for names in (first, second):
            if i < len(names) and names[i] not in out:
                out.append(names[i])
    return out


def build_plan(*, session: date, now: datetime, packet: Dict[str, Any], decision: rules.Decision,
               books: Books, prices: Mapping[str, Optional[float]]) -> Dict[str, Any]:
    """Both arms' frozen sells and buys. A symbol without a usable quote is left
    out of both arms and is not replaced."""
    picks, twin = books.arms[PICKS], books.arms[TWIN]
    sells = [p.symbol for p in decision.sells]
    wanted = {
        PICKS: rules.plan_picks_entries(
            decision, packet, picks.holdings, sold_symbols=picks.sold_today | set(sells),
            already_opened_this_session=picks.opened_today),
        TWIN: rules.plan_twin_entries(
            packet, twin.holdings, sold_symbols=twin.sold_today,
            already_opened_this_session=twin.opened_today),
    }
    atr = {c["symbol"]: c["atr"] for c in packet["candidates"]}
    arms, unpriceable = {}, set()
    for arm, buys in wanted.items():
        arms[arm] = []
        for b in buys:
            price = prices.get(b.symbol)
            qty = buy_qty(b.usd, price) if price is not None else 0.0
            if qty <= 0:
                unpriceable.add(b.symbol)
                continue
            arms[arm].append({"symbol": b.symbol, "qty": qty, "usd": b.usd, "plan_price": price,
                              "sector": b.sector, "entry_atr": atr.get(b.symbol)})
    return {
        "version": 1, "session": session.isoformat(), "frozen_at": now.isoformat(),
        "packet_hash": packet["packet_hash"], "first_arm": arm_order(session)[0],
        "sells": sells, "buys": arms, "unpriceable": sorted(unpriceable),
    }


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

@dataclass
class AgentPaperReport:
    ran: bool = False
    reason: Optional[str] = None
    now: Optional[str] = None
    session: Optional[str] = None
    packet: Optional[str] = None
    entries: Optional[str] = None
    halted: bool = False
    deferred: bool = False
    marked: bool = False
    stop_checks_skipped: List[str] = field(default_factory=list)
    orders: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class _Stop(Exception):
    """No further order this cycle (deadline, abandoned cycle, kill switch)."""


# ---------------------------------------------------------------------------
# One cycle
# ---------------------------------------------------------------------------

class _Cycle:
    def __init__(self, *, broker: Any, output_dir: Optional[Path], now: datetime, session: date,
                 may_persist: Callable[[], bool], macro_dto: Any, pacer: Any,
                 clock: Callable[[], float], t0: float, deadline_s: float,
                 fetch_quote: Optional[Callable[[str], Any]], report: AgentPaperReport) -> None:
        from execution.forward_test_sleeves import sleeve_risk_skip_keeping_missing_macro
        from execution.order_manager import OrderManager
        from execution.paper_agent_ledger import max_order_rate_per_min
        from execution.priority_queue import RateWindowPacer
        from execution.risk_gate import PreTradeRiskGate

        self.broker, self.store = broker, broker.store
        self.output_dir, self.dir = output_dir, session_dir(session, output_dir)
        self.now, self.session, self.first = now, session, arm_order(session)
        self.may_persist, self.macro = may_persist, macro_dto
        self.clock, self.t0, self.deadline_s = clock, t0, deadline_s
        self.report = report
        self.memo = QuoteMemo(fetch_quote or _default_fetch)
        broker.fill_quote_fn = self.memo
        broker.cap_per_strategy = True
        self.prices: Dict[str, Optional[float]] = {}
        self.start_equity: Dict[str, Optional[float]] = {}
        self.cutoff = entry_cutoff(session)
        rate = max_order_rate_per_min()
        self.pacer = pacer if pacer is not None else RateWindowPacer(rate)
        self.skip = sleeve_risk_skip_keeping_missing_macro(macro_dto)
        self.managers = {arm: OrderManager(broker, dry_run=False, risk_skip=self.skip,
                                           risk_gate=PreTradeRiskGate(max_order_rate_per_min=rate,
                                                                      redact_reasons=True, **RISK_LIMITS))
                         for arm in ARMS}
        self.probe_gate = lambda: PreTradeRiskGate(max_order_rate_per_min=rate, side_effects=False,
                                                   redact_reasons=True, **RISK_LIMITS)
        self.checked: Optional[set] = set()     # load_split_checks()
        self.unconfirmed: set = set()           # confirm_prices()

    # -- basics -------------------------------------------------------------

    def wall(self) -> datetime:
        return self.now + timedelta(seconds=max(0.0, self.clock() - self.t0))

    def check_go(self) -> None:
        if not self.may_persist():
            self.report.deferred = True
            raise _Stop("cycle abandoned")
        if self.clock() - self.t0 > self.deadline_s:
            self.report.deferred = True
            raise _Stop("step deadline")

    async def books(self) -> Books:
        return await asyncio.to_thread(read_books, self.store, self.now)

    async def price(self, symbol: str) -> Optional[float]:
        if symbol not in self.prices:
            px = await self.broker.get_live_quote_price(symbol)
            ok = isinstance(px, (int, float)) and math.isfinite(px) and px > 0
            self.prices[symbol] = float(px) if ok else None
        return self.prices[symbol]

    async def price_all(self, symbols: Iterable[str]) -> None:
        for symbol in sorted(set(symbols)):
            self.check_go()
            await self.price(symbol)

    def note(self, arm: str, symbol: str, side: str, status: str, **extra: Any) -> None:
        self.report.orders.append({"arm": arm, "symbol": symbol, "side": side, "status": status, **extra})

    # -- orders -------------------------------------------------------------

    def intent(self, arm: str, symbol: str, side: str, qty: float, context: Dict[str, Any]) -> Any:
        from execution.broker_base import OrderIntent, OrderPriority, OrderSide, OrderType

        intent = OrderIntent(
            strategy_id=arm, symbol=symbol, side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
            qty=qty, order_type=OrderType.MARKET, priority=OrderPriority.NORMAL,
            target_qty=qty if side == "buy" else 0.0, allow_short=False)
        intent.session = "regular"
        intent.decision_context = {"provenance": "agent_paper", "provenance_tag": arm, **context}
        return intent

    def risk_context(self, book: ArmBook, symbol: str) -> Any:
        from execution.risk_gate import RiskContext

        account, positions = account_view(book, self.usable_prices(book))
        price = self.prices.get(symbol)
        return RiskContext(
            macro=self.macro, open_positions=positions, account=account,
            current_prices={symbol: price if price is not None else float("nan")},
            start_of_day_equity=self.start_equity.get(book.arm), timestamp=self.wall(),
            is_premium_sell_strategy=False, paper_session=None)

    async def slots(self, n: int) -> None:
        """Wait for ``n`` order slots, then re-check: the wait can outlast the step.
        A pair takes both slots first, so neither the rate limit nor the deadline
        can fall between its two orders."""
        for _ in range(n):
            await self.pacer.wait_for_slot()
        self.check_go()

    async def send(self, book: ArmBook, intent: Any, **extra: Any) -> bool:
        """Submit one order (its slot already taken); True when (partly) filled.
        Raises :class:`_Stop` on a kill switch or an abandoned cycle."""
        from execution.kill_switch import KillSwitchActiveError

        if not self.may_persist():
            self.report.deferred = True
            raise _Stop("cycle abandoned")
        side = intent.side.value
        try:
            res = await self.managers[book.arm].submit_order_with_idempotency(
                intent, timestamp=order_timestamp(self.session),
                risk_context=self.risk_context(book, intent.symbol))
        except KillSwitchActiveError as exc:
            self.report.halted = True
            self.note(book.arm, intent.symbol, side, "kill_switch")
            raise _Stop("kill switch") from exc
        except Exception as exc:  # noqa: BLE001 - one order never stops the rest
            logger.error("agent paper %s %s %s failed: %s", book.arm, side, intent.symbol, type(exc).__name__)
            self.note(book.arm, intent.symbol, side, "error", error=type(exc).__name__, **extra)
            return False
        status = str(getattr(res.status, "value", res.status)).lower()
        filled = status in _FILLED
        self.note(book.arm, intent.symbol, side, status, client_order_id=intent.client_order_id,
                  qty=intent.qty, filled_qty=res.filled_qty if filled else 0.0,
                  fill_price=res.filled_avg_price if filled else None,
                  error=safe_reason(res.error_message), **extra)
        return filled

    async def sell(self, books: Books, arm: str, holding: rules.Holding, reason: str) -> bool:
        """The only way anything is sold; waits for today's split check and for a
        price below half the entry to be confirmed."""
        book = books.arms[arm]
        wait = self.sale_wait(books, holding.symbol)
        if wait is not None:
            self.note(arm, holding.symbol, "sell", _DEFERRED, qty=holding.qty, why=reason,
                      error=f"deferred: {wait}")
            return False
        context = {"kind": "exit", "close_reason": reason,
                   "exit_context_json": json.dumps({"rule": reason, "session": self.session.isoformat()})}
        await self.slots(1)
        return await self.send(book, self.intent(book.arm, holding.symbol, "sell", holding.qty, context),
                               why=reason)

    # -- steps --------------------------------------------------------------

    async def load_split_checks(self) -> None:
        """Symbols whose splits were checked today; None = the check is switched off."""
        if not getattr(settings, "PAPER_CORPORATE_ACTIONS_ENABLED", True):
            self.checked = None
            return
        try:
            self.checked = await asyncio.to_thread(
                self.store.corporate_action_checked_symbols, self.session.isoformat(), "split")
        except Exception as exc:  # noqa: BLE001 - unknown = not checked
            logger.warning("agent paper: split checks unreadable (%s)", type(exc).__name__)

    def split_unknown(self, h: rules.Holding) -> bool:
        """Held since before today and not checked for splits today: its quote may
        be on another share basis than its quantity, so it is not a price for it."""
        return (self.checked is not None and h.symbol not in self.checked
                and h.opened_session != self.session.isoformat())

    def split_pending(self, books: Books, symbol: str) -> bool:
        """:meth:`split_unknown` in either arm, so a shared name waits in both."""
        return any(self.split_unknown(h) for b in books.arms.values() for h in b.holdings
                   if h.symbol == symbol)

    def sale_wait(self, books: Books, symbol: str) -> Optional[str]:
        """Why neither arm may sell ``symbol`` this cycle, or None."""
        if self.split_pending(books, symbol):
            return f"{_SPLITS_WAIT} today"
        return _PRICE_WAIT if symbol in self.unconfirmed else None

    async def confirm_prices(self, books: Books, prices: Mapping[str, Optional[float]]) -> None:
        self.unconfirmed = await asyncio.to_thread(self._judge_prices, books, prices)

    def _judge_prices(self, books: Books, prices: Mapping[str, Optional[float]]) -> set:
        """The held names whose price is below half the entry (of either arm) and not
        confirmed yet.

        The first sighting is saved. A later cycle confirms it with another such
        price at least :data:`CONFIRM_AFTER` on, unless it is the same print (same
        quote time) again or has no quote time (a fallback price) to tell. A plausible price clears it. No quote, or splits not
        checked, changes nothing. Unreadable state counts as no sighting yet."""
        path = root_dir(self.output_dir) / UNCONFIRMED_FILE
        seen, why = _read_dict(path)
        if why is not None:
            logger.warning("agent paper: %s: every sighting starts again", why)
        entries: Dict[str, float] = {}
        for h in (h for b in books.arms.values() for h in b.holdings):
            entries[h.symbol] = max(h.entry_price, entries.get(h.symbol, 0.0))
        keep: Dict[str, Dict[str, Any]] = {}
        for symbol, entry in entries.items():
            item = (seen or {}).get(symbol)
            try:
                first = datetime.fromisoformat(item["first_seen"])
                waited = self.now - first
            except (KeyError, TypeError, ValueError):
                item, waited = None, timedelta(0)
            price = None if self.split_pending(books, symbol) else prices.get(symbol)
            if price is not None:
                if not price < CONFIRM_BELOW_FRAC * entry:
                    continue
                stamp = quote_time(self.memo, symbol)
                if item is None:
                    item = {"first_seen": self.now.astimezone(timezone.utc).isoformat(), "quote_time": stamp}
                elif (not item.get("confirmed") and waited >= CONFIRM_AFTER
                      and stamp is not None and stamp != item.get("quote_time")):
                    item = {**item, "confirmed": self.now.astimezone(timezone.utc).isoformat()}
            if item is not None:
                keep[symbol] = item
        if (why is not None or keep != (seen or {})) and self.may_persist():
            try:
                lab_files.replace_atomic(path, lab_files.to_json(keep) + "\n")
            except OSError as exc:      # not saved = never confirmed: nothing is sold on it
                logger.error("agent paper: %s not written (%s)", UNCONFIRMED_FILE, type(exc).__name__)
        return {s for s, item in keep.items() if not item.get("confirmed")}

    def usable_prices(self, book: ArmBook) -> Dict[str, Optional[float]]:
        return {h.symbol: None if self.split_unknown(h) or h.symbol in self.unconfirmed
                else self.prices.get(h.symbol) for h in book.holdings}

    async def unpriced_held(self, books: Books) -> List[str]:
        """Names either arm holds that have no usable price this cycle."""
        await self.price_all(s for b in books.arms.values() for s in b.symbols)
        return sorted({s for b in books.arms.values()
                       for s, price in self.usable_prices(b).items() if price is None})

    async def shared_exits(self, signals: Mapping[str, Any]) -> None:
        books = await self.books()
        await self.price_all(s for b in books.arms.values() for s in b.symbols)
        for symbol in sorted({s for b in books.arms.values() for s in b.symbols}):
            for arm in self.first:
                holding = books.arms[arm].get(symbol)
                if holding is None or holding.qty <= 0:
                    continue
                # An unapplied split looks like a crash: no stop until it is ruled out.
                # A name bought today was bought after any split of today.
                wait = self.sale_wait(books, symbol)
                price = None if wait else self.prices.get(symbol)
                ruled_out = self.checked is not None
                reason = rules.shared_exit(holding, signal=signals.get(symbol), price=price,
                                           splits_checked=ruled_out)
                if reason is not None:
                    await self.sell(books, arm, holding, reason)
                    continue
                _hit, why = rules.stop_check(holding, price, splits_checked=ruled_out)
                why = wait or why
                if why is not None:
                    self.report.stop_checks_skipped.append(f"{arm} {symbol}: {why}")

    async def record_start_equity(self) -> None:
        """Each arm's own start-of-day equity for its daily-loss check. The cycle's
        first look at the held names' prices, so they are judged here."""
        from execution import start_of_day_equity as sod

        books = await self.books()

        def _record() -> Dict[str, Optional[float]]:
            out = {}
            for arm, book in books.arms.items():
                folder = root_dir(self.output_dir) / "start_of_day" / arm.split("/")[1]
                if self.may_persist():
                    folder.mkdir(parents=True, exist_ok=True)
                account, positions = account_view(book, self.usable_prices(book))
                out[arm] = sod.for_risk_gate(account, positions, self.now, ledger="agent",
                                             record=self.may_persist(), output_dir=folder,
                                             max_fraction=MAX_UNPRICED_FRACTION)
            return out

        await self.price_all(s for b in books.arms.values() for s in b.symbols)
        await self.confirm_prices(books, self.prices)
        self.start_equity = await asyncio.to_thread(_record)

    async def write_packet(self, dashboard: Sequence[Mapping[str, Any]],
                           observe: Sequence[Mapping[str, Any]]) -> None:
        path = self.dir / "packet.json"
        if path.exists():
            self.report.packet = "exists"
            return
        if not dashboard:
            self.report.packet = "not written: no dashboard rows this cycle"
            return
        if not has_score_and_price(dashboard):
            self.report.packet = "not written: no row has both a price and a score (data outage?)"
            return
        if self.wall() >= self.cutoff:
            self.report.packet = "not written: past the entry cutoff"
            return
        # Built after the day's split checks (PaperCorporateActionsStep runs earlier in the cycle).
        held = (await self.books()).arms[PICKS].holdings
        unknown = [h.symbol for h in held if self.split_unknown(h)]
        rows = packet_rows(dashboard, observe, (h.symbol for h in held))
        # "No regime veto": candidates use the pre-veto action whenever the arms
        # skip the macro check and the macro data was measured this cycle.
        if self.macro is not None and "macro_kill_switch" in self.skip:
            rows = rules.with_pre_macro_actions(rows)
        packet = await asyncio.to_thread(
            rules.build_packet, rows, held,
            session=self.session.isoformat(), generated_at=self.wall().astimezone(timezone.utc).isoformat(),
            split_unknown=unknown)
        self.check_go()
        wrote = await asyncio.to_thread(lab_files.write_once_json, path, packet)
        self.report.packet = "written" if wrote else "exists"

    async def load_or_freeze_plan(self) -> Optional[Dict[str, Any]]:
        """The session's frozen plan, or None (``report.entries`` says why)."""
        path = self.dir / "plan.json"
        packet, why = await asyncio.to_thread(read_packet, self.dir, self.session)
        if packet is None:
            self.report.entries = why or "no packet yet"
            return None
        plan, why = await asyncio.to_thread(_read_dict, path)
        if plan is None and why is None:
            if self.report.packet == "written":
                self.report.entries = "packet written this cycle"
                return None
            if self.wall() >= self.cutoff:
                self.report.entries = "past the entry cutoff without a plan: no entries in either arm"
                return None
            decision, why = await asyncio.to_thread(read_decision, self.dir, self.session, packet)
            if decision is None:
                self.report.entries = why or "no decision yet"
                return None
            books = await self.books()
            problem = books.cash_problem()
            if problem:
                logger.error("agent paper: %s: no entries in either arm", problem)
                self.report.entries = f"blocked: {problem}"
                return None
            wanted = {p.symbol for p in decision.buys} | {b.symbol for b in rules.plan_twin_entries(
                packet, books.arms[TWIN].holdings, sold_symbols=books.arms[TWIN].sold_today,
                already_opened_this_session=books.arms[TWIN].opened_today)}
            waiting = sorted(wanted & self.unconfirmed)
            if waiting:
                # The plan is frozen for the session: a bad print must not drop a buy
                # from one arm for good. Entries are held this cycle anyway.
                self.report.entries = f"plan waits: {', '.join(waiting)}: {_PRICE_WAIT}"
                return None
            await self.price_all(wanted)
            fresh = build_plan(session=self.session, now=self.wall(), packet=packet, decision=decision,
                               books=books, prices=self.prices)
            self.check_go()
            await asyncio.to_thread(lab_files.write_once_json, path, fresh)
            plan, why = await asyncio.to_thread(_read_dict, path)  # the file is the plan
        if plan is None:
            self.report.entries = f"blocked: {why or 'plan.json missing'}"
            return None
        if plan.get("session") != self.session.isoformat() or plan.get("packet_hash") != packet["packet_hash"]:
            self.report.entries = "blocked: plan.json does not match this session's packet"
            return None
        self.report.entries = "planned"
        return plan

    async def agent_sells(self, plan: Mapping[str, Any]) -> None:
        for symbol in plan["sells"]:
            books = await self.books()
            holding = books.arms[PICKS].get(symbol)
            if holding is not None and holding.qty > 0:
                await self.price(symbol)
                await self.sell(books, PICKS, holding, "agent_sell")

    def _filled_already(self, arm: str, row: Mapping[str, Any]) -> bool:
        from execution.order_manager import make_client_order_id

        coid = make_client_order_id(arm, row["symbol"], "buy", row["qty"],
                                    timestamp=order_timestamp(self.session))
        return self.store.get_filled_order(coid) is not None

    def _own_limit(self, book: ArmBook, row: Mapping[str, Any], price: float) -> Optional[str]:
        """The arm's own book says no: caps on what it REALLY holds now, or cash."""
        _ok, skipped = rules.apply_caps(
            [rules.PlannedBuy(row["symbol"], row["usd"], row["sector"])], book.holdings,
            already_opened_this_session=book.opened_today)
        if skipped:
            return skipped[0][1]
        need = row["qty"] * price * (1.0 + COST_BUFFER_FRAC)
        return None if math.isfinite(book.cash) and need <= book.cash else "arm_cash"

    async def buys(self, plan: Mapping[str, Any], signals: Mapping[str, Any]) -> None:
        from execution.risk_gate import ACCOUNT_LEVEL_CHECKS
        from execution.rule_shadow import signal_exit_reason

        held_back: Optional[List[str]] = None
        by_arm = {arm: {r["symbol"]: r for r in plan["buys"][arm]} for arm in ARMS}
        for symbol in interleave(*(list(by_arm[a]) for a in self.first)):
            # Checked once per symbol, never between the two arms of a pair.
            self.check_go()
            if self.wall() >= self.cutoff:
                self.report.entries = "planned; stopped at the entry cutoff"
                return
            todo = [a for a in self.first if symbol in by_arm[a]
                    and not await asyncio.to_thread(self._filled_already, a, by_arm[a][symbol])]
            if not todo:
                continue
            if held_back is None:
                held_back = await self.unpriced_held(await self.books())
            if held_back:
                # One arm's account could not be valued: neither enters, retried next cycle.
                why = f"no usable price for {', '.join(held_back)}"
                self.report.entries = f"held for both arms this cycle: {why}"
                for arm in todo:
                    self.note(arm, symbol, "buy", "skipped", error=f"held, both arms: {why}")
                continue
            if signal_exit_reason({"Action Signal": signals.get(symbol)}) is not None:
                for arm in todo:
                    self.note(arm, symbol, "buy", "skipped", error="both arms: the signal is now an exit")
                continue
            price = await self.price(symbol)
            if price is None:
                for arm in todo:
                    self.note(arm, symbol, "buy", "skipped", error="no live quote")
                continue
            books = await self.books()
            problem = books.cash_problem()
            if problem:
                logger.error("agent paper: %s: no further entries", problem)
                self.report.entries = f"blocked: {problem}"
                return
            await self.price_all(s for a in todo for s in books.arms[a].symbols)

            ready, shared_block = [], None
            for arm in todo:
                row, book = by_arm[arm][symbol], books.arms[arm]
                limit = self._own_limit(book, row, price)
                if limit is not None:
                    self.note(arm, symbol, "buy", "skipped", error=limit)
                    continue
                context = {
                    "kind": "entry",
                    "decision_rationale": f"study A1, {arm}, packet {plan['packet_hash'][:12]}",
                    "key_indicators_json": json.dumps({
                        "atr_at_entry": row["entry_atr"], _SECTOR_KEY: row["sector"],
                        "packet_hash": plan["packet_hash"], "plan_price": row["plan_price"]}),
                }
                intent = self.intent(arm, symbol, "buy", row["qty"], context)
                ok, results = await asyncio.to_thread(
                    self.probe_gate().run_all, intent, self.risk_context(book, symbol), skip=self.skip)
                if not ok:
                    failed = next(r for r in results if not r.passed)
                    if failed.check_name in ACCOUNT_LEVEL_CHECKS:
                        self.note(arm, symbol, "buy", "skipped", error=failed.check_name)
                        continue
                    shared_block = failed.check_name
                    break
                ready.append((book, intent))
            if shared_block is not None:
                for arm in todo:
                    self.note(arm, symbol, "buy", "skipped", error=f"shared gate, both arms: {shared_block}")
                continue
            if ready:
                await self.slots(len(ready))
            for i, (book, intent) in enumerate(ready):
                if not await self.send(book, intent):
                    for other, _ in ready[i + 1:]:
                        self.note(other.arm, symbol, "buy", "skipped", error="the other arm's order was not filled")
                    break

    async def alert_unused_decision(self) -> None:
        """Past the cutoff: one push per session when its valid decision was never
        planned, so neither arm acted on it. Not while the kill switch is on. Never raises."""
        from execution.kill_switch import GlobalKillSwitch

        def _alert() -> None:
            if (self.dir / "plan.json").exists():
                return
            packet, _why = read_packet(self.dir, self.session)
            decision = read_decision(self.dir, self.session, packet)[0] if packet else None
            if decision is None or GlobalKillSwitch().is_active() or not self.may_persist():
                return
            if not lab_files.write_once_json(self.dir / UNUSED_ALERT_FILE, {"at": self.wall().isoformat()}):
                return
            from alerting import notify

            notify("Agent paper test: decision not used",
                   f"The decision for {self.session.isoformat()} was never planned before the entry "
                   "cutoff; neither arm entered this session.", priority="high")

        try:
            await asyncio.to_thread(_alert)
        except Exception as exc:  # noqa: BLE001 - an alert never stops the mark
            logger.warning("agent paper: unused-decision alert failed (%s)", type(exc).__name__)

    async def mark(self) -> None:
        """One line for both arms. A name with no quote of today, not checked for
        splits today or with an unconfirmed price is listed and makes that arm's NAV
        null; cash that does not add up makes both null. A later cycle tries again,
        with its own quotes, until both arms have a NAV; that mark is never replaced,
        and a new null line is added only when the reason changed."""
        path = root_dir(self.output_dir) / MARKS_FILE
        day = self.session.isoformat()
        last = (await asyncio.to_thread(latest_marks, self.output_dir)).get(day)
        if last is not None and mark_gap(last) is None:
            return
        books = await self.books()
        prices = {}
        for symbol in sorted({s for b in books.arms.values() for s in b.symbols}):
            self.check_go()
            prices[symbol] = await asyncio.to_thread(mark_price, self.memo, symbol, self.session)
        await self.confirm_prices(books, prices)
        problem = books.cash_problem()
        arms = {}
        for arm, book in books.arms.items():
            split_unknown = [h.symbol for h in book.holdings if self.split_unknown(h)]
            unpriced = [h.symbol for h in book.holdings
                        if prices[h.symbol] is None or h.symbol in split_unknown
                        or h.symbol in self.unconfirmed]
            nav = None if unpriced or problem else (
                book.cash + book.accrued + sum(h.qty * prices[h.symbol] for h in book.holdings))
            arms[arm] = {"nav": nav, "cash": book.cash if math.isfinite(book.cash) else None,
                         "accrued_dividends": book.accrued, "n_positions": len(book.holdings),
                         "unpriced": unpriced, "splits_not_checked": split_unknown,
                         "price_not_confirmed": sorted(self.unconfirmed & book.symbols)}
        self.check_go()
        line = {"date": day, "marked_at": self.wall().astimezone(timezone.utc).isoformat(),
                "arms": arms, "cash_problem": problem}
        if last is not None and mark_gap(line) == mark_gap(last):
            return

        def _append() -> None:
            # A torn last line (a crash mid-append) must not swallow this one.
            if path.exists() and path.stat().st_size and not path.read_bytes().endswith(b"\n"):
                with path.open("a", encoding="utf-8") as fh:
                    fh.write("\n")
            lab_files.append_line(path, line)

        await asyncio.to_thread(_append)
        self.report.marked = True

    def write_fills(self) -> None:
        """Merge this cycle's order results into ``fills.json`` (a log: the ledger is
        the record), plus any fill the ledger has and a log lacks (the process was
        killed after the fill), each in its own session's file."""
        if not self.may_persist():
            return
        at = self.now.astimezone(timezone.utc).isoformat()
        self._merge_fills(self.session, [{**o, "at": at} for o in self.report.orders])
        try:
            recent = self._ledger_fills()
        except Exception as exc:  # noqa: BLE001 - the next cycle looks again
            logger.warning("agent paper: fills not reconciled from the ledger (%s)", type(exc).__name__)
            return
        for session, fills in recent.items():
            existing, _why = _read_dict(session_dir(session, self.output_dir) / "fills.json")
            logged = {o.get("client_order_id") for o in (existing or {}).get("orders", [])
                      if isinstance(o, dict) and o.get("status") in _FILLED}
            self._merge_fills(session, [o for o in fills if o["client_order_id"] not in logged])

    def _ledger_fills(self) -> Dict[date, List[Dict[str, Any]]]:
        """Both arms' recent filled orders, by ET session."""
        from data.paper_account_store import PaperOrder
        from db_config import session_scope
        from execution.paper_entry_rules import et_day_bounds_utc
        from shared.market_hours import et_session_date

        since, _end = et_day_bounds_utc(self.now - timedelta(days=RECONCILE_DAYS))
        out: Dict[date, List[Dict[str, Any]]] = {}
        with session_scope(self.store.Session) as db:
            for o in (db.query(PaperOrder)
                      .filter(PaperOrder.strategy_id.in_(ARMS), PaperOrder.timestamp >= since)
                      .order_by(PaperOrder.timestamp)):
                status = str(o.status).lower()
                if status in _FILLED:
                    out.setdefault(et_session_date(o.timestamp), []).append({
                        "arm": o.strategy_id, "symbol": o.symbol, "side": str(o.side).lower(), "status": status,
                        "client_order_id": o.client_order_id, "qty": o.qty, "filled_qty": o.filled_qty,
                        "fill_price": o.filled_avg_price, "error": None, "source": "ledger",
                        "at": o.timestamp.replace(tzinfo=timezone.utc).isoformat()})
        return out

    def _merge_fills(self, session: date, orders: Sequence[Mapping[str, Any]]) -> None:
        if not orders:
            return
        path = session_dir(session, self.output_dir) / "fills.json"
        existing, _why = _read_dict(path)

        def key(o: Mapping[str, Any]) -> str:
            # A buy is one order all session; a part-filled sell is followed by a smaller one.
            qty = o.get("qty") if o.get("side") == "sell" else ""
            return f"{o.get('arm')}|{o.get('symbol')}|{o.get('side')}|{qty}"

        merged = {key(o): o for o in (existing or {}).get("orders", []) if isinstance(o, dict)}
        for o in orders:
            if o.get("side") == "sell":
                # The quantity can change while a sell waits (the split is applied).
                merged = {k: m for k, m in merged.items()
                          if not (m.get("status") == _DEFERRED
                                  and (m.get("arm"), m.get("symbol")) == (o.get("arm"), o.get("symbol")))}
            merged[key(o)] = dict(o)
        lab_files.replace_atomic(path, lab_files.to_json(
            {"session": session.isoformat(), "orders": list(merged.values())}) + "\n")


async def run_agent_paper(
    *,
    dashboard_rows: Sequence[Mapping[str, Any]] = (),
    observe_rows: Sequence[Mapping[str, Any]] = (),
    output_dir: Optional[Path] = None,
    now: Optional[datetime] = None,
    market_open: Optional[Callable[[datetime], bool]] = None,
    may_persist: Optional[Callable[[], bool]] = None,
    macro_dto: Any = None,
    broker: Any = None,
    quote_book: Any = None,
    pacer: Any = None,
    clock: Callable[[], float] = _time.monotonic,
    deadline_s: Optional[float] = None,
    fetch_quote: Optional[Callable[[str], Any]] = None,
) -> AgentPaperReport:
    """One cycle of the agent paper test. ``dashboard_rows`` are the cycle's
    dashboard rows (candidates and exit signals), ``observe_rows`` the
    observe-only rows of held names (exit signals only). Never raises."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    report = AgentPaperReport(now=now.astimezone(timezone.utc).isoformat())
    t0 = clock()
    opened: Any = None

    def _go() -> bool:
        return may_persist is None or bool(may_persist())

    try:
        from execution import paper_agent_ledger as ledger
        from shared.market_hours import et_session_date, is_nyse_trading_day

        session = et_session_date(now)
        report.session = session.isoformat()
        if session < START_DATE:
            report.reason = f"before the study's start ({START_DATE})"
            return report
        if not ledger.ledger_enabled():
            report.reason = "AGENT_PAPER_ENABLED is off (exits stop too)"
            return report
        if getattr(settings, "ADVISORY_ONLY", True):
            report.reason = "ADVISORY_ONLY: paper order submission is quarantined"
            return report
        from execution.broker_selection import resolve_broker_backend

        if resolve_broker_backend() is None:
            report.reason = "going live: the automated paper path places no orders"
            return report
        if not _go():
            report.reason = "synthetic, abandoned or dry-run cycle"
            return report
        if is_nyse_trading_day(session) is not True:
            report.reason = "not a trading session (or the calendar is unavailable)"
            return report
        from execution import extended_quotes as eq

        hours = await asyncio.to_thread(eq.paper_session_or_regular, now, market_open, label="agent paper")
        after_close = hours != "regular" and now >= session_close(session)
        if hours != "regular" and not after_close:
            report.reason = f"not the regular session ({hours or 'closed'})"
            return report

        if broker is None:
            url, why = ledger.agent_ledger_url()
            if url is None or (after_close and not ledger.database_exists(url)):
                report.reason = why or "the agent ledger does not exist yet"
                return report
            broker = opened = await asyncio.to_thread(lambda: ledger.open_agent_broker(quote_book=quote_book))
        if broker is None:
            report.reason = "the agent ledger is unavailable (nothing placed)"
            return report
        if getattr(broker.store, "ledger", None) != ledger.LEDGER:
            report.reason = "refused: the broker is not on the agent ledger"
            return report
        if deadline_s is None:
            deadline_s = _DEADLINE_FRACTION * float(settings.PIPELINE_STEP_TIMEOUT_SECONDS or 1800)

        cycle = _Cycle(broker=broker, output_dir=output_dir, now=now, session=session, may_persist=_go,
                       macro_dto=macro_dto, pacer=pacer, clock=clock, t0=t0, deadline_s=deadline_s,
                       fetch_quote=fetch_quote, report=report)
        signals = signals_by_symbol(dashboard_rows, observe_rows)
        try:
            await cycle.load_split_checks()
            if not after_close:
                from execution.kill_switch import GlobalKillSwitch

                halted = report.halted = await asyncio.to_thread(GlobalKillSwitch().is_active)
                await cycle.record_start_equity()
                if not halted:
                    await cycle.shared_exits(signals)
                await cycle.write_packet(dashboard_rows, observe_rows)
                if halted:
                    report.entries = "kill switch active: no orders in either arm"
                else:
                    plan = await cycle.load_or_freeze_plan()
                    if plan is not None:
                        await cycle.agent_sells(plan)
                        await cycle.buys(plan, signals)
            if after_close or cycle.wall() >= cycle.cutoff:
                await cycle.alert_unused_decision()
                await cycle.mark()
        except _Stop as stop:
            report.reason = f"stopped: {stop}"
        finally:
            await asyncio.to_thread(cycle.write_fills)
        report.ran = True
        if _go():
            await asyncio.to_thread(
                lab_files.replace_atomic, root_dir(output_dir) / LAST_RUN_FILE,
                lab_files.to_json(report.to_dict()) + "\n")
    except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
        logger.exception("agent paper: cycle failed")
        report.reason = f"failed: {type(exc).__name__}"
    finally:
        if opened is not None:
            try:
                await asyncio.to_thread(opened.store.release)
            except Exception as exc:  # noqa: BLE001
                logger.debug("agent paper: release failed: %s", exc)
    logger.info("agent paper: %s", summary_line(report))
    return report


def summary_line(report: AgentPaperReport) -> str:
    """Counts only: no value or P&L of either arm."""
    filled = sum(1 for o in report.orders if o["status"] in _FILLED)
    return (f"session {report.session} ran={report.ran} packet={report.packet} entries={report.entries} "
            f"orders={len(report.orders)} filled={filled} marked={report.marked}"
            + (f" ({report.reason})" if report.reason else ""))


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

def _ledger_activity(store: Any) -> Dict[str, Dict[str, Any]]:
    """Per arm: filled buys and sells, closed and open positions, and costs charged.
    No price, value or P&L."""
    from sqlalchemy import func

    from data.paper_account_store import PaperClosedTrade, PaperOrder, PaperPosition
    from db_config import session_scope

    out = {}
    with session_scope(store.Session) as db:
        for arm in ARMS:
            counts = {str(side).lower(): int(n) for side, n in
                      db.query(PaperOrder.side, func.count(PaperOrder.client_order_id))
                      .filter(PaperOrder.strategy_id == arm,
                              func.lower(PaperOrder.status).in_(_FILLED))
                      .group_by(PaperOrder.side)}
            # Gross minus net P&L of a closed long = its entry and exit costs
            # (the row's own ``commission`` is the exit leg only).
            closed = db.query(func.sum(
                (PaperClosedTrade.exit_price - PaperClosedTrade.entry_price) * PaperClosedTrade.qty
                - PaperClosedTrade.realized_pnl)).filter(PaperClosedTrade.strategy_id == arm).scalar()
            open_fees = db.query(func.sum(PaperPosition.entry_fees)).filter(
                PaperPosition.strategy_id == arm, PaperPosition.qty != 0).scalar()
            n_closed = db.query(func.count(PaperClosedTrade.trade_id)).filter(
                PaperClosedTrade.strategy_id == arm).scalar()
            n_open = db.query(func.count(PaperPosition.symbol)).filter(
                PaperPosition.strategy_id == arm, PaperPosition.qty != 0).scalar()
            out[arm] = {"buys": counts.get("buy", 0), "sells": counts.get("sell", 0),
                        "closed": int(n_closed), "open": int(n_open),
                        "costs_usd": float(closed or 0.0) + float(open_fees or 0.0)}
    return out


def _not_filled(order: Mapping[str, Any], session_over: bool) -> str:
    why = order.get("error") or order.get("status")
    if order.get("status") == _DEFERRED and order.get("why") == "agent_sell" and session_over:
        # An agent's sell is for its session only.
        why = f"expired: {_PRICE_WAIT if _PRICE_WAIT in str(why) else f'{_SPLITS_WAIT} that session'}"
    return f"{order.get('arm')} {order.get('side')} {order.get('symbol')}: {why}"


def status(output_dir: Optional[Path] = None, *, today: Optional[date] = None,
           now: Optional[datetime] = None) -> Dict[str, Any]:
    """What happened, never how either arm is doing. Read-only."""
    from execution import paper_agent_ledger as ledger
    from shared.market_hours import et_session_date, is_nyse_trading_day

    now = now or datetime.now(timezone.utc)
    today = today or et_session_date(now)
    marks = latest_marks(output_dir)
    out: Dict[str, Any] = {
        "start": START_DATE.isoformat(), "enabled": ledger.ledger_enabled(), "started": today >= START_DATE,
        "sessions": [], "missed_decisions": [], "missed_marks": [],
        # A valid decision that was never planned: neither arm acted on it.
        "decisions_not_used": [],
        # Only a session where both arms have a NAV gives a paired return.
        "marked_sessions": sum(1 for m in marks.values() if mark_gap(m) is None),
        "null_marks": [{"date": d, "reason": mark_gap(m)} for d, m in sorted(marks.items())
                       if mark_gap(m) is not None],
        "health_check_at": HEALTH_CHECK_SESSIONS, "verdict_at": VERDICT_SESSIONS,
        "activity": None, "last_run": None, "calendar_unknown": 0,
    }
    day = START_DATE
    while day <= today:
        trading = is_nyse_trading_day(day)
        if trading is None:
            out["calendar_unknown"] += 1
        elif trading:
            directory, iso = session_dir(day, output_dir), day.isoformat()
            packet, packet_why = read_packet(directory, day)
            record, _why = _read_dict(directory / "decision.json")
            decision, why = read_decision(directory, day, packet) if packet else (None, packet_why)
            failures = []
            for path in sorted(directory.glob("attempt_*.json")) if directory.is_dir() else []:
                attempt, bad = _read_dict(path)
                failures.append(str((attempt or {}).get("code") or bad))
            fills, _why = _read_dict(directory / "fills.json")
            orders = [o for o in (fills or {}).get("orders", []) if isinstance(o, dict)]
            planned = (directory / "plan.json").exists()
            if decision is not None and not planned and (day < today or now >= entry_cutoff(day)):
                out["decisions_not_used"].append(iso)
            out["sessions"].append({
                "date": iso, "packet": packet is not None, "decision": decision is not None,
                "decision_problem": why, "model": (record or {}).get("model"),
                "model_source": (record or {}).get("model_source"),
                "agent_buys": len(decision.buys) if decision else None,
                "agent_sells": len(decision.sells) if decision else None,
                "failed_attempts": failures, "planned": planned,
                "fills": {a: sum(1 for o in orders if o.get("arm") == a
                                 and o.get("status") in _FILLED) for a in ARMS},
                "not_filled": [_not_filled(o, day < today) for o in orders if o.get("status") not in _FILLED],
                "marked": iso in marks and mark_gap(marks[iso]) is None,
            })
            if day < today:
                if decision is None:
                    out["missed_decisions"].append(iso)
                if iso not in marks:
                    out["missed_marks"].append(iso)
        day += timedelta(days=1)
    last, _why = _read_dict(root_dir(output_dir) / LAST_RUN_FILE)
    if last:
        out["last_run"] = {k: last.get(k) for k in
                           ("now", "session", "reason", "packet", "entries", "halted", "stop_checks_skipped")}
    if out["started"]:
        store = ledger.open_agent_store(readonly=True)
        if store is not None:
            try:
                out["activity"] = _ledger_activity(store)
            except Exception as exc:  # noqa: BLE001 - an unreadable ledger is reported, not hidden
                out["activity_error"] = f"unreadable ({type(exc).__name__})"
            finally:
                store.release()
    return out


def format_status(s: Mapping[str, Any]) -> str:
    lines = [f"Agent paper test (study A1): starts {s['start']}, enabled={s['enabled']}"]
    if not s["started"]:
        return lines[0] + "\nNot started: no packets, orders or files yet."
    lines.append(f"Sessions with a NAV for both arms: {s['marked_sessions']}; marked without one: "
                 f"{len(s['null_marks'])} (health check at {s['health_check_at']}, "
                 f"verdict at {s['verdict_at']}; no arm's value or P&L is shown before the read)")
    for row in s["sessions"][-20:]:
        fills = ", ".join(f"{a.split('/')[1]} {n}" for a, n in row["fills"].items())
        text = (f"  {row['date']}  packet={'yes' if row['packet'] else 'NO'}  "
                f"decision={'yes' if row['decision'] else 'NO'}")
        if row["decision"]:
            text += f" ({row['agent_buys']} buys, {row['agent_sells']} sells, {row['model']} [{row['model_source']}])"
        elif row["decision_problem"]:
            text += f" ({row['decision_problem']})"
        text += f"  fills: {fills}  marked={'yes' if row['marked'] else 'no'}"
        if row["failed_attempts"]:
            text += f"  failed attempts: {', '.join(row['failed_attempts'])}"
        lines.append(text)
        lines += [f"      not filled: {n}" for n in row["not_filled"]]
    if s["activity"]:
        for arm, a in s["activity"].items():
            lines.append(f"{arm}: {a['buys']} buys, {a['sells']} sells filled, costs ${a['costs_usd']:,.2f}")
    else:
        lines.append(f"Ledger: {s.get('activity_error') or 'not created or not readable'}")
    lines.append(f"Sessions without a valid decision: {', '.join(s['missed_decisions']) or 'none'}")
    lines.append(f"Sessions with a decision that was never used: {', '.join(s['decisions_not_used']) or 'none'}")
    lines.append(f"Sessions without a mark: {', '.join(s['missed_marks']) or 'none'}")
    for m in s["null_marks"]:
        lines.append(f"No NAV on {m['date']}: {m['reason']}")
    if s["calendar_unknown"]:
        lines.append(f"Calendar unavailable for {s['calendar_unknown']} day(s): not counted")
    if s["last_run"]:
        r = s["last_run"]
        lines.append(f"Last cycle {r['now']}: packet {r['packet']}; entries {r['entries']}"
                     + (f"; {r['reason']}" if r["reason"] else "") + ("; KILL SWITCH" if r["halted"] else ""))
        lines += [f"  stop not checked: {n}" for n in r["stop_checks_skipped"] or []]
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Agent paper test (study A1): operations status.")
    ap.add_argument("command", choices=["status"])
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    report = status()
    print(json.dumps(report, indent=2, default=str) if args.json else format_status(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
