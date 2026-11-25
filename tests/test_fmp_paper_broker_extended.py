"""tests/test_fmp_paper_broker_extended.py

Extended-hours (pre/post) paper fills in FMPPaperBroker. The wall clock is
patched (``execution.fmp_paper_broker._wall_clock_utc``) and the session clock
(``shared.market_hours.paper_session`` / ``paper_session_window``) runs for
real against it, with only the network-backed regular-session reader stubbed.
Quotes carry real timestamps relative to that clock.
"""
import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import json

import pytest

from execution import extended_quotes as eq
from execution.broker_base import OrderIntent, OrderSide, OrderStatus, OrderType
from execution.cost_model import TieredCostModel
from execution.extended_quotes import ExtQuote, ExtendedQuoteBook
from execution.fmp_paper_broker import FMPPaperBroker

_ET = ZoneInfo("America/New_York")
# 2026-11-30 is a normal Monday.
PRE_NOW = datetime(2026, 11, 30, 7, 0, tzinfo=_ET).astimezone(timezone.utc)
POST_NOW = datetime(2026, 11, 30, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
PRE_START = datetime(2026, 11, 30, 4, 0, tzinfo=_ET).astimezone(timezone.utc)


class _Clock:
    now = PRE_NOW


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    clock = _Clock()
    clock.now = PRE_NOW
    monkeypatch.setattr("execution.fmp_paper_broker._wall_clock_utc", lambda: clock.now)
    # Regular session closed (no FMP market-hours call); pre/post come from
    # the real session clock.
    monkeypatch.setattr("shared.market_hours.is_us_market_open_now", lambda now: False)
    return clock


class FakeBook:
    def __init__(self, quotes=None, reasons=None):
        self.quotes = quotes or {}
        self.reasons = reasons or {}
        self.calls = []

    def get(self, symbol, *, not_before=None, wait_seconds=None):
        self.calls.append((symbol, not_before))
        if symbol in self.quotes:
            return self.quotes[symbol], None
        return None, self.reasons.get(symbol, "ext_no_quote")


def _q(bid, ask, *, at=PRE_NOW, age_s=30.0, bid_size=100.0, ask_size=200.0):
    return ExtQuote(symbol="AAPL", bid=bid, ask=ask, bid_size=bid_size, ask_size=ask_size,
                    ts=at - timedelta(seconds=age_s))


def _row(bid, ask, ts: datetime, bid_size=100, ask_size=200):
    return [{"symbol": "AAPL", "bidPrice": bid, "askPrice": ask, "bidSize": bid_size,
             "askSize": ask_size, "timestamp": int(ts.timestamp() * 1000)}]


def _intent(**kw):
    d = dict(
        strategy_id="s", symbol="AAPL", side=OrderSide.BUY, qty=10.0,
        order_type=OrderType.LIMIT, limit_price=100.2, client_order_id="ext_1", session="pre",
    )
    d.update(kw)
    return OrderIntent(**d)


def _db_url(tmp_path, name="paper") -> str:
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    return "sqlite:///" + str(d / "paper.db")


def _broker(tmp_path, book, name="paper"):
    return FMPPaperBroker(db_url=_db_url(tmp_path, name), quote_book=book)


def _kinds(broker):
    con = sqlite3.connect(str(broker.store.engine.url.database))
    try:
        return dict(con.execute("SELECT client_order_id, order_kind FROM paper_orders"))
    finally:
        con.close()


def _run(broker, intent):
    return asyncio.run(broker.submit_order(intent))


def test_buy_fills_at_ask_not_limit(tmp_path):
    book = FakeBook({"AAPL": _q(99.9, 100.1)})
    r = _run(_broker(tmp_path, book), _intent())
    assert r.status == OrderStatus.FILLED
    assert r.filled_avg_price == 100.1  # the ask, never the 100.2 limit
    # The session-start floor is today's 04:00 ET pre-market open.
    assert book.calls == [("AAPL", PRE_START)]


def test_buy_rejected_when_ask_above_limit(tmp_path):
    r = _run(_broker(tmp_path, FakeBook({"AAPL": _q(99.9, 100.5)})), _intent())
    assert r.status == OrderStatus.REJECTED
    assert "not marketable at ask" in r.error_message


def test_sell_fills_at_bid_and_rejects_above_bid(tmp_path, _clock):
    book = FakeBook({"AAPL": _q(99.9, 100.1)})
    b = _broker(tmp_path, book)
    assert _run(b, _intent(client_order_id="b1")).status == OrderStatus.FILLED
    _clock.now = POST_NOW
    book.quotes["AAPL"] = _q(99.9, 100.1, at=POST_NOW)
    ok = _run(b, _intent(client_order_id="s1", side=OrderSide.SELL, limit_price=99.8, session="post"))
    assert ok.status == OrderStatus.FILLED
    assert ok.filled_avg_price == 99.9
    bad = _run(b, _intent(client_order_id="s2", side=OrderSide.SELL, limit_price=99.95, session="post"))
    assert bad.status == OrderStatus.REJECTED
    assert "not marketable at bid" in bad.error_message
    post_start = datetime(2026, 11, 30, 16, 0, tzinfo=_ET).astimezone(timezone.utc)
    assert book.calls[-1] == ("AAPL", post_start)


@pytest.mark.parametrize("kw", [
    {"order_type": OrderType.MARKET, "limit_price": None},
    {"order_type": OrderType.LIMIT, "limit_price": None},
    {"order_type": OrderType.LIMIT, "limit_price": 0.0},
    {"order_type": OrderType.LIMIT, "limit_price": float("nan")},
    {"order_type": OrderType.LIMIT, "limit_price": "abc"},  # non-numeric: rejected, never raises
])
def test_non_limit_or_bad_limit_rejected(tmp_path, kw):
    book = FakeBook({"AAPL": _q(99.9, 100.1)})
    r = _run(_broker(tmp_path, book), _intent(**kw))
    assert r.status == OrderStatus.REJECTED
    assert r.error_message == "extended-hours orders must be LIMIT"
    assert book.calls == []


def test_no_quote_rejects_with_reason(tmp_path):
    r = _run(_broker(tmp_path, FakeBook(reasons={"AAPL": "ext_stale_quote"})), _intent())
    assert r.status == OrderStatus.REJECTED
    assert r.error_message == "Extended-hours quote unavailable: ext_stale_quote"


def test_quote_book_exception_fails_closed(tmp_path):
    class Boom:
        def get(self, s, *, not_before=None, wait_seconds=None):
            raise RuntimeError("boom")

    r = _run(_broker(tmp_path, Boom()), _intent())
    assert r.status == OrderStatus.REJECTED
    assert "Extended-hours quote unavailable" in r.error_message


def test_real_book_stale_quote_rejected(tmp_path):
    book = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75,
                             fetch=lambda s: _row(99.9, 100.1, PRE_NOW - timedelta(seconds=400)),
                             clock=lambda: PRE_NOW)
    r = _run(_broker(tmp_path, book), _intent())
    assert r.status == OrderStatus.REJECTED
    assert r.error_message == f"Extended-hours quote unavailable: {eq.EXT_STALE_QUOTE}"


