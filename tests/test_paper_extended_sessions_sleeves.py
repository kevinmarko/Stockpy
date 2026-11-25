"""Extended-hours (pre/post) paper sessions for the sleeves, the rule-study
shadow ledger, the S3 quote-outage rule and the broker step's shared book.

Offline: each runner gets a real ExtendedQuoteBook over an injected fetch and
a pinned clock inside a session; the brokers are the existing tests' ledger
fakes (they fill at their own price: these tests pin the INTENTS the runners
send, the risk context and the skip reasons, not the broker's fill maths,
which tests/test_fmp_paper_broker_extended.py covers).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

import pandas as pd
import pytest

from execution.broker_base import OrderSide, OrderType
from execution.extended_quotes import ExtendedQuoteBook
from settings import settings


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


def _limit(side: str, touch: float) -> float:
    buf = float(settings.PAPER_EXT_LIMIT_BUFFER_BPS) / 1e4
    return touch * (1 + buf) if side == "BUY" else touch * (1 - buf)


@pytest.fixture
def ext_gate_clock(monkeypatch):
    """Point the risk gate's wall clock at the test's session instant."""
    holder = {"at": None}
    monkeypatch.setattr("execution.risk_gate._wall_clock_utc", lambda: holder["at"])
    monkeypatch.setattr("shared.market_hours.is_us_market_open_now", lambda now: False)
    return holder


# ---------------------------------------------------------------------------
# Forward-test sleeves
# ---------------------------------------------------------------------------

def test_forward_test_pre_market_orders_are_limits_at_the_book(monkeypatch, ext_gate_clock):
    from tests import test_strategy_forward_test as tf
    import execution.forward_test_sleeves as fwd

    pre = datetime(2026, 11, 23, 13, 0, tzinfo=timezone.utc)  # Mon 08:00 ET
    gen = tf.paper_env.__wrapped__(monkeypatch)
    next(gen)
    import data.paper_account_store as pas

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return pre if tz is not None else pre.replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            return pre.replace(tzinfo=None)

    monkeypatch.setattr(pas, "datetime", _Frozen)
    ext_gate_clock["at"] = pre
    broker = tf._FakeBroker()
    book = _book({"SPY": _payload(499.0, 499.2, pre)}, pre)
    report = asyncio.run(fwd.run_forward_tests(
        bars_by_symbol={"SPY": pd.DataFrame({"Close": tf._spy(end="2026-11-20")})},
        macro_dto=tf._macro(), now=pre, broker=broker, fetch_history=None,
        market_open=lambda _n: False, quote_book=book))
    assert report.ran, report.reason
    assert report.paper_session == "pre"
    assert report.price == pytest.approx((499.0 + 499.2) / 2)
    assert broker.submitted, "the pre-market session trades"
    for it in broker.submitted:
        assert it.order_type is OrderType.LIMIT and it.session == "pre"
        touch = 499.2 if it.side is OrderSide.BUY else 499.0
        assert it.limit_price == pytest.approx(_limit(it.side.value.upper(), touch))
    assert book.calls == ["SPY"]


def test_forward_test_no_usable_quote_skips_every_sleeve(monkeypatch, ext_gate_clock):
    from tests import test_strategy_forward_test as tf
    import execution.forward_test_sleeves as fwd

    post = datetime(2026, 11, 23, 22, 0, tzinfo=timezone.utc)  # Mon 17:00 ET
    gen = tf.paper_env.__wrapped__(monkeypatch)
    next(gen)
    ext_gate_clock["at"] = post
    broker = tf._FakeBroker()
    book = _book({"SPY": _payload(490.0, 499.0, post)}, post)  # far too wide
    report = asyncio.run(fwd.run_forward_tests(
        bars_by_symbol={"SPY": pd.DataFrame({"Close": tf._spy(end="2026-11-20")})},
        macro_dto=tf._macro(), now=post, broker=broker, fetch_history=None,
        market_open=lambda _n: False, quote_book=book))
    assert report.ran and broker.submitted == []
    assert report.ext_quote_reason == "ext_spread_too_wide"
    assert all(s["skip"] == "no live SPY quote" for s in report.sleeves if s["exposure"])


def test_forward_test_overnight_is_closed(monkeypatch):
    from tests import test_strategy_forward_test as tf
    import execution.forward_test_sleeves as fwd

    night = datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)  # Mon 22:00 ET
    gen = tf.paper_env.__wrapped__(monkeypatch)
    next(gen)
    broker = tf._FakeBroker()
    report = asyncio.run(fwd.run_forward_tests(
        bars_by_symbol={"SPY": pd.DataFrame({"Close": tf._spy(end="2026-11-20")})},
        macro_dto=tf._macro(), now=night, broker=broker, fetch_history=None,
        market_open=lambda _n: False))
    assert report.reason == "US market closed" and broker.submitted == []


# ---------------------------------------------------------------------------
# Module sleeves
# ---------------------------------------------------------------------------

def test_module_sleeves_pre_market_buys_at_the_ask_and_skip_unquoted(monkeypatch, ext_gate_clock):
    from tests import test_module_sleeves as tm
    import execution.module_sleeves as ms

    pre = datetime(2026, 11, 23, 13, 0, tzinfo=timezone.utc)  # Mon 08:00 ET
    gen = tm.paper_env.__wrapped__(monkeypatch)
    next(gen)
    tm._freeze_store_clock(monkeypatch, pre)
    ext_gate_clock["at"] = pre
    broker = tm._FakeBroker(tm.QUOTES)
    # graham_value's top 2: AAA, BBB. BBB has no usable quote (crossed-wide).
    book = _book({"AAA": _payload(50.0, 50.1, pre), "BBB": _payload(90.0, 100.0, pre)}, pre)
    report = asyncio.run(ms.run_module_sleeves(
        scores_payload=tm.SCORES, macro_dto=tm._macro(), now=pre, broker=broker,
        market_open=lambda _n: False, pacer=tm._Pacer(),
        modules=["graham_value", "rsi_extremes"], quote_book=book))
    assert report.ran, report.reason
    assert report.paper_session == "pre"
    sent = {i.symbol: i for i in broker.submitted if i.strategy_id == "module/graham_value"}
    assert set(sent) == {"AAA"}
    aaa = sent["AAA"]
    assert aaa.order_type is OrderType.LIMIT and aaa.session == "pre"
    assert aaa.limit_price == pytest.approx(_limit("BUY", 50.1))
    row = next(s for s in report.sleeves if s["strategy_id"] == "module/graham_value")
    assert "BBB: no live quote (ext_spread_too_wide)" in row["notes"]


def test_module_sleeves_regular_session_orders_are_tagged_regular(monkeypatch):
    from tests import test_module_sleeves as tm

    gen = tm.paper_env.__wrapped__(monkeypatch)
    next(gen)
    broker = tm._FakeBroker(tm.QUOTES)
    report = tm._run(broker)
    assert report.ran and report.paper_session == "regular"
    assert broker.submitted
    assert all(i.order_type is OrderType.MARKET and i.session == "regular" for i in broker.submitted)


# ---------------------------------------------------------------------------
# Rule-arm sleeves
# ---------------------------------------------------------------------------

def _ras_env(monkeypatch, tmp_path, at):
    from tests import test_rule_arm_sleeves as tr
    import execution.rule_arm_sleeves as ras

    w = tr._Wall(at)
    monkeypatch.setattr(ras, "_wall_now", w.now)
    monkeypatch.setattr(ras, "_market_open_now", w.is_open)
    gen = tr.paper_env.__wrapped__(monkeypatch, w, tmp_path)
    next(gen)
    tr._freeze_store_clock(monkeypatch, at)
    return tr, ras, w


def test_rule_arm_post_market_entries_are_limits_at_the_ask(monkeypatch, tmp_path, ext_gate_clock):
    post = datetime(2026, 11, 25, 22, 0, tzinfo=timezone.utc)  # Wed 17:00 ET
    tr, ras, _w = _ras_env(monkeypatch, tmp_path, post)
    ext_gate_clock["at"] = post
    broker = tr._FakeBroker(tr.PRICES)
    quotes = {s: _payload(px * 0.999, px, post) for s, px in tr.PRICES.items()}
    book = _book(quotes, post)
    report = tr._run(broker, now=post, payload=tr._payload(decided=post - timedelta(minutes=2)),
                     market_open=lambda _n: False, quote_book=book)
    assert report.ran, report.reason
    assert report.paper_session == "post"
    assert broker.submitted
    for it in broker.submitted:
        assert it.order_type is OrderType.LIMIT and it.session == "post"
        assert it.limit_price == pytest.approx(_limit("BUY", tr.PRICES[it.symbol]))
    assert broker.quote_calls == [], "no /quote price in an extended session"


def test_rule_arm_wall_clock_in_another_session_places_nothing(monkeypatch, tmp_path):
    # The broker step read "regular" at 15:59 ET; the wall clock is 16:05 ET (post).
    tr, ras, w = _ras_env(monkeypatch, tmp_path, datetime(2026, 11, 25, 21, 5, tzinfo=timezone.utc))
    broker = tr._FakeBroker(tr.PRICES)
    report = tr._run(broker, now=datetime(2026, 11, 25, 20, 59, tzinfo=timezone.utc),
                     market_open=lambda _n: True)
    assert not report.ran and report.reason == "US market closed (wall clock)"
    assert broker.submitted == []


def test_rule_arm_exit_without_bid_is_held_not_sold_at_the_close(monkeypatch, tmp_path, ext_gate_clock):
    post = datetime(2026, 11, 25, 22, 0, tzinfo=timezone.utc)
    tr, ras, _w = _ras_env(monkeypatch, tmp_path, post)
    ext_gate_clock["at"] = post
    broker = tr._FakeBroker(tr.PRICES)
    # Hold EEE in arm B, then a SELL row in post with no usable bid.
    broker.store.apply_fill(client_order_id="seed1", symbol="EEE", side="buy", qty=10.0,
                            fill_price=10.0, strategy_id=tr.sid("B"), experiment_arm="B")
    rows = tr._rows(EEE=tr._row("EEE", 10.0, sector="Energy", signal="SELL"))
    book = _book({"EEE": _payload(9.0, 10.0, post)}, post)  # too wide
    report = tr._run(broker, now=post, rows=rows, payload=tr._payload([], decided=post),
                     market_open=lambda _n: False, quote_book=book)
    assert report.ran, report.reason
    assert not [i for i in broker.submitted if i.symbol == "EEE"]
    row = tr._sleeve(report, "B")
    eee = [o for o in row["orders"] if o["symbol"] == "EEE"]
    assert eee and eee[0]["status"] == "skipped" and eee[0]["error"] == "ext_spread_too_wide"

    # With a usable bid the exit goes out as a LIMIT at the bid.
    book2 = _book({"EEE": _payload(9.95, 9.97, post)}, post)
    report = tr._run(broker, now=post, rows=rows, payload=tr._payload([], decided=post),
                     market_open=lambda _n: False, quote_book=book2)
    (sell,) = [i for i in broker.submitted if i.symbol == "EEE"]
    assert sell.side is OrderSide.SELL and sell.order_type is OrderType.LIMIT
    # Exits: the wider exit buffer off a fresh bid.
    assert sell.session == "post" and sell.limit_price == pytest.approx(
        9.95 * (1 - float(settings.PAPER_EXT_EXIT_LIMIT_BUFFER_BPS) / 1e4))


# ---------------------------------------------------------------------------
# Shadow ledger
# ---------------------------------------------------------------------------

class _Store:
    """The slice of RuleShadowStore run_rule_shadow's exit phase uses."""

    def __init__(self, legs):
        self.legs = pd.DataFrame(legs)
        self.closed: list = []
        self.seen: list = []

    def open_legs_frame(self, strict=False):
        return self.legs.copy()

    def close_leg(self, leg_id, **kw):
        self.closed.append((leg_id, kw))
        return True

    def mark_seen(self, ids, price=None, seen_at=None):
        self.seen.append((list(ids), price))
        return len(ids)

    def bump_missing(self, ids, **kw):
        return {"bumped": len(ids), "row_lost": 0}

    def read_ledger_window(self, *a, **k):
        return pd.DataFrame()


