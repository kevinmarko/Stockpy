"""tests/test_fmp_paper_broker_stale_bid_ask_fallback.py

Branch paper-stale-exit-bid-ask (follow-up to #1430,
docs/known_issues/paper_stale_quote_reject_log_spam_2026_11.md).

When the FMP /quote for a regular-session paper order is stale (older than
PAPER_FILL_MAX_QUOTE_AGE_SECONDS, or of unknown age) and the cycle's shared
ExtendedQuoteBook holds a FRESH bid/ask for the symbol (same age rule),
FMPPaperBroker prices the order off the book: a SELL at the bid, a BUY at the
ask, the cost model applied once with spread_paid, the fill tagged
price_source "bid_ask_fallback" with the quote age. No fresh book -> rejected
exactly as before.

Before/after fixtures from the operator's 2026-11-21..25 log:
* ``sell CRAC`` with a 4-hour-old FMP quote: before = REJECTED (stuck exit),
  after = FILLED at the bid.
* ``buy NTDOY`` with a 950 s-old FMP quote: before = REJECTED, after = FILLED
  at the ask.
* No fresh book -> REJECTED, before and after.
"""
import asyncio
import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from execution import stale_quote_rejects
from execution.broker_base import OrderIntent, OrderSide, OrderStatus, OrderType
from execution.extended_quotes import EXT_STALE_QUOTE, ExtQuote
from execution.fmp_paper_broker import (
    BID_ASK_FALLBACK_SOURCE,
    FMPPaperBroker,
    _with_fill_source,
)


# A regular-session moment on a trading day (Tue 2026-11-24 11:00 ET): the
# fallback's session floor (today's 09:30 ET open) depends on the calendar.
NOW = datetime(2026, 11, 24, 16, 0, tzinfo=timezone.utc)
REGULAR_OPEN = datetime(2026, 11, 24, 14, 30, tzinfo=timezone.utc)
THANKSGIVING = datetime(2026, 11, 26, 16, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr("execution.fmp_paper_broker._wall_clock_utc", lambda: NOW)
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0, raising=False)
    monkeypatch.setattr("settings.settings.PAPER_FILL_STALE_QUOTE_BOOK_FALLBACK_ENABLED", True, raising=False)
    # The yfinance fallback stays off: these tests are about the book only.
    monkeypatch.setattr("settings.settings.PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", False, raising=False)
    stale_quote_rejects.reset()
    yield
    stale_quote_rejects.reset()


def _db_url() -> str:
    return "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="fmp_paper_bidask_"), "paper.db")


class _Book:
    """A stand-in for the cycle's ExtendedQuoteBook: ``get`` returns a fixed
    verdict and records its calls."""

    def __init__(self, quote=None, reason=None, raises=None):
        self.quote, self.reason, self.raises = quote, reason, raises
        self.calls = []

    def get(self, symbol, *, not_before=None, wait_seconds=None):
        self.calls.append((symbol, not_before, wait_seconds))
        if self.raises is not None:
            raise self.raises
        return (self.quote, None) if self.quote is not None else (None, self.reason or EXT_STALE_QUOTE)


def _quote(symbol, bid, ask, age_s=30.0, bid_size=500.0, ask_size=400.0):
    return ExtQuote(
        symbol=symbol, bid=bid, ask=ask, bid_size=bid_size, ask_size=ask_size,
        ts=NOW - timedelta(seconds=age_s),
    )


def _fmp(symbol, price, age_s):
    row = {"symbol": symbol, "price": price, "marketCap": 2.0e9}
    if age_s is not None:
        row["timestamp"] = time.time() - age_s
    return [row]


def _broker(book=None, *, symbol=None, held=0.0, strategy_id="main_pipeline"):
    broker = FMPPaperBroker(db_url=_db_url(), quote_book=book)
    if held > 0:
        assert broker.store.apply_fill(
            client_order_id=f"seed_{symbol}", symbol=symbol, side="buy", qty=held,
            fill_price=5.0, strategy_id=strategy_id,
        )
    return broker