def test_real_book_quote_from_before_session_start_rejected(tmp_path, _clock):
    # 04:02 ET: a 03:59 ET print is only 180 s old but predates the session.
    now = datetime(2026, 11, 30, 4, 2, tzinfo=_ET).astimezone(timezone.utc)
    _clock.now = now
    book = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75,
                             fetch=lambda s: _row(99.9, 100.1, now - timedelta(seconds=180)),
                             clock=lambda: now)
    r = _run(_broker(tmp_path, book), _intent())
    assert r.status == OrderStatus.REJECTED
    assert r.error_message == f"Extended-hours quote unavailable: {eq.EXT_STALE_QUOTE}"


def test_real_book_spread_too_wide_rejected(tmp_path):
    book = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75,
                             fetch=lambda s: _row(99.0, 101.0, PRE_NOW - timedelta(seconds=10)),
                             clock=lambda: PRE_NOW)
    r = _run(_broker(tmp_path, book), _intent(limit_price=102.0))
    assert r.status == OrderStatus.REJECTED
    assert r.error_message == f"Extended-hours quote unavailable: {eq.EXT_SPREAD_TOO_WIDE}"


def test_real_book_fresh_quote_fills(tmp_path):
    book = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75,
                             fetch=lambda s: _row(99.9, 100.1, PRE_NOW - timedelta(seconds=10)),
                             clock=lambda: PRE_NOW)
    r = _run(_broker(tmp_path, book), _intent())
    assert r.status == OrderStatus.FILLED and r.filled_avg_price == 100.1


