"""Runner of the options recorder and no-cash shadow book (study O1).

Each call: save one SPY chain snapshot per session (10:00 ET to the close),
capture SPY's unadjusted close after 16:30 ET, settle, exit and enter the shadow
trades, fill in the P&L of exited ones, and record what was missed. Rules: ``execution/options_shadow_rules.py``. Store:
``data/options_snapshot_store.py``.

No broker, no order, no cash, no account: nothing here reaches the paper
ledgers, ``transactions_store``, Kelly or main_pipeline's risk context.

``may_persist`` is re-checked before every write. :func:`run_options_shadow`
never raises (CONSTRAINT #6). Blocking: the pipeline step calls it in a thread.
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from data.options_snapshot_store import (
    FINAL_COLUMNS, OUTCOME_REJECTED, PHASE_SNAPSHOT, RECORDER, STATUS_EXITED, STATUS_OPEN, OptionsSnapshotStore,
)
from execution import options_shadow_rules as rules
from settings import settings
from shared.market_hours import et_session_date, is_nyse_trading_day, nyse_early_close

logger = logging.getLogger(__name__)

SOURCE = "yfinance"
CLOSE_SOURCE = "yfinance_history_unadjusted"
_ET = ZoneInfo("America/New_York")
RECORD_FROM = (10, 0)  # ET
#: Yahoo's daily bar lags; 16:30 ET leaves the official close time to post.
CLOSE_CAPTURE_FROM = (16, 30)
MAX_QUOTE_AGE_S = 20 * 60
#: Trades are decided only on a snapshot this fresh, so a later cycle never
#: fills at the morning's prices after seeing what happened since.
MAX_DECISION_LAG_S = 20 * 60
MIN_REQUEST_GAP_S = 1.0
FETCH_BUDGET_S = 60.0
EXPIRY_HORIZON_DAYS = 60
STRIKE_BAND = (0.75, 1.15)
_DIVIDEND_ROWS = 12
RATE_SOURCE = "fmp_treasury_month1"
#: Oldest usable short rate, in calendar days before the session (a long
#: weekend, or a few days without FMP).
MAX_RATE_AGE_DAYS = 7

#: ``(ex_date, cash per share)``; None = listed without a usable amount.
Dividends = List[Tuple[date, Optional[float]]]


class _Aborted(Exception):
    """A write is no longer allowed, or the step asked to stop."""


def _positive(value: Any) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) and out > 0 else None


def _non_negative(value: Any) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) and out >= 0 else None


def _session_close_hm(day: date) -> Optional[Tuple[int, int]]:
    early = nyse_early_close(day)
    if early is None:
        return None
    return (13, 0) if early else (16, 0)


def _in_recording_window(now: datetime) -> bool:
    day = et_session_date(now)
    close = _session_close_hm(day)
    if is_nyse_trading_day(day) is not True or close is None:
        return False
    et = now.astimezone(_ET)
    return RECORD_FROM <= (et.hour, et.minute) < close


def fetch_spy_dividends() -> Optional[Dividends]:
    """SPY's raw cash dividends from FMP, or None when unavailable. An empty
    answer is unavailable too: SPY pays quarterly. A row without a usable amount,
    or two different amounts for one ex-date, is kept as None: the trade waits for
    it instead of closing without the dividend. The parse mirrors
    ``execution.paper_corporate_actions.parse_dividends`` (raw ``dividend``,
    never ``adjDividend``), copied because that module imports the paper store."""
    try:
        from data import fmp_client

        payload = fmp_client.dividends(rules.UNDERLYING, limit=_DIVIDEND_ROWS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("options shadow: SPY dividends unavailable: %s", type(exc).__name__)
        return None
    if not isinstance(payload, list):
        return None
    out: Dict[date, Optional[float]] = {}
    for row in payload:
        if not isinstance(row, dict):
            continue
        amount = _positive(row.get("dividend"))
        try:
            ex = date.fromisoformat(str(row.get("date"))[:10])
        except ValueError:
            continue
        out[ex] = amount if ex not in out or out[ex] == amount else None
    return sorted(out.items(), key=lambda row: row[0]) or None


def fetch_short_rate(session: date) -> Optional[Tuple[date, float]]:
    """``(rate_date, annual fraction)``: the newest 1-month Treasury par yield
    dated before ``session`` (so already published), from FMP's
    ``/treasury-rates`` (``FMP_TIMEOUT_SECONDS`` per request), or None."""
    try:
        from data import fmp_client

        payload = fmp_client.treasury_rates(
            (session - timedelta(days=MAX_RATE_AGE_DAYS)).isoformat(),
            (session - timedelta(days=1)).isoformat())
    except Exception as exc:  # noqa: BLE001
        logger.warning("options shadow: short rate unavailable: %s", type(exc).__name__)
        return None
    rows: Dict[date, float] = {}
    for row in payload if isinstance(payload, list) else ():
        try:
            day, percent = date.fromisoformat(str(row["date"])[:10]), float(row["month1"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(percent) and timedelta(0) < session - day <= timedelta(days=MAX_RATE_AGE_DAYS):
            rows[day] = percent / 100.0
    return max(rows.items()) if rows else None


def fetch_raw_close(day: date) -> Optional[float]:
    from data.market_data import YFinanceProvider

    return YFinanceProvider().get_raw_daily_close(rules.UNDERLYING, day)


class _Pacer:
    """At most one request per second, within a total budget."""

    def __init__(self, monotonic: Callable[[], float], sleep: Callable[[float], None],
                 stop: Optional[threading.Event]) -> None:
        self._now, self._sleep, self._stop = monotonic, sleep, stop
        self._start = monotonic()
        self._last: Optional[float] = None

    def take(self) -> bool:
        """Wait for the next slot; False when the budget is spent or stopped."""
        if self._stop is not None and self._stop.is_set():
            raise _Aborted()
        now = self._now()
        wait = 0.0 if self._last is None else max(0.0, self._last + MIN_REQUEST_GAP_S - now)
        if now + wait - self._start >= FETCH_BUDGET_S:
            return False
        if wait:
            self._sleep(wait)
        self._last = self._now()
        return True


def _is_rate_limit(exc: BaseException) -> bool:
    return "ratelimit" in type(exc).__name__.lower().replace("_", "")


def _quote_rows(frame: Any, expiry: date, right: str, low: float, high: float,
                held: set) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if frame is None or len(frame) == 0:
        return rows
    for record in frame.to_dict("records"):
        strike = _positive(record.get("strike"))
        if strike is None or not (low <= strike <= high or (expiry, strike) in held):
            continue
        traded = record.get("lastTradeDate")
        traded = traded.to_pydatetime() if hasattr(traded, "to_pydatetime") else None
        if traded is not None and traded != traded:  # NaT
            traded = None
        rows.append({
            "expiry": expiry, "strike": strike, "right": right,
            "bid": _non_negative(record.get("bid")), "ask": _non_negative(record.get("ask")),
            "last": _positive(record.get("lastPrice")), "last_trade_at": traded,
            "iv": _positive(record.get("impliedVolatility")),
            "volume": _non_negative(record.get("volume")),
            "open_interest": _non_negative(record.get("openInterest")),
        })
    return rows


def _fetch_snapshot(now: datetime, chain_provider: Any, quote_fn: Optional[Callable],
                    held_trades: List[Dict[str, Any]], pacer: _Pacer,
                    ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], Optional[str]]:
    """``(header, quotes, None)`` or ``(None, [], reason)`` (nothing to store;
    retried next cycle)."""
    today = et_session_date(now)
    held_expiries = {t["expiry"] for t in held_trades if t["expiry"] >= today}
    held = {(t["expiry"], float(k)) for t in held_trades
            for k in (t["short_strike"], t["long_strike"]) if k is not None}
    session = chain_provider.open_chain(rules.UNDERLYING)
    if not pacer.take():
        return None, [], "fetch_budget_spent"
    listed: Dict[date, str] = {}
    for text in session.expirations():
        listed[date.fromisoformat(str(text)[:10])] = str(text)
    wanted = {d for d in listed if 0 <= (d - today).days <= EXPIRY_HORIZON_DAYS
              and (d.weekday() == 4 or rules.is_monthly_expiry(d))} | held_expiries
    if not wanted:
        return None, [], "no_expiries_listed"
    # Held first, then the monthlies an arm can enter, other monthlies, weeklies:
    # what the budget cuts matters least.
    ordered = sorted(wanted, key=lambda d: (
        d not in held_expiries, not rules.is_monthly_expiry(d),
        not rules.PUT_DTE[0] <= (d - today).days <= rules.PUT_DTE[1], d))

    header: Optional[Dict[str, Any]] = None
    quotes: List[Dict[str, Any]] = []
    missing: List[date] = []
    for expiry in ordered:
        if expiry not in listed or not pacer.take():
            missing.append(expiry)
            continue
        try:
            chain = session.chain(listed[expiry])
            calls, puts, underlying = chain.calls, chain.puts, chain.underlying
        except Exception as exc:  # noqa: BLE001
            if _is_rate_limit(exc):
                return None, [], "rate_limited"
            logger.warning("options shadow: chain %s unavailable: %s", expiry, type(exc).__name__)
            missing.append(expiry)
            continue
        if puts is None or not underlying:
            missing.append(expiry)
            continue
        if header is None:
            price = _positive(underlying.get("regularMarketPrice"))
            stamp = _positive(underlying.get("regularMarketTime"))
            if price is None or stamp is None:
                return None, [], "no_underlying_quote"
            quoted_at = datetime.fromtimestamp(stamp, tz=timezone.utc)
            if (now - quoted_at).total_seconds() > MAX_QUOTE_AGE_S or et_session_date(quoted_at) != today:
                return None, [], "stale_underlying_quote"
            if quote_fn is not None:
                bid, ask = quote_fn(rules.UNDERLYING)
            else:
                bid, ask = underlying.get("bid"), underlying.get("ask")
            problem = rules.underlying_quote_problem(price, bid, ask)
            if problem is not None:
                logger.warning("options shadow: SPY quote rejected (%s): price=%r bid=%r ask=%r marketState=%r",
                               problem, price, bid, ask, underlying.get("marketState"))
                return None, [], problem
            header = {
                "underlying": rules.UNDERLYING, "session_date": today, "fetched_at": now,
                "underlying_price": price, "underlying_bid": _positive(bid),
                "underlying_ask": _positive(ask), "underlying_quote_at": quoted_at, "source": SOURCE,
            }
        low, high = (round(header["underlying_price"] * f, 6) for f in STRIKE_BAND)
        rows = (_quote_rows(puts, expiry, "P", low, high, held)
                + _quote_rows(calls, expiry, "C", low, high, held))
        if not rows:
            missing.append(expiry)
        quotes.extend(rows)
    if header is None or not quotes:
        return None, [], "no_expiry_returned"
    problem = rules.snapshot_problem({**header, "quotes": quotes}, today, held_expiries)
    if problem is not None:
        return None, [], problem
    header["status"] = "partial" if missing else "ok"
    header["missing_expiries"] = json.dumps(sorted(d.isoformat() for d in missing))
    return header, quotes, None


def run_options_shadow(
    *, may_persist: Callable[[], bool], now: Optional[datetime] = None,
    chain_provider: Any = None, quote_fn: Optional[Callable[[str], Tuple[Any, Any]]] = None,
    dividends_fn: Optional[Callable[[], Optional[Dividends]]] = None,
    close_fn: Optional[Callable[[date], Optional[float]]] = None,
    rate_fn: Optional[Callable[[date], Optional[Tuple[date, float]]]] = None,
    store: Optional[OptionsSnapshotStore] = None, stop: Optional[threading.Event] = None,
    monotonic: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """One cycle. Returns a report; never raises.

    ``chain_provider`` has ``open_chain(symbol)``; ``quote_fn(symbol)`` gives
    ``(bid, ask)`` and overrides the chain payload's underlying bid/ask;
    ``dividends_fn()`` gives ``[(ex_date, cash or None)]`` or None;
    ``close_fn(day)`` gives that session's unadjusted close or None;
    ``rate_fn(session)`` gives ``(rate_date, annual rate)`` or None."""
    report: Dict[str, Any] = {"ran": False, "reason": None, "snapshot": None, "closes": [],
                              "settled": [], "exited": [], "entered": [], "skipped": [],
                              "finalized": [], "pending": [], "missed": []}
    try:
        if not getattr(settings, "OPTIONS_SHADOW_ENABLED", True):
            report["reason"] = "OPTIONS_SHADOW_ENABLED is off"
            return report
        _run(report, may_persist, now or datetime.now(timezone.utc), chain_provider, quote_fn,
             dividends_fn or fetch_spy_dividends, close_fn or fetch_raw_close,
             rate_fn or fetch_short_rate, store, stop, monotonic, sleep)
    except _Aborted:
        report["reason"] = "stopped_or_write_not_allowed"
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6
        logger.warning("options shadow failed: %s: %s", type(exc).__name__, exc)
        report["reason"] = f"error:{type(exc).__name__}"
    return report


def _run(report: Dict[str, Any], may_persist: Callable[[], bool], now: datetime, chain_provider: Any,
         quote_fn: Optional[Callable], dividends_fn: Callable, close_fn: Callable, rate_fn: Callable,
         store: Optional[OptionsSnapshotStore], stop: Optional[threading.Event],
         monotonic: Callable[[], float], sleep: Callable[[float], None]) -> None:
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    def check() -> None:
        if (stop is not None and stop.is_set()) or not may_persist():
            raise _Aborted()

    check()
    store = store or OptionsSnapshotStore()
    report["ran"] = True
    today = et_session_date(now)

    snapshot = store.get_snapshot(rules.UNDERLYING, today)
    if _in_recording_window(now) and (snapshot is None or _is_fresh(snapshot, now)):
        # Before the snapshot, so a stored snapshot without a rate means the
        # rate really was unavailable.
        _capture_rate(store, check, now, today, rate_fn)
        if snapshot is None:
            snapshot = _record_snapshot(report, store, check, now, today, chain_provider, quote_fn,
                                        _Pacer(monotonic, sleep, stop))
    _capture_closes(report, store, check, now, today, close_fn)
    _settle(report, store, check, today)
    if snapshot is not None and _in_recording_window(now) and _is_fresh(snapshot, now):
        _decide(report, store, check, today, snapshot)
    _finalize(report, store, check, dividends_fn)
    _record_missed(report, store, check, now, today)


def _is_fresh(snapshot: Dict[str, Any], now: datetime) -> bool:
    return (now - snapshot["fetched_at"]).total_seconds() <= MAX_DECISION_LAG_S


def _capture_rate(store: OptionsSnapshotStore, check: Callable[[], None], now: datetime, today: date,
                  rate_fn: Callable) -> None:
    if store.has_rate(today):
        return
    try:
        found = rate_fn(today)
    except Exception as exc:  # noqa: BLE001
        logger.warning("options shadow: short rate unavailable: %s", type(exc).__name__)
        found = None
    if found is not None:
        check()
        store.write_rate(today, found[0], found[1], now, RATE_SOURCE)


def _record_snapshot(report: Dict[str, Any], store: OptionsSnapshotStore, check: Callable[[], None],
                     now: datetime, today: date, chain_provider: Any, quote_fn: Optional[Callable],
                     pacer: _Pacer) -> Optional[Dict[str, Any]]:
    """Today's stored snapshot, or None with the reason reported and saved
    (retried next cycle). A failure here never blocks closes or settlement."""
    try:
        if chain_provider is None:
            from data.market_data import get_options_provider

            chain_provider = get_options_provider()
        header, quotes, reason = _fetch_snapshot(
            now, chain_provider, quote_fn, store.trades(STATUS_OPEN), pacer)
    except _Aborted:
        raise
    except Exception as exc:  # noqa: BLE001
        header, quotes, reason = None, [], (
            "rate_limited" if _is_rate_limit(exc) else f"error:{type(exc).__name__}")
    check()
    if header is None:
        logger.warning("options shadow: no snapshot stored for %s: %s", today, reason)
        report["snapshot"] = reason
        store.note_rejected_snapshot(today, str(reason))
        return None
    store.write_snapshot(header, quotes)
    report["snapshot"] = header["status"]
    return store.get_snapshot(rules.UNDERLYING, today)


def _capture_closes(report: Dict[str, Any], store: OptionsSnapshotStore, check: Callable[[], None],
                    now: datetime, today: date, close_fn: Callable) -> None:
    """Today's close after 16:30 ET, and any missed expiry close."""
    wanted = {t["expiry"] for t in store.trades(STATUS_OPEN) if t["expiry"] < today}
    et = now.astimezone(_ET)
    if is_nyse_trading_day(today) is True and (et.hour, et.minute) >= CLOSE_CAPTURE_FROM:
        wanted.add(today)
    for day in sorted(wanted):
        if store.get_close(rules.UNDERLYING, day) is not None:
            continue
        detail = "no bar returned (no session, or yfinance hid an error)"
        try:
            close = _positive(close_fn(day))
        except Exception as exc:  # noqa: BLE001
            close, detail = None, type(exc).__name__
        if close is None:
            logger.warning("options shadow: close of finished session %s unavailable: %s", day, detail)
            continue
        check()
        store.write_close(rules.UNDERLYING, day, close, now, CLOSE_SOURCE)
        report["closes"].append(day.isoformat())


