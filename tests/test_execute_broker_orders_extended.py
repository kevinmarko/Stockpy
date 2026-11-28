"""main_orchestrator._execute_broker_orders in the paper extended sessions
(pre 04:00-09:30 ET, post 16:00-20:00 ET).

Offline: the broker is tests/test_execute_broker_orders.py's MockBroker, the
quotes come from a real ExtendedQuoteBook over an injected fetch, and the
clock is frozen inside a session. Pins: LIMIT intents with ``session`` set,
BUY sized off the ask, exits and the ATR stop at the bid, a name with no usable
quote skipped with the book's reason (decision log + skip counts), the
session column, and the session gate (overnight / regular unchanged).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Dict
from unittest.mock import MagicMock

import pytest

import main_orchestrator
from execution.broker_base import OrderSide, OrderType
from execution.extended_quotes import ExtendedQuoteBook
from tests.test_execute_broker_orders import (
    MockBroker,
    _FakeKillSwitch,
    _PassThroughRiskGate,
    _df,
    _make_ts_store,
    _tagged_pos,
)

# 2026-10-05 is a Monday (an NYSE trading day). 12:00 UTC = 08:00 ET (pre);
# 21:00 UTC = 17:00 ET (post); 02:00 UTC next day = 22:00 ET (closed).
PRE_NOW = datetime(2026, 10, 5, 12, 0, 0, tzinfo=timezone.utc)
POST_NOW = datetime(2026, 10, 5, 21, 0, 0, tzinfo=timezone.utc)
PID = main_orchestrator.PIPELINE_STRATEGY_ID


def _payload(bid: float, ask: float, at: datetime, size: float = 100.0) -> list:
    return [{"symbol": "X", "bidPrice": bid, "askPrice": ask, "bidSize": size,
             "askSize": size, "timestamp": int((at - timedelta(seconds=20)).timestamp() * 1000)}]


def _book(quotes: Dict[str, Any], now: datetime) -> ExtendedQuoteBook:
    calls: list = []

    def fetch(sym: str):
        calls.append(sym)
        q = quotes.get(sym)
        if isinstance(q, Exception):
            raise q
        return q if q is not None else []

    book = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, fetch=fetch, clock=lambda: now)
    book.calls = calls  # type: ignore[attr-defined]
    return book


def _install(monkeypatch, *, broker: MockBroker, now: datetime, rules_off: bool = True):
    import execution.fmp_paper_broker as fmp_mod
    import execution.order_manager as om_mod
    import execution.risk_gate as risk_mod
    import transactions_store as ts_mod

    monkeypatch.setattr(main_orchestrator.settings, "ADVISORY_ONLY", False, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_TRADING", True, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "BROKER_BACKEND", "fmp_paper", raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_EXT_LIMIT_BUFFER_BPS", 10.0, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.0, raising=False)
    if rules_off:
        for key in ("PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR",
                    "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS"):
            monkeypatch.setattr(main_orchestrator.settings, key, 0, raising=False)
        for key in ("PAPER_PIPELINE_ATR_STOP_MULTIPLE", "PAPER_PIPELINE_MAX_RUNUP_20D"):
            monkeypatch.setattr(main_orchestrator.settings, key, 0.0, raising=False)
    ctor = MagicMock(name="FMPPaperBroker", return_value=broker)
    monkeypatch.setattr(fmp_mod, "FMPPaperBroker", ctor)
    monkeypatch.setattr(ts_mod, "TransactionsStore", lambda *a, **k: _make_ts_store())
    monkeypatch.setattr(risk_mod, "PreTradeRiskGate", lambda *a, **k: _PassThroughRiskGate())
    monkeypatch.setattr(om_mod, "GlobalKillSwitch", lambda *a, **k: _FakeKillSwitch(active=False))

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr(main_orchestrator, "datetime", _Frozen)
    telemetry_mock = MagicMock()
    monkeypatch.setattr(main_orchestrator, "telemetry", telemetry_mock)
    return ctor, telemetry_mock


def _run(df, *, session, book, **kw):
    asyncio.run(main_orchestrator._execute_broker_orders(
        df, dry_run=False, paper_session=session, quote_book=book, **kw))


def test_pre_market_buy_is_a_limit_sized_off_the_ask(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    ctor, _t = _install(monkeypatch, broker=broker, now=PRE_NOW)
    book = _book({"AAPL": _payload(199.8, 200.0, PRE_NOW)}, PRE_NOW)
    _run(_df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 150.0}]),
         session="pre", book=book)

    assert ctor.call_args.kwargs.get("quote_book") is book, "the shared book reaches the broker"
    (buy,) = broker.submitted
    assert buy.side is OrderSide.BUY
    assert buy.order_type is OrderType.LIMIT
    assert buy.session == "pre"
    # 0.1 x 100k / ask 200 (not the stale dashboard 150)
    assert buy.qty == pytest.approx(main_orchestrator._kelly_target_qty(0.1, 100_000.0, 200.0))
    assert buy.limit_price == pytest.approx(200.0 * (1 + 10 / 1e4))


def test_post_market_signal_exit_is_a_limit_at_the_bid(monkeypatch):
    broker = MockBroker(positions=[_tagged_pos("MSFT", 5.0, PID)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=POST_NOW)
    book = _book({"MSFT": _payload(300.0, 300.2, POST_NOW)}, POST_NOW)
    _run(_df([{"Symbol": "MSFT", "Action Signal": "RISK REDUCE", "Kelly Target": 0.0, "Price": 310.0}]),
         session="post", book=book)

    (sell,) = broker.submitted
    assert sell.side is OrderSide.SELL and sell.qty == pytest.approx(5.0)
    assert sell.order_type is OrderType.LIMIT and sell.session == "post"
    # Exits use the wider exit buffer off a fresh bid (PAPER_EXT_EXIT_LIMIT_BUFFER_BPS).
    assert sell.limit_price == pytest.approx(300.0 * (1 - 50 / 1e4))


def test_exit_with_no_usable_bid_is_not_sent(monkeypatch):
    broker = MockBroker(positions=[_tagged_pos("MSFT", 5.0, PID)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=POST_NOW)
    # 300 / 310 is far wider than 75 bps: ext_spread_too_wide.
    book = _book({"MSFT": _payload(300.0, 310.0, POST_NOW)}, POST_NOW)
    _run(_df([{"Symbol": "MSFT", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 305.0}]),
         session="post", book=book)
    assert broker.submitted == [], "never a sell priced off the stale close"


def test_atr_stop_is_evaluated_at_the_bid(monkeypatch):
    # Entry 100, ATR 2, multiple 2 -> stop level 96. Dashboard close 99 (no
    # stop), pre-market bid 95 (stop).
    broker = MockBroker(positions=[_tagged_pos("SPY", 2.0, PID)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE_NOW)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.0, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS", 0,
                        raising=False)
    book = _book({"SPY": _payload(95.0, 95.05, PRE_NOW)}, PRE_NOW)
    _run(_df([{"Symbol": "SPY", "Action Signal": "HOLD", "Kelly Target": 0.0, "Price": 99.0,
               "ATR": 2.0}]), session="pre", book=book)
    (sell,) = broker.submitted
    assert sell.side is OrderSide.SELL and sell.order_type is OrderType.LIMIT
    assert sell.session == "pre"
    assert sell.limit_price == pytest.approx(95.0 * (1 - 50 / 1e4))
    assert sell.decision_context.get("close_reason") == "stop_atr"


def test_atr_stop_not_triggered_by_the_stale_close(monkeypatch):
    # The dashboard close 95 is below the stop, the live bid 99 is not: no stop.
    broker = MockBroker(positions=[_tagged_pos("SPY", 2.0, PID)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE_NOW)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.0, raising=False)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS", 0,
                        raising=False)
    book = _book({"SPY": _payload(99.0, 99.05, PRE_NOW)}, PRE_NOW)
    _run(_df([{"Symbol": "SPY", "Action Signal": "HOLD", "Kelly Target": 0.0, "Price": 95.0,
               "ATR": 2.0}]), session="pre", book=book)
    assert broker.submitted == []


def test_buy_without_usable_ask_is_skipped_with_the_book_reason(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE_NOW)
    recorders: list = []

    def _new(cycle_id, now):
        from data.entry_decision_store import EntryDecisionRecorder

        r = EntryDecisionRecorder(cycle_id or "c1", now)
        recorders.append(r)
        return r

    monkeypatch.setattr(main_orchestrator, "_new_entry_decision_recorder", _new)
    out: dict = {}
    book = _book({"AAPL": _payload(199.8, 200.0, PRE_NOW),
                  "THIN": _payload(10.0, 11.0, PRE_NOW)}, PRE_NOW)
    _run(_df([
        {"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 150.0},
        {"Symbol": "THIN", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 10.0},
        {"Symbol": "GONE", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 10.0},
    ]), session="pre", book=book, may_persist=lambda: True, entry_candidates_out=out)

    assert [i.symbol for i in broker.submitted] == ["AAPL"]
    (rec,) = recorders
    by = {d.symbol: d for d in rec.decisions()}
    assert by["THIN"].outcome == "skipped" and by["THIN"].reason == "ext_spread_too_wide"
    assert by["GONE"].reason == "ext_no_quote"
    assert by["THIN"].decision_price is None and by["THIN"].price_source is None
    assert by["AAPL"].decision_price == pytest.approx(200.0)
    assert by["AAPL"].price_source == "ext_ask"
    assert {d.session for d in rec.decisions()} == {"pre"}


def test_one_prefetch_covers_held_and_buy_candidates(monkeypatch):
    broker = MockBroker(positions=[_tagged_pos("MSFT", 5.0, PID)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE_NOW)
    book = _book({"AAPL": _payload(199.8, 200.0, PRE_NOW),
                  "MSFT": _payload(300.0, 300.2, PRE_NOW)}, PRE_NOW)
    _run(_df([
        {"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 150.0},
        {"Symbol": "MSFT", "Action Signal": "HOLD", "Kelly Target": 0.0, "Price": 310.0},
        {"Symbol": "IBM", "Action Signal": "HOLD", "Kelly Target": 0.0, "Price": 10.0},
    ]), session="pre", book=book)
    assert sorted(book.calls) == ["AAPL", "MSFT"], "held + BUY candidates only, each once"


@pytest.mark.parametrize("session", ["closed", None])
def test_closed_session_places_nothing(monkeypatch, session):
    broker = MockBroker(equity=100_000.0)
    ctor, telemetry_mock = _install(monkeypatch, broker=broker, now=PRE_NOW)
    import shared.market_hours as mh

    monkeypatch.setattr(mh, "paper_session", lambda now, regular_open=None: None)
    _run(_df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 150.0}]),
         session=session, book=None)
    assert broker.submitted == []
    ctor.assert_not_called()
    logged = " ".join(str(c.args[0]) for c in telemetry_mock.info.call_args_list if c.args)
    assert "US market closed" in logged


def test_regular_session_orders_stay_market_without_session(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    ctor, _t = _install(monkeypatch, broker=broker, now=datetime(2026, 10, 5, 15, 0, tzinfo=timezone.utc))
    _run(_df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0}]),
         session="regular", book=None)
    (buy,) = broker.submitted
    assert buy.order_type is OrderType.MARKET and buy.session == "regular" and buy.limit_price is None
    assert buy.qty == pytest.approx(100.0)
    # The regular broker gets whatever cycle book the caller holds (here None:
    # no stale-quote bid/ask fallback), never a private one
    # (paper-stale-exit-bid-ask).
    assert ctor.call_args.kwargs == {"quote_book": None}


def test_regular_session_broker_gets_the_cycle_book(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    ctor, _t = _install(monkeypatch, broker=broker, now=datetime(2026, 10, 5, 15, 0, tzinfo=timezone.utc))
    book = object()
    _run(_df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0}]),
         session="regular", book=book)
    (buy,) = broker.submitted
    assert buy.order_type is OrderType.MARKET and buy.session == "regular"
    assert ctor.call_args.kwargs == {"quote_book": book}


def test_no_book_passed_builds_one_for_the_cycle(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    ctor, _t = _install(monkeypatch, broker=broker, now=PRE_NOW)
    import execution.extended_quotes as eq

    made: list = []

    class _B(ExtendedQuoteBook):
        def __init__(self, **kw):
            super().__init__(max_age_seconds=300, max_spread_bps=75,
                             fetch=lambda s: _payload(99.9, 100.0, PRE_NOW), clock=lambda: PRE_NOW)
            made.append(self)

    monkeypatch.setattr(eq, "ExtendedQuoteBook", _B)
    _run(_df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 150.0}]),
         session="pre", book=None)
    assert len(made) == 1 and ctor.call_args.kwargs["quote_book"] is made[0]
    assert broker.submitted[0].session == "pre"


def test_gate_reason_maps_ext_rejects():
    from execution.broker_base import OrderResult, OrderStatus

    def res(code):
        return OrderResult(client_order_id="x", broker_order_id=None, status=OrderStatus.REJECTED,
                           error_message="extended", quote_context={"session": "pre", "reject_reason": code})

    assert main_orchestrator._gate_reason_from_result(res("ext_stale_quote")) == "ext_stale_quote"
    assert main_orchestrator._gate_reason_from_result(res("ext_not_marketable")) == "ext_not_marketable"
    assert main_orchestrator._gate_reason_from_result(res("ext_fetch_failed")) == "ext_fetch_failed"
    # Cycle-level ext failures keep the generic broker reject (cycle-wide for S3).
    # The session ended mid-cycle: its own reason (cycle-wide for S3).
    assert main_orchestrator._gate_reason_from_result(res("ext_wrong_session")) == "ext_session_ended"
    from execution.entry_rule_arms import cycle_block_reason

    assert cycle_block_reason([{"symbol": "A", "outcome": "skipped", "reason": "ext_session_ended"}],
                              False) == "live:ext_session_ended"
    assert main_orchestrator._gate_reason_from_result(res("ext_insufficient_funds")) == "rejected:rejected"


# -- Bounded prefetch (bottleneck review) --------------------------------------

def _timed_book(quotes, now, *, per_fetch_s):
    t = {"v": 0.0}
    calls: list = []

    def fetch(sym):
        calls.append(sym)
        t["v"] += per_fetch_s
        return quotes.get(sym) or []

    book = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, fetch=fetch,
                             clock=lambda: now, monotonic=lambda: t["v"])
    book.calls = calls  # type: ignore[attr-defined]
    return book


def test_no_fmp_call_after_the_prefetch_deadline(monkeypatch):
    import execution.extended_quotes as eq

    broker = MockBroker(positions=[_tagged_pos("MSFT", 5.0, PID)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE_NOW)
    monkeypatch.setattr(eq, "prefetch_deadline_seconds", lambda book=None: 1.0)
    q = {s: _payload(99.9, 100.0, PRE_NOW) for s in ("MSFT", "AAPL", "IBM", "ORCL")}
    book = _timed_book(q, PRE_NOW, per_fetch_s=0.6)
    _run(_df([
        {"Symbol": "MSFT", "Action Signal": "HOLD", "Kelly Target": 0.0, "Price": 100.0},
        {"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "IBM", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "ORCL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0},
    ]), session="pre", book=book)
    # 0.6 s per call against a 1.0 s budget: MSFT and AAPL only, nothing after.
    assert book.calls == ["MSFT", "AAPL"]
    assert [i.symbol for i in broker.submitted] == ["AAPL"]


def test_prefetch_order_main_held_then_buys_never_sleeve_held(monkeypatch):
    broker = MockBroker(positions=[
        _tagged_pos("ZZZ", 3.0, "module/graham_value"),
        _tagged_pos("MSFT", 5.0, PID),
        _tagged_pos("AAA", 1.0, "rulearm/s3_entry_rules/B"),
        _tagged_pos("MANU", 1.0, "Manual Trade"),
    ], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE_NOW)
    book = _book({}, PRE_NOW)
    _run(_df([
        {"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "MSFT", "Action Signal": "HOLD", "Kelly Target": 0.0, "Price": 100.0},
    ]), session="pre", book=book)
    # The sleeves prefetch their own held names right before they run;
    # manual positions are never prefetched.
    assert book.calls == ["MSFT", "AAPL"]


def test_blocked_or_unsizable_buys_are_not_fetched(monkeypatch):
    broker = MockBroker(positions=[_tagged_pos("MSFT", 5.0, PID)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE_NOW)
    df = _df([
        {"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0},
        {"Symbol": "ZERO", "Action Signal": "BUY", "Kelly Target": 0.0, "Price": 100.0},
        {"Symbol": "MSFT", "Action Signal": "HOLD", "Kelly Target": 0.0, "Price": 100.0},
    ])
    book = _book({}, PRE_NOW)
    _run(df, session="pre", book=book)
    assert book.calls == ["MSFT", "AAPL"], "a Kelly-0 BUY with no probe is never priced"

    # A rule failure withholds every BUY: no BUY candidate is fetched at all.
    import data.historical_store as hs

    def _boom(*a, **k):
        raise RuntimeError("earnings table unreadable")

    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", 3, raising=False)
    monkeypatch.setattr(hs, "HistoricalStore", _boom)
    book2 = _book({}, PRE_NOW)
    _run(df, session="pre", book=book2)
    assert book2.calls == ["MSFT"]


def test_abandoned_cycle_stops_fetching(monkeypatch):
    broker = MockBroker(positions=[_tagged_pos("MSFT", 5.0, PID)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE_NOW)
    book = _book({}, PRE_NOW)
    _run(_df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0}]),
         session="pre", book=book, may_persist=lambda: False)
    assert book.calls == []


# -- Correctness review --------------------------------------------------------

def test_gap_down_exit_is_repriced_off_a_fresh_bid_with_the_exit_buffer(monkeypatch):
    """bid0 = 100 at the prefetch; by submission the quote aged out and the
    refetched bid1 = 99.7 is below bid0 x (1 - 10 bps) = 99.9 (the old limit
    would be rejected not marketable every cycle) but above bid0 x (1 - 50 bps)
    = 99.5: the exit goes out with limit bid1 x (1 - 50 bps), marketable at bid1."""
    import execution.extended_quotes as eq

    broker = MockBroker(positions=[_tagged_pos("MSFT", 5.0, PID)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE_NOW)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_EXT_EXIT_LIMIT_BUFFER_BPS", 50.0, raising=False)
    state = {"now": PRE_NOW, "n": 0}

    def fetch(sym):
        state["n"] += 1
        bid = 100.0 if state["n"] == 1 else 99.7
        return _payload(bid, bid + 0.05, state["now"])

    book = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, fetch=fetch,
                             clock=lambda: state["now"])
    orig = eq.fresh_exit_limit

    def _later(*a, **k):
        state["now"] = PRE_NOW + timedelta(seconds=400)  # the prefetched quote aged out
        return orig(*a, **k)

    monkeypatch.setattr(eq, "fresh_exit_limit", _later)
    _run(_df([{"Symbol": "MSFT", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 101.0}]),
         session="pre", book=book)
    (sell,) = broker.submitted
    assert state["n"] == 2, "one refetch at submission"
    assert sell.limit_price == pytest.approx(99.7 * (1 - 50 / 1e4))
    assert sell.limit_price <= 99.7 and 99.7 >= 100.0 * (1 - 50 / 1e4)
    assert 99.7 < 100.0 * (1 - 10 / 1e4), "the old entry-buffer limit would not have filled"


def test_clock_failure_falls_back_to_the_regular_reading(monkeypatch):
    import shared.market_hours as mh

    broker = MockBroker(equity=100_000.0)
    _install(monkeypatch, broker=broker, now=datetime(2026, 10, 5, 15, 0, tzinfo=timezone.utc))

    def _boom(now, regular_open=None):
        raise RuntimeError("calendar unavailable")

    monkeypatch.setattr(mh, "paper_session", _boom)
    monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: True)
    asyncio.run(main_orchestrator._execute_broker_orders(
        _df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0}]),
        dry_run=False))
    (buy,) = broker.submitted
    assert buy.order_type is OrderType.MARKET and buy.session == "regular"

    broker2 = MockBroker(equity=100_000.0)
    _install(monkeypatch, broker=broker2, now=PRE_NOW)
    monkeypatch.setattr(mh, "paper_session", _boom)
    monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: False)
    asyncio.run(main_orchestrator._execute_broker_orders(
        _df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0}]),
        dry_run=False))
    assert broker2.submitted == [], "no extended session on an unknown clock"


# -- Review fixes (fixer 1): decision price, budget, ordering, retry, hand-off --

def _recording(monkeypatch):
    recorders: list = []

    def _new(cycle_id, now):
        from data.entry_decision_store import EntryDecisionRecorder

        r = EntryDecisionRecorder(cycle_id or "c1", now)
        recorders.append(r)
        return r

    monkeypatch.setattr(main_orchestrator, "_new_entry_decision_recorder", _new)
    return recorders


def test_blocked_buys_have_no_ext_ask_decision_price(monkeypatch):
    """Every BUY withheld (earnings table unreadable): nothing was priced, so
    the rows carry no decision price, never the stale close labelled ext_ask."""
    import data.historical_store as hs

    broker = MockBroker(equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE_NOW)
    recorders = _recording(monkeypatch)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", 3, raising=False)

    def _boom(*a, **k):
        raise RuntimeError("earnings table unreadable")

    monkeypatch.setattr(hs, "HistoricalStore", _boom)
    book = _book({"AAPL": _payload(199.8, 200.0, PRE_NOW)}, PRE_NOW)
    _run(_df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 150.0}]),
         session="pre", book=book, may_persist=lambda: True)
    assert broker.submitted == [] and book.calls == []
    (rec,) = recorders
    (d,) = rec.decisions()
    assert d.outcome == "skipped" and d.reason == "earnings_date_unavailable"
    assert d.decision_price is None and d.price_source is None
    assert d.session == "pre"


def test_kelly_nonpositive_row_has_no_ext_ask_decision_price(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE_NOW)
    recorders = _recording(monkeypatch)
    book = _book({"AAPL": _payload(199.8, 200.0, PRE_NOW)}, PRE_NOW)
    _run(_df([
        {"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 150.0},
        {"Symbol": "ZERO", "Action Signal": "BUY", "Kelly Target": 0.0, "Price": 50.0},
    ]), session="pre", book=book, may_persist=lambda: True)
    (rec,) = recorders
    by = {d.symbol: d for d in rec.decisions()}
    assert by["ZERO"].reason == "kelly_nonpositive"
    assert by["ZERO"].decision_price is None and by["ZERO"].price_source is None
    assert by["AAPL"].decision_price == pytest.approx(200.0) and by["AAPL"].price_source == "ext_ask"


def test_regular_session_decision_price_is_still_the_dashboard_price(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install(monkeypatch, broker=broker, now=datetime(2026, 10, 5, 15, 0, tzinfo=timezone.utc))
    recorders = _recording(monkeypatch)
    _run(_df([{"Symbol": "ZERO", "Action Signal": "BUY", "Kelly Target": 0.0, "Price": 50.0}]),
         session="regular", book=None, may_persist=lambda: True)
    (d,) = recorders[0].decisions()
    assert d.decision_price == pytest.approx(50.0) and d.price_source == "dashboard_price"


def test_ext_spread_bps_is_logged_on_priced_extended_buys_only(monkeypatch):
    """Rule study S4: the decision row keeps the spread of the ask it was
    priced at (log only: the order is the same as without it)."""
    broker = MockBroker(equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE_NOW)
    recorders = _recording(monkeypatch)
    book = _book({"AAPL": _payload(199.8, 200.0, PRE_NOW)}, PRE_NOW)
    _run(_df([
        {"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 150.0},
        {"Symbol": "ZERO", "Action Signal": "BUY", "Kelly Target": 0.0, "Price": 50.0},
        {"Symbol": "GONE", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 10.0},
    ]), session="pre", book=book, may_persist=lambda: True)
    assert [i.symbol for i in broker.submitted] == ["AAPL"]
    by = {d.symbol: d for d in recorders[0].decisions()}
    assert by["AAPL"].ext_spread_bps == pytest.approx((200.0 - 199.8) / 199.9 * 1e4)
    assert by["ZERO"].ext_spread_bps is None and by["GONE"].ext_spread_bps is None


def test_regular_session_logs_no_ext_spread(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install(monkeypatch, broker=broker, now=datetime(2026, 10, 5, 15, 0, tzinfo=timezone.utc))
    recorders = _recording(monkeypatch)
    _run(_df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 50.0}]),
         session="regular", book=None, may_persist=lambda: True)
    (d,) = recorders[0].decisions()
    assert d.ext_spread_bps is None


def test_sizing_path_is_logged_from_the_row_and_changes_no_order(monkeypatch):
    """Rule study S6 (operator answer 5): the decision row keeps the row's
    Sizing_Path, log only: the orders are the same with or without it."""
    def go(with_path):
        broker = MockBroker(equity=100_000.0)
        _install(monkeypatch, broker=broker, now=datetime(2026, 10, 5, 15, 0, tzinfo=timezone.utc))
        recorders = _recording(monkeypatch)
        rows = [{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 50.0},
                {"Symbol": "MSFT", "Action Signal": "BUY", "Kelly Target": 0.05, "Price": 20.0}]
        if with_path:
            rows[0]["Sizing_Path"] = "aggregate_kelly_5th_pct"
            rows[1]["Sizing_Path"] = None
        _run(_df(rows), session="regular", book=None, may_persist=lambda: True)
        by = {d.symbol: d for d in recorders[0].decisions()}
        return [(i.symbol, i.qty) for i in broker.submitted], by

    orders_plain, plain = go(False)
    orders_tagged, tagged = go(True)
    assert orders_plain == orders_tagged and len(orders_plain) == 2
    assert tagged["AAPL"].sizing_path == "aggregate_kelly_5th_pct" and tagged["AAPL"].outcome == "taken"
    assert tagged["MSFT"].sizing_path is None and plain["AAPL"].sizing_path is None


def test_buy_candidates_are_prefetched_strongest_first(monkeypatch):
    """A deadline cut drops the weakest names: Kelly Target, then Score,
    descending, whatever the dashboard row order."""
    import execution.extended_quotes as eq

    broker = MockBroker(equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE_NOW)
    monkeypatch.setattr(eq, "prefetch_deadline_seconds", lambda book=None: 1.0)
    q = {s: _payload(99.9, 100.0, PRE_NOW) for s in ("LOW", "MID", "TOP", "TIE")}
    book = _timed_book(q, PRE_NOW, per_fetch_s=0.4)
    _run(_df([
        {"Symbol": "LOW", "Action Signal": "BUY", "Kelly Target": 0.01, "Price": 100.0, "Score": 9.0},
        {"Symbol": "MID", "Action Signal": "BUY", "Kelly Target": 0.05, "Price": 100.0, "Score": 1.0},
        {"Symbol": "TIE", "Action Signal": "BUY", "Kelly Target": 0.05, "Price": 100.0, "Score": 2.0},
        {"Symbol": "TOP", "Action Signal": "BUY", "Kelly Target": 0.10, "Price": 100.0, "Score": 0.0},
    ]), session="pre", book=book)
    # 0.4 s per call against 1.0 s: three calls, strongest first; LOW is cut.
    assert book.calls == ["TOP", "TIE", "MID"]
    assert sorted(i.symbol for i in broker.submitted) == ["MID", "TIE", "TOP"]


def test_cycle_budget_already_spent_makes_no_fmp_call(monkeypatch):
    broker = MockBroker(positions=[_tagged_pos("MSFT", 5.0, PID)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE_NOW)
    t = {"v": 0.0}
    calls: list = []

    def fetch(sym):
        calls.append(sym)
        return _payload(99.9, 100.0, PRE_NOW)

    book = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, fetch=fetch,
                             clock=lambda: PRE_NOW, monotonic=lambda: t["v"], cycle_budget_seconds=5.0)
    t["v"] = 6.0  # earlier consumers spent the cycle's whole quote budget
    _run(_df([
        {"Symbol": "MSFT", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 100.0},
        {"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0},
    ]), session="pre", book=book)
    assert calls == [] and broker.submitted == []


def _flaky_book(now, *, fail_first, exc_factory):
    calls: list = []

    def fetch(sym):
        calls.append(sym)
        if sym in fail_first and calls.count(sym) == 1:
            raise exc_factory()
        return _payload(300.0, 300.2, now)

    book = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, fetch=fetch, clock=lambda: now)
    book.calls = calls  # type: ignore[attr-defined]
    return book


def test_held_name_fetch_failure_is_retried_once_and_the_exit_goes_out(monkeypatch):
    broker = MockBroker(positions=[_tagged_pos("MSFT", 5.0, PID)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=POST_NOW)
    book = _flaky_book(POST_NOW, fail_first={"MSFT"}, exc_factory=lambda: ConnectionError("blip"))
    _run(_df([{"Symbol": "MSFT", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 310.0}]),
         session="post", book=book)
    assert book.calls == ["MSFT", "MSFT"], "one bounded second pass"
    (sell,) = broker.submitted
    assert sell.side is OrderSide.SELL and sell.session == "post"


def test_fmp_unavailable_held_name_is_not_retried(monkeypatch):
    from data.fmp_client import FMPRequestSkipped

    broker = MockBroker(positions=[_tagged_pos("MSFT", 5.0, PID)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=POST_NOW)
    book = _flaky_book(POST_NOW, fail_first={"MSFT"}, exc_factory=lambda: FMPRequestSkipped("no key", "no_api_key"))
    _run(_df([{"Symbol": "MSFT", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 310.0}]),
         session="post", book=book)
    assert book.calls == ["MSFT"], "the client refused the call: a retry now is refused too"
    assert broker.submitted == []


def test_buy_candidate_fetch_failure_is_not_retried(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install(monkeypatch, broker=broker, now=PRE_NOW)
    book = _flaky_book(PRE_NOW, fail_first={"AAPL"}, exc_factory=lambda: ConnectionError("blip"))
    _run(_df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 150.0}]),
         session="pre", book=book)
    assert book.calls == ["AAPL"], "only held names (exits) get the second pass"
    assert broker.submitted == []


def test_ext_quotes_out_carries_main_decision_bids_and_unsent_exits(monkeypatch):
    broker = MockBroker(positions=[_tagged_pos("MSFT", 5.0, PID), _tagged_pos("THIN", 2.0, PID),
                                   _tagged_pos("HOLDX", 1.0, PID)], equity=100_000.0)
    _install(monkeypatch, broker=broker, now=POST_NOW)
    book = _book({"MSFT": _payload(300.0, 300.2, POST_NOW), "THIN": _payload(10.0, 11.0, POST_NOW),
                  "HOLDX": _payload(50.0, 50.02, POST_NOW)}, POST_NOW)
    out: dict = {}
    _run(_df([
        {"Symbol": "MSFT", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 310.0},
        {"Symbol": "THIN", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 10.5},
        {"Symbol": "HOLDX", "Action Signal": "HOLD", "Kelly Target": 0.0, "Price": 49.0},
    ]), session="post", book=book, ext_quotes_out=out)
    assert out["session"] == "post"
    assert out["bids"] == {"MSFT": pytest.approx(300.0), "HOLDX": pytest.approx(50.0)}
    assert out["reasons"] == {"HOLDX": None, "MSFT": None, "THIN": "ext_spread_too_wide"}
    assert out["not_sent"] == {"THIN": "ext_spread_too_wide"}
    assert [i.symbol for i in broker.submitted] == ["MSFT"]


def test_ext_quotes_out_untouched_in_the_regular_session(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install(monkeypatch, broker=broker, now=datetime(2026, 10, 5, 15, 0, tzinfo=timezone.utc))
    out: dict = {}
    _run(_df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0}]),
         session="regular", book=None, ext_quotes_out=out)
    assert out == {}


def test_per_symbol_unsent_exit_is_debug_only(monkeypatch):
    broker = MockBroker(positions=[_tagged_pos("MSFT", 5.0, PID)], equity=100_000.0)
    _t_ctor, telemetry_mock = _install(monkeypatch, broker=broker, now=POST_NOW)
    book = _book({"MSFT": _payload(300.0, 310.0, POST_NOW)}, POST_NOW)
    _run(_df([{"Symbol": "MSFT", "Action Signal": "SELL", "Kelly Target": 0.0, "Price": 305.0}]),
         session="post", book=book)
    warned = " ".join(str(c.args[0]) for c in telemetry_mock.warning.call_args_list if c.args)
    assert "not sent this" not in warned
    infos = " ".join(str(c.args[0]) % c.args[1:] for c in telemetry_mock.info.call_args_list if c.args)
    assert "exits not sent this cycle (no usable bid): ext_spread_too_wide=1" in infos


def test_clock_fallback_reads_off_the_event_loop(monkeypatch):
    """With no session handed in, the clock (which may call FMP) is read in a
    worker thread, never on the event loop."""
    import threading

    import shared.market_hours as mh

    broker = MockBroker(equity=100_000.0)
    _install(monkeypatch, broker=broker, now=datetime(2026, 10, 5, 15, 0, tzinfo=timezone.utc))
    seen: list = []

    def _sess(now, regular_open=None):
        seen.append(threading.current_thread() is threading.main_thread())
        return "regular"

    monkeypatch.setattr(mh, "paper_session", _sess)
    asyncio.run(main_orchestrator._execute_broker_orders(
        _df([{"Symbol": "AAPL", "Action Signal": "BUY", "Kelly Target": 0.1, "Price": 100.0}]),
        dry_run=False))
    assert seen == [False]
    assert broker.submitted and broker.submitted[0].session == "regular"