@pytest.mark.parametrize("session", ["overnight", "PRE", "", 1])
def test_unknown_session_rejected(tmp_path, session):
    book = FakeBook({"AAPL": _q(99.9, 100.1)})
    r = _run(_broker(tmp_path, book), _intent(session=session))
    assert r.status == OrderStatus.REJECTED
    assert r.error_message == f"unknown order session '{session}'"
    assert book.calls == []


def test_session_mismatch_with_wall_clock_rejected(tmp_path, _clock):
    book = FakeBook({"AAPL": _q(99.9, 100.1)})
    r = _run(_broker(tmp_path, book), _intent(session="post"))  # clock is pre-market
    assert r.status == OrderStatus.REJECTED
    assert r.error_message == "extended-hours 'post' order outside its session (session now: pre)"
    _clock.now = datetime(2026, 11, 30, 21, 0, tzinfo=_ET).astimezone(timezone.utc)
    r2 = _run(_broker(tmp_path, book, "b2"), _intent(session="post"))
    assert r2.status == OrderStatus.REJECTED
    assert "session now: closed" in r2.error_message
    assert book.calls == []


def test_regular_session_reading_rejects_extended_intent(tmp_path, monkeypatch, _clock):
    monkeypatch.setattr("shared.market_hours.is_us_market_open_now", lambda now: True)
    _clock.now = datetime(2026, 11, 30, 11, 0, tzinfo=_ET).astimezone(timezone.utc)
    r = _run(_broker(tmp_path, FakeBook({"AAPL": _q(99.9, 100.1)})), _intent(session="pre"))
    assert r.status == OrderStatus.REJECTED
    assert "session now: regular" in r.error_message


def test_session_clock_failure_rejected(tmp_path, monkeypatch):
    def boom(now, **kw):
        raise RuntimeError("calendar")

    monkeypatch.setattr("shared.market_hours.paper_session", boom)
    r = _run(_broker(tmp_path, FakeBook({"AAPL": _q(99.9, 100.1)})), _intent())
    assert r.status == OrderStatus.REJECTED
    assert r.error_message.startswith("extended-hours session clock unavailable")


def test_unknown_session_window_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr("shared.market_hours.paper_session_window", lambda now, s: None)
    book = FakeBook({"AAPL": _q(99.9, 100.1)})
    r = _run(_broker(tmp_path, book), _intent())
    assert r.status == OrderStatus.REJECTED
    assert r.error_message == "extended-hours 'pre' session window unknown"
    assert book.calls == []


def test_no_injected_book_rejected(tmp_path):
    b = FMPPaperBroker(db_url=_db_url(tmp_path))
    r = _run(b, _intent())
    assert r.status == OrderStatus.REJECTED
    assert r.error_message == "extended-hours order without a shared quote book"
    assert b._quote_book is None  # no private book is built


def test_options_legs_with_extended_session_rejected(tmp_path):
    b = _broker(tmp_path, FakeBook({"AAPL": _q(99.9, 100.1)}))
    r = _run(b, _intent(legs=[{"symbol": "X", "price": 1.0}]))
    assert r.status == OrderStatus.REJECTED
    assert "not supported" in r.error_message