def _exit_only(fields: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in fields.items() if k not in FINAL_COLUMNS}


def _settle(report: Dict[str, Any], store: OptionsSnapshotStore, check: Callable[[], None],
            today: date) -> None:
    """Exit expired trades at the expiry session's close, never a guess."""
    for trade in store.trades(STATUS_OPEN):
        if trade["expiry"] > today:
            continue
        close = store.get_close(rules.UNDERLYING, trade["expiry"])
        if close is not None:
            check()
            if store.record_exit(trade["id"], _exit_only(rules.settle(trade, close, []))):
                report["settled"].append(trade["arm"])
        elif trade["expiry"] < today:
            check()
            store.set_pending(trade["id"], "settlement_pending")
            report["pending"].append(f"{trade['arm']}:settlement_pending")


def _decide(report: Dict[str, Any], store: OptionsSnapshotStore, check: Callable[[], None],
            today: date, snapshot: Dict[str, Any]) -> None:
    """Exits, then entries, on a fresh snapshot during the session."""
    for trade in store.trades(STATUS_OPEN):
        if (trade["arm"] != rules.ARM_SPREAD or trade["entry_session"] >= today
                or trade["expiry"] < today or store.has_run(today, trade["arm"], "exit")):
            continue
        outcome = rules.spread_exit(trade, snapshot, today)
        check()
        if isinstance(outcome, rules.Reason):
            store.record_decision(today, trade["arm"], "exit", "not_priced", outcome.reason)
            report["skipped"].append(f"{trade['arm']}:{outcome.reason}")
        elif outcome is None:
            store.record_decision(today, trade["arm"], "exit", "hold")
        else:  # the exit is saved now; dividends and P&L follow in _finalize
            fields = _exit_only(outcome([]))
            if store.record_decision(today, trade["arm"], "exit", "exited", fields["exit_reason"],
                                     close_id=trade["id"], fields=fields):
                report["exited"].append(trade["arm"])

    if today < rules.START_DATE:
        return
    rate = store.rate_for(today, MAX_RATE_AGE_DAYS)
    for arm, pick_fn in ((rules.ARM_PUT, rules.pick_put), (rules.ARM_SPREAD, rules.pick_spread)):
        if store.has_run(today, arm, "entry") or any(t["arm"] == arm for t in store.trades(STATUS_OPEN)):
            continue
        if rate is None:  # no delta without a rate; retried while the snapshot is fresh
            logger.warning("options shadow: %s entry waits: no short rate", arm)
            report["skipped"].append(f"{arm}:no_short_rate")
            continue
        pick = pick_fn(snapshot, today, rate[1])
        row = pick if isinstance(pick, rules.Reason) else rules.build_trade(pick, snapshot, today)
        check()
        if isinstance(row, rules.Reason):
            store.record_decision(today, arm, "entry", "no_trade", row.reason)
            report["skipped"].append(f"{arm}:{row.reason}")
        elif store.record_decision(today, arm, "entry", "opened",
                                   trade={**row, "short_rate_date": rate[0], "short_rate": rate[1]}):
            report["entered"].append(arm)


