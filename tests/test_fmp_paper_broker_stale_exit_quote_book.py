"""tests/test_fmp_paper_broker_stale_exit_quote_book.py

settings.PAPER_FILL_STALE_EXIT_QUOTE_BOOK_ENABLED (2026-11-25, default True).

In regular hours a thin name's FMP /quote can stay frozen for hours, so a
paper exit was rejected every cycle (2026-11-21..25: ``sell CRAC`` 8 times on
quotes 3.7-5.2 h old, with the yfinance fallback on: a thin name has no recent
trade either). A position-reducing order whose FMP quote is stale is now filled
at the real bid (SELL) / ask (BUY to cover) of an extended-hours quote book,
held to the book's own rules and to PAPER_FILL_MAX_QUOTE_AGE_SECONDS, before
the yfinance fallback. Entries keep the rejection.

The book here is the real ``ExtendedQuoteBook`` with an injected fetch and
clock, so its freshness / spread / session-floor rules are exercised, not mocked.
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
from execution.extended_quotes import ExtendedQuoteBook
from execution.fmp_paper_broker import FMPPaperBroker

# Tue 2026-11-24 15:00 UTC = 10:00 ET, a regular session (opened 09:30 ET = 14:30 UTC).
_NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
_OPEN = datetime(2026, 11, 24, 14, 30, tzinfo=timezone.utc)
_LATEST_TRADE = "data.market_data.YFinanceProvider.get_latest_trade"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0, raising=False)
    monkeypatch.setattr("settings.settings.PAPER_FILL_STALE_EXIT_QUOTE_BOOK_ENABLED", True, raising=False)
    monkeypatch.setattr("settings.settings.PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", False, raising=False)
    monkeypatch.setattr("execution.fmp_paper_broker._wall_clock_utc", lambda: _NOW)
    stale_quote_rejects.reset()
    yield
    stale_quote_rejects.reset()


def _db_url() -> str:
    return "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="stale_exit_book_"), "paper.db")


def _payload(bid=4.10, ask=4.12, age_s=20.0, bid_size=300, ask_size=200, now=_NOW):
    ts_ms = (now - timedelta(seconds=age_s)).timestamp() * 1000.0
    return [{"symbol": "CRAC", "bidPrice": bid, "askPrice": ask,
             "bidSize": bid_size, "askSize": ask_size, "timestamp": ts_ms}]


class _Fetch:
    def __init__(self, payload=None, exc=None):
        self.payload, self.exc, self.calls = payload, exc, 0

    def __call__(self, symbol):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.payload


def _book(fetch, **kw):
    kw.setdefault("max_age_seconds", 300.0)
    kw.setdefault("max_spread_bps", 75.0)
    return ExtendedQuoteBook(fetch=fetch, clock=lambda: _NOW, **kw)


def _broker(book, held_qty=5.0, strategy_id="main_pipeline"):
    broker = FMPPaperBroker(db_url=_db_url(), stale_exit_quote_book=book)
    if held_qty > 0:
        assert broker.store.apply_fill(
            client_order_id="seed_long", symbol="CRAC", side="buy", qty=held_qty,
            fill_price=5.0, strategy_id=strategy_id,
        )
    elif held_qty < 0:
        from data.paper_account_store import PaperPosition
        from db_config import session_scope

        with session_scope(broker.store.Session) as session:
            session.add(PaperPosition(symbol="CRAC", strategy_id=strategy_id, qty=held_qty, avg_entry_price=5.0))
    return broker


def _stale_fmp(age_s=4 * 3600, price=4.90):
    return [{"symbol": "CRAC", "price": price, "marketCap": 2e8, "timestamp": time.time() - age_s}]


def _submit(broker, coid="x1", side=OrderSide.SELL, qty=5.0, fmp=None, **intent_kw):
    intent = OrderIntent(
        strategy_id="main_pipeline", symbol="CRAC", side=side, qty=qty,
        order_type=intent_kw.pop("order_type", OrderType.MARKET), client_order_id=coid, **intent_kw,
    )
    with patch("data.fmp_client.quote", return_value=fmp if fmp is not None else _stale_fmp()):
        return asyncio.run(broker.submit_order(intent))


def _qty(broker):
    from data.paper_account_store import PaperPosition
    from db_config import session_scope

    with session_scope(broker.store.Session) as session:
        row = session.query(PaperPosition.qty).filter_by(symbol="CRAC", strategy_id="main_pipeline").first()
    return float(row[0]) if row else 0.0


# ── The rescue ──────────────────────────────────────────────────────────────


def test_default_is_on():
    from settings import Settings

    assert Settings.model_fields["PAPER_FILL_STALE_EXIT_QUOTE_BOOK_ENABLED"].default is True


def test_stale_sell_of_held_long_fills_at_the_book_bid():
    fetch = _Fetch(_payload(bid=4.10, ask=4.12, age_s=20))
    broker = _broker(_book(fetch))
    result = _submit(broker)
    assert result.status == OrderStatus.FILLED
    assert result.filled_avg_price == pytest.approx(4.10)  # the bid, not FMP's frozen 4.90
    assert _qty(broker) == pytest.approx(0.0)
    qc = result.quote_context
    assert qc["price_source"] == "stale_exit_quote_book"
    assert qc["session"] == "regular" and qc["fill_side"] == "bid"
    assert qc["bid"] == 4.10 and qc["ask"] == 4.12
    assert qc["quote_age_s"] == pytest.approx(20.0, abs=1)
    assert qc["spread_bps"] == pytest.approx((0.02 / 4.11) * 1e4)
    assert "old (max 900s)" in qc["fmp_quote_reason"]
    assert fetch.calls == 1


def test_buy_covering_a_held_short_fills_at_the_book_ask():
    broker = _broker(_book(_Fetch(_payload(bid=4.10, ask=4.12))), held_qty=-5.0)
    result = _submit(broker, side=OrderSide.BUY)
    assert result.status == OrderStatus.FILLED
    assert result.filled_avg_price == pytest.approx(4.12)
    assert result.quote_context["fill_side"] == "ask"
    assert _qty(broker) == pytest.approx(0.0)


def test_cost_model_is_told_the_spread_is_already_paid():
    broker = _broker(_book(_Fetch(_payload())))
    seen = {}
    real = broker.cost_model.calculate_cost

    def spy(**kw):
        seen.update(kw)
        return real(**kw)

    broker.cost_model.calculate_cost = spy
    assert _submit(broker).status == OrderStatus.FILLED
    assert seen.get("spread_paid") is True


def test_closed_trade_exit_context_records_the_quote(tmp_path):
    broker = _broker(_book(_Fetch(_payload(bid=4.10))))
    result = _submit(broker, decision_context={"kind": "exit", "close_reason": "RISK REDUCE"})
    assert result.status == OrderStatus.FILLED
    from data.paper_account_store import PaperClosedTrade
    from db_config import session_scope

    with session_scope(broker.store.Session) as session:
        row = session.query(PaperClosedTrade.exit_context_json).filter_by(symbol="CRAC").first()
    ctx = json.loads(row[0])
    assert ctx["exit_session"] == "regular"
    assert ctx["ext_quote"]["price_source"] == "stale_exit_quote_book"
    assert ctx["ext_quote"]["bid"] == 4.10


def test_a_rescued_exit_is_not_a_stuck_exit():
    broker = _broker(_book(_Fetch(_payload())))
    assert _submit(broker).status == OrderStatus.FILLED
    assert stale_quote_rejects.session_rejects() == []


def test_limit_sell_still_respects_its_limit_at_the_bid():
    broker = _broker(_book(_Fetch(_payload(bid=4.10))))
    result = _submit(broker, order_type=OrderType.LIMIT, limit_price=4.50)
    assert result.status == OrderStatus.REJECTED
    assert "not marketable" in result.error_message
    assert _qty(broker) == pytest.approx(5.0)


# ── Every fail-closed case leaves today's behavior ─────────────────────────


@pytest.mark.parametrize(
    "payload, why",
    [
        (_payload(age_s=400), "ext_stale_quote"),            # older than the book's 300 s
        (_payload(bid=4.00, ask=4.20), "ext_spread_too_wide"),  # ~488 bps
        (_payload(bid_size=0), "ext_no_quote"),             # no displayed bid
        ([], "ext_no_quote"),
        (_payload(bid=4.20, ask=4.10), "ext_bad_quote"),    # crossed
    ],
)
def test_unusable_book_quote_keeps_the_reject_and_says_why(payload, why):
    broker = _broker(_book(_Fetch(payload)))
    result = _submit(broker)
    assert result.status == OrderStatus.REJECTED
    assert result.error_message.startswith("Stale quote")
    assert f"quote book: {why}" in result.error_message
    assert _qty(broker) == pytest.approx(5.0)
    (row,) = stale_quote_rejects.session_rejects()
    assert f"quote book: {why}" in row["reason"]


def test_quote_printed_before_todays_open_is_not_used():
    # Fresh by age (book max raised) but printed at 09:20 ET, before the open.
    pre_open = _OPEN - timedelta(minutes=10)
    payload = _payload(age_s=(_NOW - pre_open).total_seconds())
    broker = _broker(_book(_Fetch(payload), max_age_seconds=3600.0))
    result = _submit(broker)
    assert result.status == OrderStatus.REJECTED
    assert "quote book: ext_stale_quote" in result.error_message


def test_book_age_is_also_held_to_the_fill_age_limit(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 60.0, raising=False)
    broker = _broker(_book(_Fetch(_payload(age_s=120))))  # fresh for the book (300 s), not for 60 s
    result = _submit(broker)
    assert result.status == OrderStatus.REJECTED
    assert "quote book: ext_stale_quote" in result.error_message


def test_fetch_error_keeps_the_reject():
    broker = _broker(_book(_Fetch(exc=RuntimeError("timeout")), max_fetch_attempts=1))
    result = _submit(broker)
    assert result.status == OrderStatus.REJECTED
    assert "quote book: ext_fetch_failed" in result.error_message


def test_book_that_raises_keeps_the_reject():
    class _Boom:
        def get(self, *a, **k):
            raise RuntimeError("boom")

    broker = _broker(_Boom())
    result = _submit(broker)
    assert result.status == OrderStatus.REJECTED
    assert "quote book: ext_fetch_failed" in result.error_message


def test_holiday_has_no_session_floor_so_no_rescue(monkeypatch):
    thanksgiving = datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("execution.fmp_paper_broker._wall_clock_utc", lambda: thanksgiving)
    fetch = _Fetch(_payload(now=thanksgiving))
    broker = _broker(_book(fetch))
    result = _submit(broker)
    assert result.status == OrderStatus.REJECTED
    assert "quote book: ext_window_unknown" in result.error_message
    assert fetch.calls == 0


def test_setting_off_is_exactly_the_old_reject(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_STALE_EXIT_QUOTE_BOOK_ENABLED", False, raising=False)
    fetch = _Fetch(_payload())
    broker = _broker(_book(fetch))
    result = _submit(broker)
    assert result.status == OrderStatus.REJECTED
    assert "quote book" not in result.error_message
    assert fetch.calls == 0


def test_no_book_is_exactly_the_old_reject():
    broker = _broker(None)
    result = _submit(broker)
    assert result.status == OrderStatus.REJECTED
    assert "quote book" not in result.error_message


# ── Entries never use it ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "side, held, qty",
    [
        (OrderSide.BUY, 0.0, 5.0),   # entry
        (OrderSide.BUY, 5.0, 5.0),   # add to a long
        (OrderSide.SELL, 5.0, 6.0),  # sells through zero
        (OrderSide.SELL, 0.0, 5.0),  # nothing held
    ],
)
def test_non_reducing_orders_never_touch_the_book(side, held, qty):
    fetch = _Fetch(_payload())
    broker = _broker(_book(fetch), held_qty=held)
    result = _submit(broker, side=side, qty=qty)
    assert result.status == OrderStatus.REJECTED
    assert "quote book" not in result.error_message
    assert fetch.calls == 0


# ── Order with the yfinance fallback ───────────────────────────────────────


def test_book_is_tried_before_yfinance(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", True, raising=False)
    broker = _broker(_book(_Fetch(_payload(bid=4.10))))
    with patch(_LATEST_TRADE) as latest:
        result = _submit(broker)
    assert result.status == OrderStatus.FILLED
    assert result.filled_avg_price == pytest.approx(4.10)
    latest.assert_not_called()


def test_yfinance_still_used_when_the_book_has_nothing(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", True, raising=False)
    broker = _broker(_book(_Fetch(_payload(age_s=400))))
    trade = (4.12, datetime.now(timezone.utc) - timedelta(seconds=30))
    with patch(_LATEST_TRADE, return_value=trade):
        result = _submit(broker)
    assert result.status == OrderStatus.FILLED
    assert result.filled_avg_price == pytest.approx(4.12)
    assert result.quote_context is None  # a yfinance fill carries no book quote


def test_fresh_fmp_quote_never_consults_the_book():
    fetch = _Fetch(_payload())
    broker = _broker(_book(fetch))
    result = _submit(broker, fmp=_stale_fmp(age_s=10, price=4.95))
    assert result.status == OrderStatus.FILLED
    assert result.filled_avg_price == pytest.approx(4.95)
    assert fetch.calls == 0


# Wiring (main_pipeline's regular-hours broker gets a private book, none when
# the setting is off) is pinned in tests/test_execute_broker_orders_extended.py.