def test_quote_context_recorded_on_fill(tmp_path):
    book = FakeBook({"AAPL": _q(99.9, 100.1, age_s=42.0, bid_size=50.0, ask_size=40.0)})
    r = _run(_broker(tmp_path, book), _intent(qty=10.0))
    assert r.status == OrderStatus.FILLED
    assert r.quote_context == {
        "session": "pre", "bid": 99.9, "ask": 100.1, "bid_size": 50.0, "ask_size": 40.0,
        "quote_age_s": pytest.approx(42.0), "qty_over_touch_size": pytest.approx(0.25),
        "quote_ts": (PRE_NOW - timedelta(seconds=42.0)).isoformat(),
        "spread_bps": pytest.approx(0.2 / 100.0 * 1e4),
        "limit_price": 100.2, "fill_side": "ask",
    }
    assert "reject_reason" not in r.quote_context


def test_quote_context_unknown_size_is_none(tmp_path):
    book = FakeBook({"AAPL": _q(99.9, 100.1, ask_size=None)})
    r = _run(_broker(tmp_path, book), _intent())
    assert r.status == OrderStatus.FILLED
    assert r.quote_context["ask_size"] is None
    assert r.quote_context["qty_over_touch_size"] is None


def test_costs_have_no_spread_or_slippage_but_sell_fees(tmp_path):
    m = TieredCostModel()
    buy = m.calculate_cost("buy", 10, 100.0, "limit", None, spread_paid=True)
    assert buy["spread"] == 0.0 and buy["slippage"] == 0.0
    sell = m.calculate_cost("sell", 1000, 100.0, "limit", None, spread_paid=True)
    assert sell["spread"] == 0.0 and sell["sec_fee"] > 0 and sell["taf"] > 0
    b = _broker(tmp_path, FakeBook({"AAPL": _q(99.9, 100.1)}))
    with patch.object(b.cost_model, "calculate_cost", wraps=b.cost_model.calculate_cost) as spy:
        _run(b, _intent())
    assert spy.call_args.kwargs.get("spread_paid") is True


def test_order_kind_stored_for_fills(tmp_path, _clock):
    book = FakeBook({"AAPL": _q(99.9, 100.1)})
    b = _broker(tmp_path, book)
    _run(b, _intent(client_order_id="k_pre", session="pre"))
    _clock.now = POST_NOW
    book.quotes["AAPL"] = _q(99.9, 100.1, at=POST_NOW)
    _run(b, _intent(client_order_id="k_post", side=OrderSide.SELL, limit_price=99.0, session="post"))
    assert _kinds(b) == {"k_pre": "ext_pre", "k_post": "ext_post"}


def test_insufficient_funds_reject_row_carries_order_kind(tmp_path):
    # Unknown touch size: no cap, so the funds check rejects (see above).
    b = _broker(tmp_path, FakeBook({"AAPL": _q(99.9, 100.1, ask_size=None)}))
    r = _run(b, _intent(client_order_id="big", qty=1e9, limit_price=100.2))
    assert r.status == OrderStatus.REJECTED
    assert _kinds(b)["big"] == "ext_pre"


def test_session_none_and_regular_unchanged_vs_existing_path(tmp_path, monkeypatch):
    """Same fill/cost numbers as test_fmp_paper_broker's market-order path; the
    quote book is never consulted and no quote context is returned."""
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0)
    book = FakeBook({"AAPL": _q(1.0, 2.0)})
    for session in (None, "regular"):
        b = _broker(tmp_path, book, name=f"reg_{session}")
        cash0 = b.store.get_account().cash
        quote = [{"symbol": "AAPL", "price": 150.0, "marketCap": 2e12,
                  "timestamp": int(datetime.now(timezone.utc).timestamp())}]
        with patch("data.fmp_client.quote", return_value=quote):
            r = _run(b, _intent(order_type=OrderType.MARKET, limit_price=None, session=session))
        assert r.status == OrderStatus.FILLED and r.filled_avg_price == 150.0
        assert r.quote_context is None
        assert _kinds(b) == {"ext_1": None}
        expected = TieredCostModel().calculate_cost("buy", 10.0, 150.0, "market", 2e12)["total_dollars"]
        assert b.store.get_account().cash == pytest.approx(cash0 - 1500.0 - expected, rel=1e-9)
    assert book.calls == []