def final_fields(trade: Dict[str, Any], dividends: List[Tuple[date, float]]) -> Optional[Dict[str, Any]]:
    """Dividends, financing and P&L of an exited trade, from its stored exit."""
    fields = rules._close_fields(
        trade, trade["exit_session"], trade["exit_reason"], trade["exit_debit"], trade["exit_fees"],
        trade["control_exit_price"], dividends)
    financing = rules.financing_charge(
        trade["control_shares"], trade["control_entry_price"], trade["short_rate"],
        (trade["exit_session"] - trade["entry_session"]).days)
    if financing is None:
        return None
    raw = fields["option_pnl"] - fields["control_pnl"]
    base = rules.capital_base(trade)
    return {**{k: v for k, v in fields.items() if k in FINAL_COLUMNS}, "financing": financing,
            "d_raw_pct": 100.0 * raw / base, "d_pct": 100.0 * (raw + financing) / base}


def _finalize(report: Dict[str, Any], store: OptionsSnapshotStore, check: Callable[[], None],
              dividends_fn: Callable) -> None:
    """Close exited trades once every dividend of their window is known."""
    waiting = store.trades(STATUS_EXITED)
    if not waiting:
        return
    try:
        rows = dividends_fn()
    except Exception as exc:  # noqa: BLE001
        logger.warning("options shadow: dividends unavailable: %s", type(exc).__name__)
        rows = None
    for trade in waiting:
        fields = None
        if rows is None:
            reason: Optional[str] = "dividends_unavailable"
        else:
            paid, reason = rules.dividends_in_window(rows, trade["entry_session"], trade["exit_session"])
            if paid is not None:
                fields = final_fields(trade, paid)
                reason = "financing_unavailable"
        check()
        if fields is None:
            store.set_pending(trade["id"], str(reason))
            report["pending"].append(f"{trade['arm']}:{reason}")
        elif store.finalize_trade(trade["id"], fields):
            report["finalized"].append(trade["arm"])


