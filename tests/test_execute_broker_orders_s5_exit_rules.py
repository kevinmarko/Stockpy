"""Rule study S5's adoption keys on main_pipeline's live paper exits:
``PAPER_PIPELINE_TRAILING_STOP_ENABLED`` (arm B) and
``PAPER_PIPELINE_TIME_STOP_SESSIONS`` (arm C) in
``main_orchestrator._execute_broker_orders`` (study automation D2 S5 PR 3,
``.claude/study_automation_d2_s5_implementation_plan.md`` section 5.3).

Pinned here:
* keys off (the default): orders are byte-identical to today's, and the exit
  state is never read or written;
* trailing on: the mark starts at the entry price, ratchets with the fill
  price after each cycle's exit check (cycle t's level uses the mark through
  t - 1), closes ``stop_trailing`` after the ATR stop; extended sessions send
  a LIMIT at the bid with the old-quote fallback;
* time stop on: closes ``time_stop`` on the first cycle on or after the due
  date; a guard-failing or missing price waits (counted); never the old quote;
* positions held before the flip start at their entry price;
* unreadable state: no new trailing or time stops, the signal exits and the
  ATR stop still run;
* a synthetic / abandoned cycle (``may_persist`` False), a dry run or no
  gate writes nothing;
* the stop re-entry cooldown covers ``stop_trailing``, not ``time_stop``;
* the Robinhood queue and the advisory path never read either key.

Offline: tests/test_execute_broker_orders.py's MockBroker; the paper store is
the root conftest's per-test temp DB (real ``exit_state`` reads and writes).
"""
from __future__ import annotations

import ast
import asyncio
import json
import pathlib
from datetime import datetime, timedelta, timezone
from typing import Any, Dict
from unittest.mock import MagicMock

import pytest

from tests._repo_walk import iter_repo_files

import main_orchestrator
from execution.broker_base import OrderSide, OrderType, PositionSnapshot
from tests.test_execute_broker_orders import MockBroker, _FakeKillSwitch, _PassThroughRiskGate, _make_ts_store

TRAIL = "PAPER_PIPELINE_TRAILING_STOP_ENABLED"
TIME = "PAPER_PIPELINE_TIME_STOP_SESSIONS"
PID = main_orchestrator.PIPELINE_STRATEGY_ID
_REPO = pathlib.Path(__file__).resolve().parent.parent

# 2026-10-05 is a Monday (an NYSE session). 15:00 UTC = 11:00 ET (regular);
# 12:00 UTC = 08:00 ET (pre-market).
RTH = datetime(2026, 10, 5, 15, 0, tzinfo=timezone.utc)
PRE = datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)
#: An entry 40 NYSE sessions before 2026-10-05 (its 20-session due date is long past).
OLD_ENTRY = datetime(2026, 8, 6, 15, 0)
#: An entry 5 sessions before (not due at 20).
RECENT_ENTRY = datetime(2026, 9, 28, 15, 0)


def _pos(sym: str, qty: float, avg: float = 100.0) -> PositionSnapshot:
    return PositionSnapshot(symbol=sym, qty=qty, avg_entry_price=avg, market_value=qty * avg,
                            unrealized_pl=0.0, strategy_id=PID)


def _install(monkeypatch, *, broker: MockBroker, now: datetime, session: str = "regular") -> MagicMock:
    import execution.fmp_paper_broker as fmp_mod
    import execution.order_manager as om_mod
    import execution.risk_gate as risk_mod
    import shared.market_hours as mh
    import transactions_store as ts_mod

    s = main_orchestrator.settings
    for k, v in {"ADVISORY_ONLY": False, "PAPER_TRADING": True, "BROKER_BACKEND": "fmp_paper",
                 "PAPER_EXT_LIMIT_BUFFER_BPS": 10.0, "PAPER_PIPELINE_PROBE_WEIGHT": 0.0,
                 "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY": 0, "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR": 0,
                 "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS": 0, "PAPER_PIPELINE_MAX_RUNUP_20D": 0.0,
                 "PAPER_PIPELINE_ATR_STOP_MULTIPLE": 2.5, "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS": 0,
                 "ENTRY_DECISION_LOG_ENABLED": False, "PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED": True}.items():
        monkeypatch.setattr(s, k, v, raising=False)
    monkeypatch.setattr(fmp_mod, "FMPPaperBroker", lambda *a, **k: broker)
    monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: session == "regular")
    monkeypatch.setattr(mh, "paper_session", lambda now, regular_open=None: session)
    monkeypatch.setattr(ts_mod, "TransactionsStore", lambda *a, **k: _make_ts_store())
    monkeypatch.setattr(risk_mod, "PreTradeRiskGate", lambda *a, **k: _PassThroughRiskGate())
    monkeypatch.setattr(om_mod, "GlobalKillSwitch", lambda *a, **k: _FakeKillSwitch(active=False))

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr(main_orchestrator, "datetime", _Frozen)
    tel = MagicMock()
    monkeypatch.setattr(main_orchestrator, "telemetry", tel)
    return tel