def test_filled_client_order_id_resubmit_is_noop(tmp_path):
    b = _broker(tmp_path, FakeBook({"AAPL": _q(99.9, 100.1)}))
    _run(b, _intent())
    cash1 = b.store.get_account().cash
    qty1 = [p.qty for p in b.store.get_open_positions()]
    _run(b, _intent())
    assert b.store.get_account().cash == cash1
    assert [p.qty for p in b.store.get_open_positions()] == qty1


# --- wave 2: machine-readable reject codes, timing, quote context -------------


def _code(r):
    assert r.status == OrderStatus.REJECTED
    assert isinstance(r.quote_context, dict)
    return r.quote_context["reject_reason"]


def test_reject_codes_static_paths(tmp_path, monkeypatch, _clock):
    book = FakeBook({"AAPL": _q(99.9, 100.1)})
    r = _run(_broker(tmp_path, book, "u"), _intent(session="overnight"))
    assert _code(r) == eq.EXT_UNKNOWN_SESSION and r.quote_context["session"] == "overnight"
    r = _run(_broker(tmp_path, book, "l"), _intent(legs=[{"symbol": "X", "price": 1.0}]))
    assert _code(r) == eq.EXT_MULTI_LEG
    r = _run(_broker(tmp_path, book, "m"), _intent(order_type=OrderType.MARKET, limit_price=None))
    assert _code(r) == eq.EXT_NOT_LIMIT and r.quote_context["session"] == "pre"
    r = _run(FMPPaperBroker(db_url=_db_url(tmp_path, "nb")), _intent())
    assert _code(r) == eq.EXT_NO_BOOK and r.quote_context["limit_price"] == 100.2
    r = _run(_broker(tmp_path, book, "ws"), _intent(session="post"))
    assert _code(r) == eq.EXT_WRONG_SESSION
    assert book.calls == []


def test_reject_code_clock_failed(tmp_path, monkeypatch):
    def boom(now, **kw):
        raise RuntimeError("calendar")

    monkeypatch.setattr("shared.market_hours.paper_session", boom)
    assert _code(_run(_broker(tmp_path, FakeBook()), _intent())) == eq.EXT_CLOCK_FAILED


def test_reject_code_window_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr("shared.market_hours.paper_session_window", lambda now, s: None)
    assert _code(_run(_broker(tmp_path, FakeBook()), _intent())) == eq.EXT_WINDOW_UNKNOWN


@pytest.mark.parametrize("reason", [eq.EXT_STALE_QUOTE, eq.EXT_NO_QUOTE, eq.EXT_FETCH_FAILED,
                                    eq.EXT_FMP_UNAVAILABLE, eq.EXT_SPREAD_TOO_WIDE])
def test_reject_code_is_the_book_reason(tmp_path, reason):
    r = _run(_broker(tmp_path, FakeBook(reasons={"AAPL": reason})), _intent())
    assert _code(r) == reason
    assert r.error_message == f"Extended-hours quote unavailable: {reason}"


def test_reject_code_book_exception(tmp_path):
    class Boom:
        def get(self, s, *, not_before=None, wait_seconds=None):
            raise RuntimeError("boom")

    assert _code(_run(_broker(tmp_path, Boom()), _intent())) == eq.EXT_FETCH_FAILED