class _Paper:
    def open_positions_by_strategy(self, ids):
        return {}

    def open_position_entry_ts_by_strategy(self, ids):
        return {}

    def open_position_entry_indicators(self, sid):
        return {}


def _study():
    from types import SimpleNamespace

    return SimpleNamespace(study_id="s2_test", arm_ids=("A",), arms={"A": 2.0}, kind="exit",
                           start_date=datetime(2026, 1, 1).date())


def _leg(i, sym):
    return {"id": i, "study_id": "s2_test", "arm": "A", "symbol": sym,
            "source_entry_ts": datetime(2026, 11, 20, 15, 0), "source_entry_price": 100.0,
            "qty": 1.0, "market_cap": 5e10, "atr_multiple": 2.0, "entry_atr": 1.0}


def test_shadow_post_market_legs_close_at_the_bid_and_unpriced_legs_hold(monkeypatch):
    import execution.rule_shadow as rs

    monkeypatch.setattr("execution.rule_studies.pause_reason", lambda *a, **k: None)
    post = datetime(2026, 11, 25, 22, 0, tzinfo=timezone.utc)
    store = _Store([_leg(1, "AAA"), _leg(2, "BBB")])
    dash = pd.DataFrame([
        {"Symbol": "AAA", "Action Signal": "SELL", "Price": 105.0, "ATR": 1.0},
        {"Symbol": "BBB", "Action Signal": "SELL", "Price": 105.0, "ATR": 1.0},
    ])
    book = _book({"AAA": _payload(101.0, 101.1, post), "BBB": []}, post)
    out = rs.run_rule_shadow(dashboard_df=dash, store=store, paper_store=_Paper(), now=post,
                             may_persist=lambda: True, market_open=False, studies=[_study()],
                             paper_session="post", quote_book=book)
    assert out["ran"] and out["paper_session"] == "post"
    assert [c[0] for c in store.closed] == [1]
    assert store.closed[0][1]["exit_price"] == pytest.approx(101.0), "the bid, not the 105 close"
    assert out["ext_unpriced"] == ["BBB"]