def _keys(monkeypatch, trailing=None, sessions=None) -> None:
    if trailing is not None:
        monkeypatch.setattr(main_orchestrator.settings, TRAIL, trailing, raising=False)
    if sessions is not None:
        monkeypatch.setattr(main_orchestrator.settings, TIME, sessions, raising=False)


def _hold_in_db(sym: str, qty: float, avg: float = 100.0, entry_ts=OLD_ENTRY) -> None:
    """The paper ledger's own row for a MockBroker position (exit_state reads
    the entry time from it)."""
    from data.paper_account_store import PaperAccountStore, PaperPosition
    from db_config import session_scope

    st = PaperAccountStore()
    with session_scope(st.Session) as s:
        s.query(PaperPosition).filter_by(symbol=sym, strategy_id=PID).delete()
        s.add(PaperPosition(symbol=sym, strategy_id=PID, qty=qty, avg_entry_price=avg, entry_ts=entry_ts))
    st.release()


def _state() -> Dict[str, Any]:
    from data.paper_account_store import PaperAccountStore

    st = PaperAccountStore(readonly=True)
    try:
        return {s: v["state"] for s, v in st.exit_state(PID).items()}
    finally:
        st.release()


def _run(df, *, session="regular", book=None, may_persist=lambda: True, **kw):
    asyncio.run(main_orchestrator._execute_broker_orders(
        df, dry_run=kw.pop("dry_run", False), paper_session=session, quote_book=book,
        may_persist=may_persist, **kw))


def _df(rows):
    import pandas as pd

    return pd.DataFrame(rows)


def _row(sym, sig="HOLD", px=100.0, atr=2.0, **kw):
    return {"Symbol": sym, "Action Signal": sig, "Kelly Target": 0.0, "Price": px, "ATR": atr, **kw}


def _fields(intents):
    return [(i.strategy_id, i.symbol, i.side, i.qty, i.target_qty, i.order_type, i.priority, i.limit_price,
             i.time_in_force, i.dry_run, i.client_order_id, i.session,
             bool(getattr(i, "ext_old_quote_exit", False)),
             json.dumps(i.decision_context, sort_keys=True, default=str))
            for i in intents]


def _reason(intent):
    return (intent.decision_context or {}).get("close_reason")


def _ctx(intent):
    return json.loads((intent.decision_context or {}).get("exit_context_json") or "{}")


# -- keys off: today's orders, nothing read or written ---------------------------------


def _mixed_regular(monkeypatch, **keys):
    """Every regular-session exit kind at once, plus a BUY: a HOLD above
    entry (a mark raise if a key were on), the ATR stop (entry 100 - 2.5 x 2 =
    95 > 94), a signal exit, and a HOLD below a stored 130 mark (a trailing
    stop if the key were on) that is 40 sessions old (a time stop too)."""
    broker = MockBroker(positions=[_pos("AAA", 10), _pos("BBB", 5), _pos("CCC", 3), _pos("DDD", 4)],
                        equity=100_000.0)
    _install(monkeypatch, broker=broker, now=RTH)
    for sym, qty in (("AAA", 10), ("BBB", 5), ("CCC", 3), ("DDD", 4)):
        _hold_in_db(sym, qty)
    from data.paper_account_store import PaperAccountStore

    st = PaperAccountStore()
    st.seed_exit_state(PID, [{"symbol": "DDD", "entry_ts": OLD_ENTRY, "high_water_price": 130.0}])
    st.release()
    _keys(monkeypatch, **keys)
    _run(_df([_row("AAA", px=120.0), _row("BBB", px=94.0), _row("CCC", "SELL", px=101.0), _row("DDD", px=99.0),
              _row("EEE", "BUY", px=50.0, **{"Kelly Target": 0.05})]))
    return broker.submitted