def test_reject_code_not_marketable_carries_quote_fields(tmp_path):
    r = _run(_broker(tmp_path, FakeBook({"AAPL": _q(99.9, 100.5)})), _intent())
    assert _code(r) == eq.EXT_NOT_MARKETABLE
    assert "not marketable at ask" in r.error_message
    qc = r.quote_context
    assert qc["bid"] == 99.9 and qc["ask"] == 100.5 and qc["limit_price"] == 100.2
    assert qc["quote_age_s"] == pytest.approx(30.0)
    assert qc["spread_bps"] == pytest.approx(0.6 / 100.2 * 1e4)


@pytest.mark.parametrize("bid,ask", [
    (99.9, float("nan")), (99.9, float("inf")), (99.9, 0.0), (99.9, -1.0),
    (float("nan"), 100.1), (0.0, 100.1), (100.2, 100.1),
])
@pytest.mark.parametrize("side,limit", [(OrderSide.BUY, 1e6), (OrderSide.SELL, 0.01)])
def test_bad_bid_or_ask_slipping_past_book_rejected(tmp_path, bid, ask, side, limit):
    b = _broker(tmp_path, FakeBook({"AAPL": _q(bid, ask)}))
    r = _run(b, _intent(side=side, limit_price=limit))  # rejected before any fill
    assert _code(r) == eq.EXT_BAD_QUOTE
    assert r.filled_avg_price is None


def test_naive_quote_ts_gives_unknown_age(tmp_path):
    q = ExtQuote(symbol="AAPL", bid=99.9, ask=100.1, bid_size=100.0, ask_size=200.0,
                 ts=datetime(2026, 11, 30, 11, 59))  # naive
    r = _run(_broker(tmp_path, FakeBook({"AAPL": q})), _intent())
    assert r.status == OrderStatus.FILLED
    assert r.quote_context["quote_age_s"] is None and r.quote_context["quote_ts"] is None


def test_future_quote_ts_gives_unknown_age(tmp_path):
    r = _run(_broker(tmp_path, FakeBook({"AAPL": _q(99.9, 100.1, age_s=-20.0)})), _intent())
    assert r.status == OrderStatus.FILLED
    assert r.quote_context["quote_age_s"] is None


def test_quote_age_uses_post_fetch_clock(tmp_path, _clock):
    class SlowBook(FakeBook):
        def get(self, symbol, *, not_before=None, wait_seconds=None):
            out = super().get(symbol, not_before=not_before)
            _clock.now = PRE_NOW + timedelta(seconds=7)  # the fetch took 7 s
            return out

    r = _run(_broker(tmp_path, SlowBook({"AAPL": _q(99.9, 100.1, age_s=30.0)})), _intent())
    assert r.status == OrderStatus.FILLED
    assert r.quote_context["quote_age_s"] == pytest.approx(37.0)


def test_session_ending_during_fetch_rejected(tmp_path, _clock):
    pre_end = datetime(2026, 11, 30, 9, 30, tzinfo=_ET).astimezone(timezone.utc)
    _clock.now = pre_end - timedelta(seconds=2)

    class SlowBook(FakeBook):
        def get(self, symbol, *, not_before=None, wait_seconds=None):
            out = super().get(symbol, not_before=not_before)
            _clock.now = pre_end  # the window is [04:00, 09:30)
            return out

    book = SlowBook({"AAPL": _q(99.9, 100.1, at=pre_end)})
    r = _run(_broker(tmp_path, book), _intent())
    assert _code(r) == eq.EXT_WRONG_SESSION
    assert "ended while the quote was fetched" in r.error_message
    assert len(book.calls) == 1


def test_sell_fill_side_is_bid(tmp_path):
    b = _broker(tmp_path, FakeBook({"AAPL": _q(99.9, 100.1)}))
    assert _run(b, _intent(client_order_id="b1")).status == OrderStatus.FILLED
    r = _run(b, _intent(client_order_id="s1", side=OrderSide.SELL, limit_price=99.8))
    assert r.status == OrderStatus.FILLED
    assert r.quote_context["fill_side"] == "bid" and r.quote_context["limit_price"] == 99.8