def test_shadow_closed_session_evaluates_nothing():
    import execution.rule_shadow as rs

    store = _Store([_leg(1, "AAA")])
    out = rs.run_rule_shadow(dashboard_df=pd.DataFrame([{"Symbol": "AAA", "Price": 1.0}]),
                             store=store, paper_store=_Paper(),
                             now=datetime(2026, 11, 26, 3, 0, tzinfo=timezone.utc),
                             may_persist=lambda: True, market_open=True, studies=[_study()],
                             paper_session=None)
    assert out["skipped_reason"] == "market_closed" and store.closed == []


# ---------------------------------------------------------------------------
# S3 quote-outage rule
# ---------------------------------------------------------------------------

def _sk(sym, reason):
    return {"symbol": sym, "outcome": "skipped", "reason": reason}


def test_ext_vendor_outage_on_two_symbols_blocks_the_cycle():
    from execution.entry_rule_arms import cycle_block_reason

    assert cycle_block_reason([_sk("A", "ext_fetch_failed"), _sk("B", "ext_fmp_unavailable")],
                              False) == "live:ext_quote_outage"
    assert cycle_block_reason([_sk("A", "ext_fetch_failed")], False) is None


@pytest.mark.parametrize("reason", ["ext_stale_quote", "ext_no_quote", "ext_spread_too_wide"])
def test_thin_name_reasons_are_per_symbol(reason):
    from execution.entry_rule_arms import cycle_block_reason

    assert cycle_block_reason([_sk("A", reason), _sk("B", reason), _sk("C", reason)], False) is None