def test_both_keys_default_off():
    from settings import Settings

    assert Settings.model_fields[TRAIL].default is False
    assert Settings.model_fields[TIME].default == 0
    for k in (TRAIL, TIME):
        assert "PAPER ONLY" in (Settings.model_fields[k].description or "")


def test_keys_off_orders_are_todays(monkeypatch):
    with monkeypatch.context() as m:
        default = _fields(_mixed_regular(m))
    off = _mixed_regular(monkeypatch, trailing=False, sessions=0)
    assert _fields(off) == default
    # Today's rules, spelled out: the ATR stop, the signal exit, the BUY; no
    # trailing or time stop on DDD although its stored mark and age would fire both.
    got = {i.symbol: (i.side, i.qty, _reason(i)) for i in off}
    assert got == {"BBB": (OrderSide.SELL, 5.0, "stop_atr"), "CCC": (OrderSide.SELL, 3.0, "signal_sell"),
                   "EEE": (OrderSide.BUY, pytest.approx(100.0), None)}
    assert all(i.order_type is OrderType.MARKET and i.session == "regular" for i in off)


def test_keys_off_never_reads_or_writes_the_exit_state(monkeypatch):
    calls = []
    monkeypatch.setattr(main_orchestrator, "_read_exit_state", lambda sid: calls.append(("read", sid)) or {})
    monkeypatch.setattr(main_orchestrator, "_write_exit_state", lambda *a: calls.append(("write",)) or {})
    _mixed_regular(monkeypatch, trailing=False, sessions=0)
    assert calls == []
    assert _state()["DDD"]["high_water_price"] == 130.0 and _state()["AAA"] is None  # untouched