def test_insufficient_funds_reject_carries_code(tmp_path):
    # Unknown touch size (and, under the root conftest stub, unknown ADV): no
    # participation cap, so the oversized order reaches the funds check. With a
    # known touch size it would partially fill instead
    # (tests/test_paper_volume_aware_fills.py).
    b = _broker(tmp_path, FakeBook({"AAPL": _q(99.9, 100.1, ask_size=None)}))
    r = _run(b, _intent(client_order_id="big", qty=1e9, limit_price=100.2))
    assert _code(r) == eq.EXT_INSUFFICIENT_FUNDS
    assert r.quote_context["ask"] == 100.1


def test_regular_rejections_carry_no_quote_context(tmp_path, monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0)
    b = _broker(tmp_path, FakeBook())
    with patch("data.fmp_client.quote", return_value=[]):
        r = _run(b, _intent(order_type=OrderType.MARKET, limit_price=None, session=None))
    assert r.status != OrderStatus.FILLED and r.quote_context is None


# -- PR-2: the fill's session and quote are persisted -------------------------

def test_quote_context_persisted_in_entry_snapshot_and_exit_context(tmp_path, _clock):
    import json

    book = FakeBook({"AAPL": _q(99.9, 100.1)})
    b = _broker(tmp_path, book)
    buy = _intent(client_order_id="pb1", strategy_id="main_pipeline")
    buy.decision_context = {"kind": "entry", "provenance": "signal_driven",
                            "key_indicators_json": json.dumps({"ATR": 1.5})}
    assert _run(b, buy).status == OrderStatus.FILLED
    con = sqlite3.connect(str(b.store.engine.url.database))
    try:
        (raw,) = con.execute("SELECT key_indicators_json FROM paper_entry_snapshots").fetchone()
    finally:
        con.close()
    ind = json.loads(raw)
    assert ind["ATR"] == 1.5, "the caller's indicators are kept"
    assert ind["session"] == "pre"
    assert ind["ext_quote"]["ask"] == 100.1 and ind["ext_quote"]["fill_side"] == "ask"

    _clock.now = POST_NOW
    book.quotes["AAPL"] = _q(99.9, 100.1, at=POST_NOW)
    sell = _intent(client_order_id="ps1", strategy_id="main_pipeline", side=OrderSide.SELL,
                   limit_price=99.8, session="post")
    sell.decision_context = {"kind": "exit", "close_reason": "signal_sell",
                             "exit_context_json": json.dumps({"signal": "SELL"})}
    assert _run(b, sell).status == OrderStatus.FILLED
    con = sqlite3.connect(str(b.store.engine.url.database))
    try:
        (raw,) = con.execute("SELECT exit_context_json FROM paper_closed_trades").fetchone()
    finally:
        con.close()
    ex = json.loads(raw)
    assert ex["signal"] == "SELL"
    assert ex["exit_session"] == "post"
    assert ex["ext_quote"]["bid"] == 99.9 and ex["ext_quote"]["fill_side"] == "bid"


def test_regular_fill_kwargs_unchanged_by_ext_tagging():
    from execution.fmp_paper_broker import _with_ext_session

    kw = {"close_reason": "x"}
    out = _with_ext_session(kw, {"session": "pre", "bid": 1.0}, None)
    assert kw == {"close_reason": "x"}, "input not mutated"
    assert "key_indicators_json" not in out, "no entry snapshot is created without an entry context"
    # No exit context was built (NULL = "context unavailable"): stays absent.
    assert "exit_context_json" not in out

    kw2 = {"close_reason": "x", "exit_context_json": json.dumps({"signal": "SELL"})}
    out2 = _with_ext_session(kw2, {"session": "pre", "bid": 1.0}, {"kind": "exit"})
    merged = json.loads(out2["exit_context_json"])
    assert merged["signal"] == "SELL" and merged["exit_session"] == "pre"

    # An opening BUY never gets an exit context.
    entry = _with_ext_session({}, {"session": "pre", "bid": 1.0}, {"kind": "entry"})
    assert "exit_context_json" not in entry
    assert json.loads(entry["key_indicators_json"])["session"] == "pre"