def _intent(coid, symbol, side, qty, *, order_type=OrderType.MARKET, limit=None, session="regular",
            decision_context=None):
    it = OrderIntent(
        strategy_id="main_pipeline", symbol=symbol, side=side, qty=qty,
        order_type=order_type, limit_price=limit, client_order_id=coid,
        decision_context=decision_context,
    )
    it.session = session
    return it


def _submit(broker, intent, fmp_rows):
    with patch("data.fmp_client.quote", return_value=fmp_rows):
        return asyncio.run(broker.submit_order(intent))


def _qty(broker, symbol, strategy_id="main_pipeline"):
    from data.paper_account_store import PaperPosition
    from db_config import session_scope

    with session_scope(broker.store.Session) as session:
        row = session.query(PaperPosition.qty).filter_by(symbol=symbol, strategy_id=strategy_id).first()
    return float(row[0]) if row else 0.0


CRAC_FMP_AGE = 4 * 3600.0  # inside the log's 3.7-5.2 h range


class TestBeforeAfterFixtures:
    def test_stuck_crac_sell_before_is_rejected(self):
        """Before: no fresh bid/ask -> the exit is rejected (stuck)."""
        broker = _broker(None, symbol="CRAC", held=10.0)
        res = _submit(broker, _intent("crac_before", "CRAC", OrderSide.SELL, 10.0),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.REJECTED
        assert res.error_message.startswith("Stale quote")
        assert _qty(broker, "CRAC") == pytest.approx(10.0)

    def test_stuck_crac_sell_after_fills_at_the_bid(self):
        book = _Book(_quote("CRAC", bid=4.90, ask=4.94, age_s=30.0))
        broker = _broker(book, symbol="CRAC", held=10.0)
        res = _submit(broker, _intent("crac_after", "CRAC", OrderSide.SELL, 10.0),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.FILLED
        assert res.filled_avg_price == pytest.approx(4.90)   # the bid, not the stale 5.10
        assert _qty(broker, "CRAC") == pytest.approx(0.0)
        qc = res.quote_context
        assert qc["price_source"] == BID_ASK_FALLBACK_SOURCE == "bid_ask_fallback"
        assert qc["fill_side"] == "bid"
        assert qc["quote_age_s"] == pytest.approx(30.0, abs=5.0)
        assert qc["fmp_quote_age_s"] == pytest.approx(CRAC_FMP_AGE, abs=5.0)
        assert "old" in qc["fmp_stale_reason"]
        assert book.calls and book.calls[0][0] == "CRAC"

    def test_ntdoy_buy_950s_quote_after_fills_at_the_ask(self):
        book = _Book(_quote("NTDOY", bid=15.00, ask=15.04, age_s=20.0))
        broker = _broker(book)
        res = _submit(broker, _intent("ntdoy_after", "NTDOY", OrderSide.BUY, 10.0),
                      _fmp("NTDOY", 15.02, 950.0))
        assert res.status == OrderStatus.FILLED
        assert res.filled_avg_price == pytest.approx(15.04)  # the ask
        assert res.quote_context["fill_side"] == "ask"
        assert _qty(broker, "NTDOY") == pytest.approx(10.0)

    def test_ntdoy_buy_950s_quote_before_is_rejected(self):
        broker = _broker(None)
        res = _submit(broker, _intent("ntdoy_before", "NTDOY", OrderSide.BUY, 10.0),
                      _fmp("NTDOY", 15.02, 950.0))
        assert res.status == OrderStatus.REJECTED
        assert "950s old" in res.error_message or "old (max 900s)" in res.error_message

    @pytest.mark.parametrize("book", [
        _Book(None, reason=EXT_STALE_QUOTE),                      # the book has nothing fresh
        _Book(None, reason="ext_no_quote"),
        _Book(raises=RuntimeError("book down")),                  # a raising book
        _Book(_quote("CRAC", bid=4.90, ask=4.94, age_s=1200.0)),  # older than the 900 s rule
        _Book(_quote("CRAC", bid=4.95, ask=4.90)),                # crossed
    ])
    def test_no_fresh_book_rejects_as_before(self, book):
        broker = _broker(book, symbol="CRAC", held=10.0)
        res = _submit(broker, _intent("crac_nobook", "CRAC", OrderSide.SELL, 10.0),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.REJECTED
        assert res.error_message.startswith("Stale quote")
        assert res.quote_context is None
        assert _qty(broker, "CRAC") == pytest.approx(10.0)
        assert stale_quote_rejects.count("CRAC", "sell") == 1   # #1430 telemetry unchanged

    def test_unknown_fmp_age_also_uses_the_book(self):
        book = _Book(_quote("CRAC", bid=4.90, ask=4.94))
        broker = _broker(book, symbol="CRAC", held=10.0)
        res = _submit(broker, _intent("crac_nots", "CRAC", OrderSide.SELL, 10.0),
                      _fmp("CRAC", 5.10, None))
        assert res.status == OrderStatus.FILLED
        assert res.quote_context["fmp_quote_age_s"] is None   # unknown, never invented
        assert res.quote_context["fmp_stale_reason"] == "quote has no timestamp"


class TestFreshFmpUnchanged:
    def test_fresh_fmp_quote_never_consults_the_book(self):
        book = _Book(_quote("NTDOY", bid=15.00, ask=15.04))
        broker = _broker(book)
        res = _submit(broker, _intent("ntdoy_fresh", "NTDOY", OrderSide.BUY, 10.0),
                      _fmp("NTDOY", 15.02, 30.0))
        assert res.status == OrderStatus.FILLED
        assert res.filled_avg_price == pytest.approx(15.02)
        assert res.quote_context is None
        assert book.calls == []


class TestLimitOrders:
    def test_limit_sell_bounds_but_never_sets_the_fill(self):
        book = _Book(_quote("CRAC", bid=4.90, ask=4.94))
        broker = _broker(book, symbol="CRAC", held=10.0)
        res = _submit(broker, _intent("crac_lim_ok", "CRAC", OrderSide.SELL, 10.0,
                                      order_type=OrderType.LIMIT, limit=4.80),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.FILLED
        assert res.filled_avg_price == pytest.approx(4.90)   # the bid, not the 4.80 limit

    def test_limit_sell_above_the_bid_is_not_marketable(self):
        book = _Book(_quote("CRAC", bid=4.90, ask=4.94))
        broker = _broker(book, symbol="CRAC", held=10.0)
        # 5.00 would have been marketable against the stale 5.10 FMP price.
        res = _submit(broker, _intent("crac_lim_no", "CRAC", OrderSide.SELL, 10.0,
                                      order_type=OrderType.LIMIT, limit=5.00),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.REJECTED
        assert "not marketable" in res.error_message
        assert _qty(broker, "CRAC") == pytest.approx(10.0)

    def test_limit_buy_bounded_by_the_ask(self):
        book = _Book(_quote("NTDOY", bid=15.00, ask=15.04))
        ok = _submit(_broker(book), _intent("nt_lim_ok", "NTDOY", OrderSide.BUY, 5.0,
                                            order_type=OrderType.LIMIT, limit=15.10),
                     _fmp("NTDOY", 15.02, 950.0))
        assert ok.status == OrderStatus.FILLED and ok.filled_avg_price == pytest.approx(15.04)
        no = _submit(_broker(book), _intent("nt_lim_no", "NTDOY", OrderSide.BUY, 5.0,
                                            order_type=OrderType.LIMIT, limit=15.03),
                     _fmp("NTDOY", 15.02, 950.0))
        assert no.status == OrderStatus.REJECTED and "not marketable" in no.error_message


class TestCostModelOnce:
    def test_spread_paid_so_the_spread_is_not_double_counted(self):
        from execution.cost_model import TieredCostModel

        book = _Book(_quote("CRAC", bid=4.90, ask=4.94))
        broker = _broker(book, symbol="CRAC", held=10.0)
        with patch.object(TieredCostModel, "calculate_cost", autospec=True,
                          side_effect=TieredCostModel.calculate_cost) as spy:
            res = _submit(broker, _intent("crac_cost", "CRAC", OrderSide.SELL, 10.0),
                          _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.FILLED
        assert spy.call_count == 1
        kwargs = spy.call_args.kwargs
        assert kwargs["spread_paid"] is True
        assert kwargs["price"] == pytest.approx(4.90)
        costs = TieredCostModel().calculate_cost(
            side="sell", shares=10.0, price=4.90, order_type="market",
            market_cap=2.0e9, spread_paid=True,
        )
        assert costs["spread"] == 0.0 and costs["slippage"] == 0.0

    def test_normal_fresh_fill_keeps_the_modelled_spread(self):
        from execution.cost_model import TieredCostModel

        broker = _broker(_Book(None))
        with patch.object(TieredCostModel, "calculate_cost", autospec=True,
                          side_effect=TieredCostModel.calculate_cost) as spy:
            _submit(broker, _intent("nt_cost_fresh", "NTDOY", OrderSide.BUY, 1.0),
                    _fmp("NTDOY", 15.02, 30.0))
        assert "spread_paid" not in spy.call_args.kwargs


class TestEntryDriftBound:
    def test_entry_far_from_the_sized_price_is_rejected(self):
        # 15.50 vs the stale 15.00 it was sized on: 333 bps > 100 bps.
        book = _Book(_quote("NTDOY", bid=15.45, ask=15.50))
        broker = _broker(book)
        res = _submit(broker, _intent("nt_drift", "NTDOY", OrderSide.BUY, 5.0),
                      _fmp("NTDOY", 15.00, 950.0))
        assert res.status == OrderStatus.REJECTED
        assert res.error_message.startswith("Stale quote")
        assert _qty(broker, "NTDOY") == 0.0

    def test_exit_is_not_drift_bounded(self):
        # The bid fell 20 % from the 4-hour-old FMP print: the exit still fills.
        book = _Book(_quote("CRAC", bid=4.08, ask=4.10))
        broker = _broker(book, symbol="CRAC", held=10.0)
        res = _submit(broker, _intent("crac_drift", "CRAC", OrderSide.SELL, 10.0),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.FILLED
        assert res.filled_avg_price == pytest.approx(4.08)
        assert res.quote_context["drift_bps"] == pytest.approx(2000.0, rel=1e-3)


class TestStaleRejectTelemetry:
    def test_fallback_fill_clears_the_stuck_exit_entry(self):
        # Two cycles reject (no fresh book), the third fills off the book.
        broker = _broker(None, symbol="CRAC", held=10.0)
        for i in range(2):
            res = _submit(broker, _intent(f"crac_stuck_{i}", "CRAC", OrderSide.SELL, 10.0),
                          _fmp("CRAC", 5.10, CRAC_FMP_AGE))
            assert res.status == OrderStatus.REJECTED
        assert stale_quote_rejects.count("CRAC", "sell") == 2
        assert [r["symbol"] for r in stale_quote_rejects.stuck_exits(["CRAC"])] == ["CRAC"]

        broker._quote_book = _Book(_quote("CRAC", bid=4.90, ask=4.94))
        res = _submit(broker, _intent("crac_unstuck", "CRAC", OrderSide.SELL, 10.0),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.FILLED
        assert stale_quote_rejects.count("CRAC", "sell") == 0
        assert stale_quote_rejects.stuck_exits(["CRAC"]) == []

    def test_clear_only_touches_its_own_symbol_and_side(self):
        stale_quote_rejects.record("CRAC", "sell", quote_age_seconds=1.0, reason="r")
        stale_quote_rejects.record("CRAC", "buy", quote_age_seconds=1.0, reason="r")
        stale_quote_rejects.record("NTDOY", "sell", quote_age_seconds=1.0, reason="r")
        assert stale_quote_rejects.clear("crac", OrderSide.SELL) is True
        assert stale_quote_rejects.clear("CRAC", "sell") is False
        assert stale_quote_rejects.count("CRAC", "buy") == 1
        assert stale_quote_rejects.count("NTDOY", "sell") == 1


class TestLedgerRecordsTheSource:
    def test_with_fill_source_entry_and_exit(self):
        ctx = {"price_source": "bid_ask_fallback", "bid": 4.9, "quote_age_s": 30.0}
        entry = _with_fill_source({}, ctx, {"kind": "entry"})
        ki = json.loads(entry["key_indicators_json"])
        assert ki["fill_price_source"] == "bid_ask_fallback"
        assert ki["fallback_quote"] == {"bid": 4.9, "quote_age_s": 30.0}
        assert "exit_context_json" not in entry

        exit_ = _with_fill_source({"exit_context_json": json.dumps({"exit_session": "regular"})},
                                  ctx, {"kind": "exit", "exit_context_json": "{}"})
        ec = json.loads(exit_["exit_context_json"])
        assert ec["exit_session"] == "regular" and ec["fill_price_source"] == "bid_ask_fallback"

        # An exit context that failed to build (None) stays None: "unavailable".
        kept = _with_fill_source({"exit_context_json": None}, ctx,
                                 {"kind": "exit", "exit_context_json": None})
        assert kept["exit_context_json"] is None

    def test_with_fill_source_never_raises(self):
        assert _with_fill_source({"a": 1}, None, {"kind": "entry"}) == {"a": 1}

    def test_sleeve_style_exit_gets_a_fresh_exit_context(self):
        book = _Book(_quote("CRAC", bid=4.90, ask=4.94))
        broker = _broker(book, symbol="CRAC", held=10.0)
        res = _submit(broker, _intent("crac_ctx", "CRAC", OrderSide.SELL, 10.0,
                                      decision_context={"kind": "exit", "close_reason": "signal"}),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.FILLED
        from data.paper_account_store import PaperClosedTrade as PaperTrade
        from db_config import session_scope

        with session_scope(broker.store.Session) as session:
            rows = [r[0] for r in session.query(PaperTrade.exit_context_json).all()]
        ctxs = [json.loads(r) for r in rows if r]
        assert any(c.get("fill_price_source") == "bid_ask_fallback"
                   and c["fallback_quote"]["fill_side"] == "bid" for c in ctxs)


class TestExtendedPathUnchanged:
    def test_extended_intent_never_reads_fmp_quote(self, monkeypatch):
        """Pre/post intents already price off the book; the stale-FMP fallback
        never applies to them (no /quote call at all)."""
        import execution.fmp_paper_broker as fpb

        book = _Book(_quote("NTDOY", bid=15.00, ask=15.04))
        broker = _broker(book)
        # Outside any extended session -> the extended path rejects before
        # touching /quote; the point is that /quote is never read.
        monkeypatch.setattr(fpb, "_wall_clock_utc",
                            lambda: datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc))
        with patch("data.fmp_client.quote") as q:
            res = asyncio.run(broker.submit_order(_intent(
                "nt_ext", "NTDOY", OrderSide.BUY, 1.0, order_type=OrderType.LIMIT,
                limit=15.10, session="pre")))
        q.assert_not_called()
        assert res.status == OrderStatus.REJECTED
        assert (res.quote_context or {}).get("price_source") is None


class TestKillSwitch:
    def test_default_is_on(self):
        from settings import Settings

        assert Settings.model_fields["PAPER_FILL_STALE_QUOTE_BOOK_FALLBACK_ENABLED"].default is True

    def test_setting_off_rejects_as_before_without_touching_the_book(self, monkeypatch):
        monkeypatch.setattr("settings.settings.PAPER_FILL_STALE_QUOTE_BOOK_FALLBACK_ENABLED", False)
        book = _Book(_quote("CRAC", bid=4.90, ask=4.94))
        broker = _broker(book, symbol="CRAC", held=10.0)
        res = _submit(broker, _intent("crac_off", "CRAC", OrderSide.SELL, 10.0),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.REJECTED
        assert "quote book" not in res.error_message   # no rescue attempted
        assert book.calls == []
        assert _qty(broker, "CRAC") == pytest.approx(10.0)

    def test_env_allowlisted_and_documented(self):
        from shared.env_io import ALLOWED_KEYS

        assert "PAPER_FILL_STALE_QUOTE_BOOK_FALLBACK_ENABLED" in ALLOWED_KEYS
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, ".env.example")) as fh:
            assert "PAPER_FILL_STALE_QUOTE_BOOK_FALLBACK_ENABLED=true" in fh.read()


class TestSessionFloor:
    def test_book_is_asked_for_quotes_since_todays_regular_open(self):
        book = _Book(_quote("CRAC", bid=4.90, ask=4.94))
        broker = _broker(book, symbol="CRAC", held=10.0)
        res = _submit(broker, _intent("crac_floor", "CRAC", OrderSide.SELL, 10.0),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.FILLED
        assert book.calls[0][1] == REGULAR_OPEN

    def test_real_book_rejects_a_pre_open_print(self):
        """A pre-market print (09:25 ET) is fresh enough by age, but it was
        stamped before today's open: the real book calls it stale."""
        from execution.extended_quotes import ExtendedQuoteBook

        now = datetime(2026, 11, 24, 14, 32, tzinfo=timezone.utc)  # 09:32 ET
        printed = datetime(2026, 11, 24, 14, 25, tzinfo=timezone.utc)
        payload = [{"symbol": "CRAC", "bidPrice": 4.90, "askPrice": 4.92, "bidSize": 3,
                    "askSize": 2, "timestamp": printed.timestamp() * 1000}]
        book = ExtendedQuoteBook(max_age_seconds=900, max_spread_bps=75,
                                 fetch=lambda s: payload, clock=lambda: now)
        broker = _broker(book, symbol="CRAC", held=10.0)
        with patch("execution.fmp_paper_broker._wall_clock_utc", lambda: now):
            res = _submit(broker, _intent("crac_preopen", "CRAC", OrderSide.SELL, 10.0),
                          _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.REJECTED
        assert res.error_message.endswith("; quote book: ext_stale_quote")

    def test_real_book_fills_a_print_after_the_open(self):
        from execution.extended_quotes import ExtendedQuoteBook

        now = datetime(2026, 11, 24, 14, 40, tzinfo=timezone.utc)
        printed = datetime(2026, 11, 24, 14, 39, tzinfo=timezone.utc)
        payload = [{"symbol": "CRAC", "bidPrice": 4.90, "askPrice": 4.92, "bidSize": 3,
                    "askSize": 2, "timestamp": printed.timestamp() * 1000}]
        book = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75,
                                 fetch=lambda s: payload, clock=lambda: now)
        broker = _broker(book, symbol="CRAC", held=10.0)
        with patch("execution.fmp_paper_broker._wall_clock_utc", lambda: now):
            res = _submit(broker, _intent("crac_postopen", "CRAC", OrderSide.SELL, 10.0),
                          _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.FILLED
        assert res.filled_avg_price == pytest.approx(4.90)
        assert res.quote_context["quote_age_s"] == pytest.approx(60.0)

    def test_holiday_fails_closed(self, monkeypatch):
        monkeypatch.setattr("execution.fmp_paper_broker._wall_clock_utc", lambda: THANKSGIVING)
        book = _Book(_quote("CRAC", bid=4.90, ask=4.94))
        broker = _broker(book, symbol="CRAC", held=10.0)
        res = _submit(broker, _intent("crac_holiday", "CRAC", OrderSide.SELL, 10.0),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.REJECTED
        assert res.error_message.endswith("; quote book: ext_window_unknown")
        assert book.calls == []

    def test_unknown_calendar_fails_closed(self, monkeypatch):
        import shared.market_hours as mh

        monkeypatch.setattr(mh, "paper_session_window", lambda now, s: None)
        book = _Book(_quote("CRAC", bid=4.90, ask=4.94))
        broker = _broker(book, symbol="CRAC", held=10.0)
        res = _submit(broker, _intent("crac_nocal", "CRAC", OrderSide.SELL, 10.0),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.REJECTED
        assert "quote book: ext_window_unknown" in res.error_message
        assert book.calls == []


class TestRejectReasonSuffix:
    @pytest.mark.parametrize("book,why", [
        (_Book(None, reason="ext_no_quote"), "ext_no_quote"),
        (_Book(raises=RuntimeError("down")), "ext_fetch_failed"),
        (_Book(_quote("CRAC", bid=4.95, ask=4.90)), "ext_bad_quote"),
        (_Book(_quote("CRAC", bid=4.90, ask=4.94, age_s=1200.0)), "ext_stale_quote"),
    ])
    def test_why_the_book_could_not_rescue_is_in_the_reason(self, book, why):
        broker = _broker(book, symbol="CRAC", held=10.0)
        res = _submit(broker, _intent("crac_why", "CRAC", OrderSide.SELL, 10.0),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.REJECTED
        assert res.error_message.endswith(f"; quote book: {why}")
        # ...and so in the #1430 tally / paper_stuck_exits.
        (row,) = stale_quote_rejects.stuck_exits(["CRAC"])
        assert row["reason"].endswith(f"; quote book: {why}")

    def test_entry_drift_reason(self):
        book = _Book(_quote("NTDOY", bid=15.45, ask=15.50))
        res = _submit(_broker(book), _intent("nt_drift_why", "NTDOY", OrderSide.BUY, 5.0),
                      _fmp("NTDOY", 15.00, 950.0))
        assert res.error_message.endswith("; quote book: entry_drift")

    def test_no_book_no_suffix(self):
        res = _submit(_broker(None, symbol="CRAC", held=10.0),
                      _intent("crac_nosfx", "CRAC", OrderSide.SELL, 10.0),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert "quote book" not in res.error_message


class TestExitSpreadCap:
    """Batch 2 review: an EXIT priced off the quote book may cross the wider
    exit spread (PAPER_EXT_EXIT_MAX_SPREAD_BPS, 300) that #1466 gave exits in
    the extended sessions; an ENTRY keeps the strict cap
    (PAPER_EXT_MAX_SPREAD_BPS, 75). The real case: held CRAC, FMP quote 4 h
    old, book 5.00 / 5.075 (149 bps) -> was REJECTED "ext_spread_too_wide"."""

    @staticmethod
    def _book(bid, ask, *, printed=None, now=NOW):
        from execution.extended_quotes import ExtendedQuoteBook

        printed = printed or (now - timedelta(seconds=20))
        payload = [{"symbol": "CRAC", "bidPrice": bid, "askPrice": ask, "bidSize": 300,
                    "askSize": 200, "timestamp": printed.timestamp() * 1000}]
        return ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, max_exit_spread_bps=300,
                                 fetch=lambda s: payload, clock=lambda: now)

    def test_exit_at_149_bps_fills_at_the_bid(self):
        broker = _broker(self._book(5.00, 5.075), symbol="CRAC", held=10.0)
        res = _submit(broker, _intent("crac_wide_exit", "CRAC", OrderSide.SELL, 10.0),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.FILLED, res.error_message
        assert res.filled_avg_price == pytest.approx(5.00)
        assert res.quote_context["price_source"] == BID_ASK_FALLBACK_SOURCE
        assert res.quote_context["exit_spread_cap"] is True
        assert res.quote_context["spread_bps"] == pytest.approx(148.88, abs=0.05)
        assert _qty(broker, "CRAC") == pytest.approx(0.0)

    def test_exit_inside_the_entry_cap_is_not_tagged(self):
        broker = _broker(self._book(5.00, 5.02), symbol="CRAC", held=10.0)
        res = _submit(broker, _intent("crac_tight_exit", "CRAC", OrderSide.SELL, 10.0),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.FILLED
        assert "exit_spread_cap" not in res.quote_context

    def test_exit_above_the_exit_cap_rejects(self):
        broker = _broker(self._book(5.00, 5.20), symbol="CRAC", held=10.0)  # ~392 bps
        res = _submit(broker, _intent("crac_too_wide", "CRAC", OrderSide.SELL, 10.0),
                      _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.REJECTED
        assert res.error_message.endswith("; quote book: ext_spread_too_wide")
        assert _qty(broker, "CRAC") == pytest.approx(10.0)

    def test_entry_at_149_bps_still_rejects(self):
        broker = _broker(self._book(5.00, 5.075))
        res = _submit(broker, _intent("crac_wide_entry", "CRAC", OrderSide.BUY, 10.0),
                      _fmp("CRAC", 5.07, CRAC_FMP_AGE))
        assert res.status == OrderStatus.REJECTED
        assert res.error_message.endswith("; quote book: ext_spread_too_wide")

    def test_an_add_to_a_held_long_is_an_entry(self):
        broker = _broker(self._book(5.00, 5.075), symbol="CRAC", held=10.0)
        res = _submit(broker, _intent("crac_wide_add", "CRAC", OrderSide.BUY, 5.0),
                      _fmp("CRAC", 5.07, CRAC_FMP_AGE))
        assert res.status == OrderStatus.REJECTED
        assert res.error_message.endswith("; quote book: ext_spread_too_wide")

    def test_the_0930_floor_still_applies_to_a_wide_exit(self):
        """A pre-open print at an exit-usable spread is still stale."""
        now = datetime(2026, 11, 24, 14, 32, tzinfo=timezone.utc)  # 09:32 ET
        printed = datetime(2026, 11, 24, 14, 25, tzinfo=timezone.utc)  # 09:25 ET
        book = self._book(5.00, 5.075, printed=printed, now=now)
        broker = _broker(book, symbol="CRAC", held=10.0)
        with patch("execution.fmp_paper_broker._wall_clock_utc", lambda: now):
            res = _submit(broker, _intent("crac_wide_preopen", "CRAC", OrderSide.SELL, 10.0),
                          _fmp("CRAC", 5.10, CRAC_FMP_AGE))
        assert res.status == OrderStatus.REJECTED
        assert res.error_message.endswith("; quote book: ext_stale_quote")


class TestHungBookFetchWaitsOnce:
    """Batch 2 review: a hung /aftermarket-quote costs ONE fill wait per
    symbol per cycle, not one per order (main loop, then each sleeve)."""

    def test_second_order_does_not_wait_again(self, monkeypatch):
        import threading

        from execution import extended_quotes as eq
        from execution.extended_quotes import ExtendedQuoteBook

        monkeypatch.setattr(eq, "FILL_QUOTE_WAIT_SECONDS", 0.2)
        release = threading.Event()
        calls = []

        def _hang(sym):
            calls.append(sym)
            release.wait(5.0)
            return []

        book = ExtendedQuoteBook(max_age_seconds=300, max_spread_bps=75, fetch=_hang,
                                 clock=lambda: NOW)
        try:
            b1 = _broker(book, symbol="CRAC", held=10.0)
            b2 = _broker(book, symbol="CRAC", held=10.0, strategy_id="main_pipeline")
            t0 = time.monotonic()
            r1 = _submit(b1, _intent("hang1", "CRAC", OrderSide.SELL, 10.0), _fmp("CRAC", 5.1, CRAC_FMP_AGE))
            t1 = time.monotonic()
            r2 = _submit(b2, _intent("hang2", "CRAC", OrderSide.SELL, 10.0), _fmp("CRAC", 5.1, CRAC_FMP_AGE))
            t2 = time.monotonic()
        finally:
            release.set()
        assert r1.error_message.endswith("; quote book: ext_get_timeout")
        assert r2.error_message.endswith("; quote book: ext_get_timeout")
        assert t1 - t0 >= 0.2
        assert t2 - t1 < 0.2, "the second order waited on the same hung fetch again"
        assert calls == ["CRAC"]