def _mixed_pre(monkeypatch, **keys):
    """The same in the pre-market session, priced off the shared book."""
    from tests.test_execute_broker_orders_extended import _book, _payload

    broker = MockBroker(positions=[_pos("AAA", 10), _pos("BBB", 5), _pos("DDD", 4)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE, session="pre")
    for sym, qty in (("AAA", 10), ("BBB", 5), ("DDD", 4)):
        _hold_in_db(sym, qty)
    _keys(monkeypatch, **keys)
    book = _book({"AAA": _payload(120.0, 120.05, PRE), "BBB": _payload(94.0, 94.05, PRE),
                  "DDD": _payload(99.0, 99.05, PRE)}, PRE)
    _run(_df([_row("AAA", px=110.0), _row("BBB", px=99.0), _row("DDD", px=99.0)]), session="pre", book=book)
    return broker.submitted


def test_keys_off_extended_orders_are_todays(monkeypatch):
    with monkeypatch.context() as m:
        default = _fields(_mixed_pre(m))
    off = _mixed_pre(monkeypatch, trailing=False, sessions=0)
    assert _fields(off) == default
    (sell,) = off
    assert (sell.symbol, _reason(sell), sell.order_type, sell.session) == ("BBB", "stop_atr", OType(), "pre")
    assert sell.ext_old_quote_exit is True and sell.limit_price == pytest.approx(94.0 * (1 - 50 / 1e4))


def OType():  # noqa: N802 -- a readable alias in the tuple above
    return OrderType.LIMIT


# -- the trailing stop -----------------------------------------------------------------


def _trail_cycle(monkeypatch, px, *, sym="AAA", atr=2.0, now=RTH, sig="HOLD", positions=None, **kw):
    broker = MockBroker(positions=positions or [_pos(sym, 10)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=now)
    _keys(monkeypatch, trailing=True)
    _run(_df([_row(sym, sig, px=px, atr=atr)]), **kw)
    return broker.submitted


def test_trailing_mark_ratchets_and_the_stop_uses_the_previous_cycles_mark(monkeypatch):
    _hold_in_db("AAA", 10)  # held before the flip: no state yet
    # Cycle 1 at 110: seeded at the entry price 100 (level 95), then raised to 110.
    assert _trail_cycle(monkeypatch, 110.0) == []
    assert _state()["AAA"]["high_water_price"] == 110.0
    # Cycle 2 at 120: level 110 - 5 = 105 (the mark through cycle 1), no stop; raised to 120.
    assert _trail_cycle(monkeypatch, 120.0) == []
    assert _state()["AAA"]["high_water_price"] == 120.0
    # Cycle 3 at 114.9: level 120 - 5 = 115, so the trailing stop (the ATR stop is at 95).
    (sell,) = _trail_cycle(monkeypatch, 114.9)
    assert (sell.symbol, sell.side, sell.qty, _reason(sell)) == ("AAA", OrderSide.SELL, 10.0, "stop_trailing")
    assert sell.order_type is OrderType.MARKET and sell.priority.name == "URGENT"
    c = _ctx(sell)
    assert (c["high_water"], c["stop_level"], c["atr_multiple"], c["entry_price"]) == (120.0, 115.0, 2.5, 100.0)
    assert c["exit_trigger"] == "trailing_stop" and c["atr_source"] == "dashboard"
    assert _state()["AAA"]["high_water_price"] == 120.0  # a closing position's mark is not raised


def test_a_new_high_never_changes_its_own_cycles_decision(monkeypatch):
    _hold_in_db("AAA", 10)
    assert _trail_cycle(monkeypatch, 110.0) == []
    # 104.9 <= 110 - 5: stops on the mark through the previous cycle.
    assert [_reason(i) for i in _trail_cycle(monkeypatch, 104.9)] == ["stop_trailing"]


def test_the_atr_stop_wins_when_both_fire(monkeypatch):
    _hold_in_db("AAA", 10)
    _trail_cycle(monkeypatch, 130.0)  # mark 130: trailing level 125
    (sell,) = _trail_cycle(monkeypatch, 94.0)  # also at or below the fixed 95
    assert _reason(sell) == "stop_atr"


def test_trailing_needs_the_atr_multiple(monkeypatch):
    _hold_in_db("AAA", 10)
    _trail_cycle(monkeypatch, 130.0)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 0.0, raising=False)
    broker = MockBroker(positions=[_pos("AAA", 10)], equity=100_000.0)
    tel = _install(monkeypatch, broker=broker, now=RTH)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 0.0, raising=False)
    _keys(monkeypatch, trailing=True)
    _run(_df([_row("AAA", px=110.0)]))
    assert broker.submitted == []  # no distance, no trailing stop
    assert "has no distance" in str(tel.warning.call_args_list)


def test_a_signal_exit_wins_over_the_trailing_stop(monkeypatch):
    _hold_in_db("AAA", 10)
    _trail_cycle(monkeypatch, 130.0)
    (sell,) = _trail_cycle(monkeypatch, 110.0, sig="RISK REDUCE")
    assert _reason(sell) == "signal_risk_reduce"


def test_trailing_uses_the_entry_snapshot_atr_first(monkeypatch):
    _hold_in_db("AAA", 10)
    monkeypatch.setattr("data.paper_account_store.PaperAccountStore.open_position_entry_indicators",
                        lambda self, sid: {"AAA": {"atr_at_entry": 1.0}})
    _trail_cycle(monkeypatch, 120.0)
    # Entry ATR 1 -> level 120 - 2.5 = 117.5; the row's ATR 9 would put it at 97.5.
    (sell,) = _trail_cycle(monkeypatch, 117.0, atr=9.0)
    assert _reason(sell) == "stop_trailing" and _ctx(sell)["atr_source"] == "entry_snapshot"