# ---------------------------------------------------------------------------
# The broker step's one clock reading and shared book
# ---------------------------------------------------------------------------

def _ctx():
    from pipeline.context import RunContext

    ctx = RunContext.__new__(RunContext)
    ctx.context_extras = {}
    return ctx


@pytest.mark.parametrize("regular,session,want_book", [
    # The regular session shares a book too (paper-stale-exit-bid-ask): the
    # broker prices a stale-FMP-quote order off its fresh bid/ask.
    (False, "pre", True), (False, "post", True), (True, "regular", True), (False, None, False),
])
def test_broker_clock_records_session_and_shares_one_book(monkeypatch, regular, session, want_book):
    import pipeline.production_steps as ps
    import shared.market_hours as mh
    from execution.extended_quotes import CTX_BOOK_KEY

    monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: regular)
    monkeypatch.setattr(mh, "paper_session", lambda now, regular_open=None: session)
    ctx = _ctx()
    clock = ps._record_broker_market_clock(ctx)
    assert clock["session"] == session and clock["open"] is regular
    book = ctx.context_extras.get(CTX_BOOK_KEY)
    assert (book is not None) is want_book
    if want_book:
        ps._record_broker_market_clock(ctx)
        assert ctx.context_extras[CTX_BOOK_KEY] is book, "one book per cycle"

        async def runner(*, now=None, market_open=None, quote_book=None):
            return None

        kw = ps._clock_kwargs(ctx, runner)
        # The shared book only: never the broker step's earlier clock (a
        # sleeve started after 16:00 must read the clock itself).
        assert kw == {"quote_book": book}


def test_clock_failure_falls_back_to_the_regular_reading(monkeypatch):
    import pipeline.production_steps as ps
    import shared.market_hours as mh

    def _boom(now, regular_open=None):
        raise RuntimeError("calendar unavailable")

    monkeypatch.setattr(mh, "paper_session", _boom)
    for is_open, want in ((True, "regular"), (False, None)):
        monkeypatch.setattr(mh, "is_us_market_open_now", lambda now, v=is_open: v)
        ctx = _ctx()
        assert ps._record_broker_market_clock(ctx)["session"] == want