def _occupied(trade: Dict[str, Any], day: date) -> bool:
    """The trade kept its arm from entering on ``day``. An early exit frees the
    arm the same session; a settlement happens after the close."""
    if not trade["entry_session"] < day <= trade["expiry"]:
        return False
    left = trade["exit_session"]
    return left is None or left > day or trade["exit_reason"] == "expiry_settlement"


def _record_missed(report: Dict[str, Any], store: OptionsSnapshotStore, check: Callable[[], None],
                   now: datetime, today: date) -> None:
    """Give every session since the first recorded one an outcome: the snapshot
    once its window is over, an arm's due decision once it can no longer be made
    on time (a crash after the snapshot, no snapshot, no rate)."""
    runs = {(r["session_date"], r["arm"], r["phase"]): r for r in store.runs()}
    snapshots = set(store.snapshot_sessions(rules.UNDERLYING))
    known = snapshots | {key[0] for key in runs}
    if not known:
        return
    trades = store.trades()

    def missed(day: date, arm: str, phase: str, reason: str) -> None:
        check()
        if store.record_missed(day, arm, phase, reason):
            logger.warning("options shadow: %s %s missed on %s: %s", arm, phase, day, reason)
            report["missed"].append(f"{day.isoformat()}:{arm}:{phase}:{reason}")

    first = min(known)
    for day in (first + timedelta(days=i) for i in range((today - first).days + 1)):
        if is_nyse_trading_day(day) is not True:
            continue
        over = day < today or _window_over(now, day)
        if day not in snapshots:
            if not over:
                continue
            row = runs.get((day, RECORDER, PHASE_SNAPSHOT))
            if row is None:
                missed(day, RECORDER, PHASE_SNAPSHOT, "no_cycle_in_window")
            elif row["outcome"] == OUTCOME_REJECTED:
                missed(day, RECORDER, PHASE_SNAPSHOT, row["reason"])
            reason = "no_snapshot"
        else:
            if not over:
                current = store.get_snapshot(rules.UNDERLYING, day)
                if current is None or _is_fresh(current, now):
                    continue
            reason = "not_decided_in_time"
        for trade in trades:
            if (trade["arm"] == rules.ARM_SPREAD and trade["entry_session"] < day <= trade["expiry"]
                    and (trade["exit_session"] is None or trade["exit_session"] >= day)
                    and (day, trade["arm"], "exit") not in runs):
                missed(day, trade["arm"], "exit", reason)
        if day < rules.START_DATE:
            continue
        for arm in rules.ARMS:
            mine = [t for t in trades if t["arm"] == arm]
            if (day, arm, "entry") in runs or any(_occupied(t, day) for t in mine):
                continue
            if any(t["status"] == STATUS_OPEN and t["expiry"] < day for t in mine):
                missed(day, arm, "entry", "awaiting_settlement")
            elif day in snapshots and store.rate_for(day, MAX_RATE_AGE_DAYS) is None:
                missed(day, arm, "entry", "no_short_rate")
            else:
                missed(day, arm, "entry", reason)


def _window_over(now: datetime, day: date) -> bool:
    close = _session_close_hm(day)
    et = now.astimezone(_ET)
    return close is not None and et.date() == day and (et.hour, et.minute) >= close