def test_extended_trailing_stop_is_a_limit_at_the_bid_with_the_old_quote(monkeypatch):
    from tests.test_execute_broker_orders_extended import _book, _payload

    _hold_in_db("AAA", 10)
    _trail_cycle(monkeypatch, 120.0)
    broker = MockBroker(positions=[_pos("AAA", 10)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE, session="pre")
    _keys(monkeypatch, trailing=True)
    book = _book({"AAA": _payload(114.0, 114.05, PRE)}, PRE)
    _run(_df([_row("AAA", px=121.0)]), session="pre", book=book)  # the stale close 121 never decides
    (sell,) = broker.submitted
    assert (_reason(sell), sell.order_type, sell.session) == ("stop_trailing", OrderType.LIMIT, "pre")
    assert sell.ext_old_quote_exit is True
    assert sell.limit_price == pytest.approx(114.0 * (1 - 50 / 1e4))


def test_extended_bid_raises_the_mark(monkeypatch):
    from tests.test_execute_broker_orders_extended import _book, _payload

    _hold_in_db("AAA", 10)
    broker = MockBroker(positions=[_pos("AAA", 10)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE, session="pre")
    _keys(monkeypatch, trailing=True)
    book = _book({"AAA": _payload(125.0, 125.05, PRE)}, PRE)
    _run(_df([_row("AAA", px=101.0)]), session="pre", book=book)
    assert broker.submitted == []
    assert _state()["AAA"]["high_water_price"] == 125.0  # the bid, not the dashboard close


def test_a_guard_failing_price_never_raises_the_mark(monkeypatch):
    _hold_in_db("AAA", 10)
    assert _trail_cycle(monkeypatch, 210.0) == []  # 2.1 x entry
    st = _state()["AAA"]
    assert st["high_water_price"] == 100.0 and st["guard_skips"] == 1


# -- the time stop ---------------------------------------------------------------------


def _time_cycle(monkeypatch, px, *, sym="AAA", now=RTH, session="regular", book=None, sessions=20, **kw):
    broker = MockBroker(positions=[_pos(sym, 10)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=now, session=session)
    _keys(monkeypatch, sessions=sessions)
    _run(_df([_row(sym, px=px)]), session=session, book=book, **kw)
    return broker.submitted


def test_time_stop_closes_on_the_first_cycle_past_its_due_date(monkeypatch):
    from execution.paper_entry_rules import time_stop_due

    _hold_in_db("AAA", 10, entry_ts=OLD_ENTRY)
    (sell,) = _time_cycle(monkeypatch, 101.0)
    assert (sell.symbol, sell.qty, _reason(sell), sell.order_type) == ("AAA", 10.0, "time_stop", OrderType.MARKET)
    c = _ctx(sell)
    due = time_stop_due(OLD_ENTRY, 20)
    assert c["time_stop_due_date"] == due.isoformat() and c["time_stop_sessions"] == 20
    assert c["exit_trigger"] == "time_stop" and c["price_at_decision"] == 101.0


def test_time_stop_not_due_holds_and_stores_its_due_date(monkeypatch):
    from execution.paper_entry_rules import time_stop_due

    _hold_in_db("AAA", 10, entry_ts=RECENT_ENTRY)
    assert _time_cycle(monkeypatch, 101.0) == []
    st = _state()["AAA"]
    assert st["time_stop_due_date"] == time_stop_due(RECENT_ENTRY, 20).isoformat()
    assert st["time_stop_sessions"] == 20 and st["high_water_price"] == 101.0


def test_time_stop_fires_on_its_due_date(monkeypatch):
    from execution.paper_entry_rules import time_stop_due

    _hold_in_db("AAA", 10, entry_ts=RECENT_ENTRY)
    due = time_stop_due(RECENT_ENTRY, 20)
    on_due = datetime(due.year, due.month, due.day, 15, 0, tzinfo=timezone.utc)
    before = on_due - timedelta(days=1)
    while before.weekday() >= 5:
        before -= timedelta(days=1)
    assert _time_cycle(monkeypatch, 101.0, now=before) == []
    assert [_reason(i) for i in _time_cycle(monkeypatch, 101.0, now=on_due)] == ["time_stop"]


@pytest.mark.parametrize("px", [40.0, 210.0, float("nan")])
def test_time_stop_waits_on_a_guard_failing_or_missing_price(monkeypatch, px):
    _hold_in_db("AAA", 10, entry_ts=OLD_ENTRY)
    assert _time_cycle(monkeypatch, px) == []
    assert _time_cycle(monkeypatch, px) == []
    st = _state()["AAA"]
    assert st["time_stop_wait_cycles"] == 2  # counted, once per cycle
    assert [_reason(i) for i in _time_cycle(monkeypatch, 101.0)] == ["time_stop"]  # a usable price closes it


def test_extended_time_stop_is_a_limit_at_the_bid_never_the_old_quote(monkeypatch):
    from tests.test_execute_broker_orders_extended import _book, _payload

    _hold_in_db("AAA", 10, entry_ts=OLD_ENTRY)
    book = _book({"AAA": _payload(101.0, 101.05, PRE)}, PRE)
    (sell,) = _time_cycle(monkeypatch, 105.0, now=PRE, session="pre", book=book)
    assert (_reason(sell), sell.order_type, sell.session) == ("time_stop", OrderType.LIMIT, "pre")
    assert sell.ext_old_quote_exit is False
    assert sell.limit_price == pytest.approx(101.0 * (1 - 50 / 1e4))


def test_extended_time_stop_without_a_usable_bid_waits(monkeypatch):
    from tests.test_execute_broker_orders_extended import _book, _payload

    _hold_in_db("AAA", 10, entry_ts=OLD_ENTRY)
    book = _book({"AAA": _payload(100.0, 110.0, PRE)}, PRE)  # far too wide: no fill-usable bid
    assert _time_cycle(monkeypatch, 105.0, now=PRE, session="pre", book=book) == []
    assert _state()["AAA"]["time_stop_wait_cycles"] == 1


def test_a_legacy_position_gets_no_time_or_trailing_stop(monkeypatch):
    _hold_in_db("AAA", 10, entry_ts=None)
    broker = MockBroker(positions=[_pos("AAA", 10)], equity=100_000.0)
    tel = _install(monkeypatch, broker=broker, now=RTH)
    _keys(monkeypatch, trailing=True, sessions=20)
    _run(_df([_row("AAA", px=101.0)]))
    assert broker.submitted == [] and _state()["AAA"] is None
    assert "entry_ts_unavailable=1" in str(tel.info.call_args_list)


# -- fail closed, the persist gate, the cooldown ---------------------------------------


def test_unreadable_state_places_no_new_stops_but_the_others_still_run(monkeypatch):
    def _boom(sid):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(main_orchestrator, "_read_exit_state", _boom)
    broker = MockBroker(positions=[_pos("AAA", 10), _pos("BBB", 5), _pos("CCC", 3)], equity=100_000.0)
    tel = _install(monkeypatch, broker=broker, now=RTH)
    _keys(monkeypatch, trailing=True, sessions=20)
    _run(_df([_row("AAA", px=101.0), _row("BBB", px=94.0), _row("CCC", "SELL", px=101.0)]))
    assert {i.symbol: _reason(i) for i in broker.submitted} == {"BBB": "stop_atr", "CCC": "signal_sell"}
    assert "exit state is unreadable" in str(tel.warning.call_args_list)


@pytest.mark.parametrize("gate", ["synthetic", "none", "dry_run"])
def test_a_cycle_that_may_not_persist_writes_nothing(monkeypatch, gate):
    _hold_in_db("AAA", 10, entry_ts=OLD_ENTRY)
    broker = MockBroker(positions=[_pos("AAA", 10)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=RTH)
    _keys(monkeypatch, trailing=True, sessions=20)
    kw: Dict[str, Any] = {"synthetic": {"may_persist": lambda: False}, "none": {"may_persist": None},
                          "dry_run": {"dry_run": True}}[gate]
    _run(_df([_row("AAA", px=210.0)]), **kw)  # guard fails: a wait and a guard skip to write
    assert _state()["AAA"] is None


def test_the_cooldown_covers_stop_trailing_not_time_stop(monkeypatch):
    seen = []

    def _closed(self, sid, reason, since):
        seen.append(reason)
        return set()

    monkeypatch.setattr("data.paper_account_store.PaperAccountStore.symbols_closed_with_reason_since", _closed)
    broker = MockBroker(equity=100_000.0)
    _install(monkeypatch, broker=broker, now=RTH)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS", 3, raising=False)
    _run(_df([_row("ZZZ", "BUY", px=10.0, **{"Kelly Target": 0.01})]))
    _keys(monkeypatch, sessions=20)
    _run(_df([_row("ZZZ", "BUY", px=10.0, **{"Kelly Target": 0.01})]))
    _keys(monkeypatch, trailing=True)
    _run(_df([_row("ZZZ", "BUY", px=10.0, **{"Kelly Target": 0.01})]))
    assert seen == ["stop_atr", "stop_atr", ("stop_atr", "stop_trailing")]


def test_the_store_cooldown_query_reads_several_reasons():
    from data.paper_account_store import PaperAccountStore, PaperClosedTrade
    from db_config import session_scope

    st = PaperAccountStore()
    with session_scope(st.Session) as s:
        for i, (sym, why) in enumerate((("T", "stop_trailing"), ("A", "stop_atr"), ("M", "time_stop"))):
            s.add(PaperClosedTrade(symbol=sym, strategy_id=PID, side="long", qty=1.0, entry_price=100.0,
                                   exit_price=95.0, realized_pnl=-5.0, entry_ts=OLD_ENTRY,
                                   exit_ts=datetime(2026, 10, 2, 15, 0), close_reason=why))
    since = datetime(2026, 10, 1)
    assert st.symbols_closed_with_reason_since(PID, "stop_atr", since) == {"A"}
    assert st.symbols_closed_with_reason_since(PID, ("stop_atr", "stop_trailing"), since) == {"A", "T"}
    assert st.symbols_closed_with_reason_since(PID, (), since) == set()


# -- isolation: the Robinhood queue and the advisory path never read the keys ----------

#: The only non-test modules that may name either key: the setting, the GUI
#: allowlist and keyset, the paper path, the promotion that writes them, the
#: rule-study registry (S5's pause and record_settings), and in docstrings
#: only the paper store (the state table), the exit context builders and
#: the shadow / read / report / card (S5's own docs).
_ALLOWED_NAMERS = {"settings.py", "settings_keysets.py", "shared/env_io.py", "main_orchestrator.py",
                   "data/paper_account_store.py", "execution/trade_context.py",
                   "execution/rule_study_promotion.py", "execution/rule_studies.py", "execution/rule_shadow.py",
                   "execution/rule_study_read.py", "scripts/rule_study_report.py", "pilots/rule_studies.py",
                   # Disclosure + deployable=False while active (audit group D, w217); sizes nothing.
                   "execution/validation_owner.py"}


@pytest.mark.repo_guard
def test_only_the_paper_path_and_its_writers_name_the_keys():
    named = set()
    for path in iter_repo_files("*.py", _REPO):
        rel = path.relative_to(_REPO).as_posix()
        if rel.startswith(("tests/", "legacy/", ".venv/", "node_modules/")) or "/node_modules/" in rel:
            continue
        try:
            body = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if TRAIL in body or TIME in body:
            named.add(rel)
    assert named <= _ALLOWED_NAMERS, named - _ALLOWED_NAMERS
    for rel in ("execution/queue_builder.py", "engine/advisory.py", "sizing/position_sizer.py",
                "sizing/kelly.py", "strategy_engine.py", "execution/agentic_order_guard.py",
                "execution/agentic_cycle.py"):
        tree = ast.parse((_REPO / rel).read_text(encoding="utf-8"))
        names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        names |= {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        assert TRAIL not in names and TIME not in names, rel


def test_the_robinhood_queue_is_the_same_with_the_keys_on(monkeypatch):
    from tests.test_queue_builder import _RTH, _Rec, _rr

    from execution import queue_builder as qb

    monkeypatch.setattr(qb, "_max_notional", lambda: 5000.0)
    rr = _rr([_Rec("AAPL", "BUY", 0.9, suggested_position_pct=4.0), _Rec("NVDA", "SELL", 0.9)])

    def _strip(p):
        p = dict(p)
        for k in ("generated_at", "built_at", "now"):
            p.pop(k, None)
        return json.dumps(p, sort_keys=True, default=str)

    with monkeypatch.context() as m:
        m.setattr(main_orchestrator.settings, TRAIL, False, raising=False)
        m.setattr(main_orchestrator.settings, TIME, 0, raising=False)
        off = qb.build_execution_queue(rr, mode="review", now=_RTH, side_effects=False)
    monkeypatch.setattr(main_orchestrator.settings, TRAIL, True, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, TIME, 20, raising=False)
    on = qb.build_execution_queue(rr, mode="review", now=_RTH, side_effects=False)
    assert _strip(on) == _strip(off)
    assert on["n_intents"] == off["n_intents"] == 2