def test_regular_fill_with_known_session_is_tagged_regular(tmp_path, monkeypatch):
    """A regular-hours fill whose caller set session="regular" gets
    key_indicators_json["session"] = "regular" on its entry snapshot and
    exit_context_json["exit_session"] = "regular" on its close (a sleeve close
    that never builds an exit context gets one with just the session; a close
    whose build failed stays NULL); a fill with session None (manual / legacy
    callers) gets neither key."""
    import json
    import time as _time

    import data.fmp_client as fmp_client

    monkeypatch.setattr(fmp_client, "quote", lambda sym: [
        {"symbol": sym, "price": 100.0, "marketCap": 3e12, "timestamp": int(_time.time())}])
    b = FMPPaperBroker(db_url=_db_url(tmp_path, "reg"))

    def _order(coid, side, session, ctx):
        it = OrderIntent(strategy_id="main_pipeline", symbol="AAPL", side=side, qty=1.0,
                         order_type=OrderType.MARKET, client_order_id=coid, session=session)
        it.decision_context = ctx
        return _run(b, it)

    entry_ctx = {"kind": "entry", "provenance": "signal_driven",
                 "key_indicators_json": json.dumps({"ATR": 2.0})}
    exit_ctx = {"kind": "exit", "close_reason": "signal_sell"}
    r1 = _order("r_b1", OrderSide.BUY, "regular", dict(entry_ctx))
    assert r1.status == OrderStatus.FILLED and r1.quote_context is None
    r2 = _order("r_s1", OrderSide.SELL, "regular", dict(exit_ctx))
    assert r2.status == OrderStatus.FILLED
    # Legacy-style fills (session None): no session keys at all.
    assert _order("l_b1", OrderSide.BUY, None, dict(entry_ctx)).status == OrderStatus.FILLED
    assert _order("l_s1", OrderSide.SELL, None, dict(exit_ctx)).status == OrderStatus.FILLED
    # A regular close whose exit context build failed (key present, None).
    assert _order("n_b1", OrderSide.BUY, "regular", dict(entry_ctx)).status == OrderStatus.FILLED
    failed_ctx = {"kind": "exit", "close_reason": "atr_stop", "exit_context_json": None}
    assert _order("n_s1", OrderSide.SELL, "regular", failed_ctx).status == OrderStatus.FILLED

    con = sqlite3.connect(str(b.store.engine.url.database))
    try:
        snaps = [json.loads(r[0]) for r in con.execute(
            "SELECT key_indicators_json FROM paper_entry_snapshots ORDER BY rowid")]
        exits = [json.loads(r[0]) if r[0] else None for r in con.execute(
            "SELECT exit_context_json FROM paper_closed_trades ORDER BY rowid")]
    finally:
        con.close()
    assert snaps[0] == {"ATR": 2.0, "session": "regular"}
    # A sleeve-style close (no exit_context_json key at all) is still tagged.
    assert exits[0] == {"exit_session": "regular"}
    assert "session" not in snaps[1]
    assert exits[1] is None or "exit_session" not in exits[1]
    assert exits[2] is None, "a close whose exit context could not be built stays NULL"


def test_broker_quote_read_has_a_wait_cap_and_rejects_on_timeout(tmp_path):
    seen = {}

    class SlowBook(FakeBook):
        def get(self, symbol, *, not_before=None, wait_seconds=None):
            seen["wait"] = wait_seconds
            return None, eq.EXT_GET_TIMEOUT

    r = _run(_broker(tmp_path, SlowBook()), _intent())
    assert seen["wait"] == eq.FILL_QUOTE_WAIT_SECONDS
    assert _code(r) == eq.EXT_GET_TIMEOUT
    assert r.filled_avg_price is None