def test_forward_test_started_after_the_close_sends_no_regular_order(monkeypatch, ext_gate_clock):
    """The broker step read "regular" at 15:59; the forward-test step starts
    at 16:05. It reads the clock itself (the step no longer hands it the
    earlier reading), so it is in the post session: LIMIT ext orders only,
    never a regular MARKET order after the close."""
    from tests import test_strategy_forward_test as tf
    import execution.forward_test_sleeves as fwd
    import pipeline.production_steps as ps

    after = datetime(2026, 11, 23, 21, 5, tzinfo=timezone.utc)  # Mon 16:05 ET
    gen = tf.paper_env.__wrapped__(monkeypatch)
    next(gen)
    ext_gate_clock["at"] = after
    ctx = _ctx()
    ctx.context_extras[ps._BROKER_MARKET_CLOCK_KEY] = {
        "at": datetime(2026, 11, 23, 20, 59, tzinfo=timezone.utc), "open": True, "session": "regular"}
    kw = ps._clock_kwargs(ctx, fwd.run_forward_tests)
    assert "now" not in kw and "market_open" not in kw
    broker = tf._FakeBroker()
    book = _book({"SPY": _payload(499.0, 499.2, after)}, after)
    report = asyncio.run(fwd.run_forward_tests(
        bars_by_symbol={"SPY": pd.DataFrame({"Close": tf._spy(end="2026-11-20")})},
        macro_dto=tf._macro(), now=after, broker=broker, fetch_history=None, quote_book=book, **kw))
    assert report.paper_session == "post"
    assert broker.submitted and all(
        i.order_type is OrderType.LIMIT and i.session == "post" for i in broker.submitted)


def test_forward_test_run_crossing_the_close_skips_instead_of_a_regular_market_order(
        monkeypatch, ext_gate_clock):
    """A run that starts at 15:59:58 and reaches its orders after 16:00 re-reads
    the clock right before each order: the regular session is over, so the
    order is skipped (ext_session_ended), never a regular MARKET."""
    from tests import test_strategy_forward_test as tf
    import execution.forward_test_sleeves as fwd

    start = datetime(2026, 11, 23, 20, 59, 58, tzinfo=timezone.utc)  # Mon 15:59:58 ET
    close = datetime(2026, 11, 23, 21, 0, tzinfo=timezone.utc)
    gen = tf.paper_env.__wrapped__(monkeypatch)
    next(gen)
    ext_gate_clock["at"] = start
    ticks = iter([0.0])
    # The first reading is the run's start; every later one is 5 s on.
    monkeypatch.setattr(fwd, "_monotonic", lambda: next(ticks, 5.0))
    broker = tf._FakeBroker()
    report = asyncio.run(fwd.run_forward_tests(
        bars_by_symbol={"SPY": pd.DataFrame({"Close": tf._spy(end="2026-11-20")})},
        macro_dto=tf._macro(), now=start, broker=broker, fetch_history=None,
        market_open=lambda n: n < close))
    assert report.ran and report.paper_session == "regular"
    assert broker.submitted == [], "no order after the 16:00 close"
    orders = [o for s in report.sleeves for o in s["orders"]]
    assert orders and all(o["status"] == "skipped" and o["error"] == "ext_session_ended"
                          for o in orders)


def test_forward_test_risk_timestamp_is_the_wall_time_not_the_run_start(monkeypatch, ext_gate_clock):
    from tests import test_strategy_forward_test as tf
    import execution.forward_test_sleeves as fwd

    start = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)  # Mon 10:00 ET, regular
    gen = tf.paper_env.__wrapped__(monkeypatch)
    next(gen)
    ext_gate_clock["at"] = start
    ticks = iter([0.0])
    monkeypatch.setattr(fwd, "_monotonic", lambda: next(ticks, 90.0))
    stamps = []
    import execution.order_manager as om

    orig = om.OrderManager.submit_order_with_idempotency

    async def spy(self, intent, *, timestamp=None, risk_context=None, **kw):
        stamps.append(risk_context.timestamp)
        return await orig(self, intent, timestamp=timestamp, risk_context=risk_context, **kw)

    monkeypatch.setattr(om.OrderManager, "submit_order_with_idempotency", spy)
    broker = tf._FakeBroker()
    asyncio.run(fwd.run_forward_tests(
        bars_by_symbol={"SPY": pd.DataFrame({"Close": tf._spy(end="2026-11-20")})},
        macro_dto=tf._macro(), now=start, broker=broker, fetch_history=None,
        market_open=lambda _n: True))
    assert stamps and all(t == start + timedelta(seconds=90) for t in stamps)
