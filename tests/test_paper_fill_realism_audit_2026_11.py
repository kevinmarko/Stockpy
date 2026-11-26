"""Regression tests for the 2026-11 paper fill realism audit fixes.

Findings: .claude/paper_fill_realism_audit_2026_11_findings.md. Each class
fails on the code before its fix (base 3c8ac6c) and passes after:

* F1 TestShortProceedsReserved -- open stock-short proceeds are not free cash
  (docs/known_issues/paper_short_proceeds_spendable_2026_11.md).
* F2 TestFilledRetryReturnsStoredFill -- a FILLED client_order_id resubmitted
  to the broker returns the stored fill
  (docs/known_issues/paper_filled_retry_repriced_2026_11.md).
* F3 TestMultiLegLimitBoundsFill -- a multi-leg LIMIT books at the legs' net
  price (docs/known_issues/paper_multileg_limit_sets_price_2026_11.md).
* F4 TestMultiLegNoFabricatedLegPrice -- a leg without a price rejects
  (docs/known_issues/paper_multileg_fabricated_leg_price_2026_11.md).

Sync tests driving the async broker with asyncio.run() (no async plugin in
this repo). File-backed SQLite: the broker runs store I/O in worker threads.
"""
import asyncio
import os
import tempfile
from unittest.mock import patch

import pytest

from execution.broker_base import OrderIntent, OrderSide, OrderStatus, OrderType
from execution.fmp_paper_broker import FMPPaperBroker


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch):
    # Fixture quotes carry no timestamp; the stale-quote rule is not under test.
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0.0, raising=False)
    # Never bridge fixture trades into a transactions ledger.
    monkeypatch.setattr(
        "settings.settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", False, raising=False
    )


def _broker(cash: float = 100_000.0) -> FMPPaperBroker:
    url = "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="paper_audit_"), "paper.db")
    broker = FMPPaperBroker(db_url=url)
    broker.store.reset_account(cash)
    return broker


def _quote(price: float):
    return [{"symbol": "X", "price": price, "marketCap": 2e12}]


def _intent(**kw) -> OrderIntent:
    d = dict(
        strategy_id="main_pipeline", symbol="X", side=OrderSide.BUY, qty=100.0,
        order_type=OrderType.MARKET, client_order_id="c1",
    )
    d.update(kw)
    return OrderIntent(**d)


def _submit(broker, intent, price):
    with patch("data.fmp_client.quote", return_value=_quote(price)):
        return asyncio.run(broker.submit_order(intent))


# ---------------------------------------------------------------------------
# F1
# ---------------------------------------------------------------------------
class TestShortProceedsReserved:
    def _short_100k(self, broker):
        res = _submit(
            broker,
            _intent(strategy_id="fwd/x", symbol="SPY", side=OrderSide.SELL, qty=1000.0,
                    client_order_id="short1", allow_short=True),
            100.0,
        )
        assert res.status == OrderStatus.FILLED
        return res

    def test_long_cannot_spend_short_proceeds(self):
        broker = _broker()
        self._short_100k(broker)
        cash = broker.store.get_account().cash
        assert cash > 199_000  # proceeds were credited (equity unchanged)
        # Before the fix this $199k BUY filled: 3.00x gross on ~1x equity.
        res = _submit(broker, _intent(symbol="Y", qty=1990.0, client_order_id="b1"), 100.0)
        assert res.status == OrderStatus.REJECTED
        # Free cash (cash less the $100k proceeds) still buys.
        res = _submit(broker, _intent(symbol="Y", qty=990.0, client_order_id="b2"), 100.0)
        assert res.status == OrderStatus.FILLED

    def test_second_short_cannot_reuse_first_shorts_proceeds_as_collateral(self):
        broker = _broker()
        self._short_100k(broker)
        res = _submit(
            broker,
            _intent(strategy_id="fwd/y", symbol="QQQ", side=OrderSide.SELL, qty=1000.0,
                    client_order_id="short2", allow_short=True),
            100.0,
        )
        assert res.status == OrderStatus.REJECTED

    def test_buying_power_excludes_short_proceeds(self):
        broker = _broker()
        self._short_100k(broker)
        with patch("pilots.price_provider.get_latest_prices", return_value={"SPY": 100.0}):
            acct = broker.store.get_account()
            acct2, _ = broker.store.get_account_and_positions()
        assert acct.buying_power == pytest.approx(acct.cash - 100_000.0)
        assert acct2.buying_power == pytest.approx(acct.buying_power)
        assert acct.equity == pytest.approx(acct.cash - 100_000.0)  # equity is unchanged

    def test_covering_the_short_still_uses_its_proceeds(self):
        broker = _broker()
        self._short_100k(broker)
        # Spend most of the free cash on a long; the reserved proceeds stay.
        assert _submit(broker, _intent(symbol="Y", qty=900.0, client_order_id="b3"), 100.0).status == OrderStatus.FILLED
        # The cover (buy-to-close) is checked against cash_balance, not free
        # cash: the short's own proceeds pay for it (here at a $1,000 loss).
        res = _submit(
            broker,
            _intent(strategy_id="fwd/x", symbol="SPY", side=OrderSide.BUY, qty=1000.0,
                    client_order_id="cover1"),
            101.0,
        )
        assert res.status == OrderStatus.FILLED
        acct = broker.store.get_account()
        assert acct.buying_power == pytest.approx(acct.cash)  # nothing reserved anymore

    def test_no_short_means_buying_power_is_cash(self):
        broker = _broker()
        _submit(broker, _intent(qty=10.0, client_order_id="l1"), 100.0)
        acct = broker.store.get_account()
        assert acct.buying_power == pytest.approx(acct.cash)


# ---------------------------------------------------------------------------
# F2
# ---------------------------------------------------------------------------
class TestFilledRetryReturnsStoredFill:
    def test_retry_after_the_quote_moved_returns_the_original_fill(self):
        broker = _broker()
        first = _submit(broker, _intent(client_order_id="dup1"), 100.0)
        assert first.status == OrderStatus.FILLED and first.filled_avg_price == 100.0
        cash_after_first = broker.store.get_account().cash
        # Before the fix: FILLED @ 105.0 (a price the ledger never had).
        retry = _submit(broker, _intent(client_order_id="dup1"), 105.0)
        assert retry.status == OrderStatus.FILLED
        assert retry.filled_avg_price == 100.0
        assert retry.filled_qty == 100.0
        assert broker.store.get_account().cash == pytest.approx(cash_after_first)

    def test_retry_emits_no_second_fill_event(self):
        broker = _broker()
        _submit(broker, _intent(client_order_id="dup2"), 100.0)
        _submit(broker, _intent(client_order_id="dup2"), 105.0)
        assert broker.stream_queue.qsize() == 1  # was 2

    def test_retry_with_a_stale_quote_is_not_reported_rejected(self, monkeypatch):
        broker = _broker()
        _submit(broker, _intent(client_order_id="dup3"), 100.0)
        monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0, raising=False)
        stale = [{"symbol": "X", "price": 106.0, "marketCap": 2e12, "timestamp": 1}]
        with patch("data.fmp_client.quote", return_value=stale) as q:
            retry = asyncio.run(broker.submit_order(_intent(client_order_id="dup3")))
        # Before the fix: REJECTED "Stale quote" for an order that is FILLED.
        assert retry.status == OrderStatus.FILLED and retry.filled_avg_price == 100.0
        q.assert_not_called()

    def test_a_rejected_id_is_still_retried(self):
        broker = _broker(cash=1_000.0)
        assert _submit(broker, _intent(client_order_id="r1"), 100.0).status == OrderStatus.REJECTED
        broker.store.reset_account(100_000.0)
        assert _submit(broker, _intent(client_order_id="r1"), 100.0).status == OrderStatus.FILLED


# ---------------------------------------------------------------------------
# F3 / F4 (multi-leg options branch)
# ---------------------------------------------------------------------------
_LONG = "XYZ 2026-12-18 $100 CALL"
_SHORT = "XYZ 2026-12-18 $105 CALL"
_COMMISSION_2_LEGS = 0.65 * 2  # per contract per leg, 1 contract


def _multi_leg(broker, legs, limit, coid="m1"):
    intent = OrderIntent(
        strategy_id="opt", symbol="XYZ", side=OrderSide.BUY, qty=1.0,
        order_type=OrderType.LIMIT, limit_price=limit, client_order_id=coid, legs=legs,
    )
    with patch("pilots.price_provider.get_latest_prices", return_value={}):
        cash0 = broker.store.get_account().cash
        res = asyncio.run(broker.submit_order(intent))
        cash1 = broker.store.get_account().cash
    return res, cash1 - cash0


class TestMultiLegLimitBoundsFill:
    def test_debit_books_at_the_net_not_the_limit(self):
        broker = _broker()
        legs = [{"symbol": _LONG, "side": "buy", "price": 3.0},
                {"symbol": _SHORT, "side": "sell", "price": 1.0}]
        res, cash_delta = _multi_leg(broker, legs, limit=2.50)
        assert res.status == OrderStatus.FILLED
        # Before the fix: 2.50 and -251.30.
        assert res.filled_avg_price == pytest.approx(2.00)
        assert cash_delta == pytest.approx(-(200.0 + _COMMISSION_2_LEGS))

    def test_credit_books_at_the_net_not_the_limit(self):
        broker = _broker()
        legs = [{"symbol": _LONG, "side": "sell", "price": 2.5},
                {"symbol": _SHORT, "side": "buy", "price": 1.0}]
        res, cash_delta = _multi_leg(broker, legs, limit=1.20)
        assert res.status == OrderStatus.FILLED
        # Before the fix: 1.20 and +118.70.
        assert res.filled_avg_price == pytest.approx(1.50)
        assert cash_delta == pytest.approx(150.0 - _COMMISSION_2_LEGS)

    def test_unmarketable_limit_still_rejects(self):
        broker = _broker()
        legs = [{"symbol": _LONG, "side": "buy", "price": 3.0},
                {"symbol": _SHORT, "side": "sell", "price": 1.0}]
        res, cash_delta = _multi_leg(broker, legs, limit=1.90)
        assert res.status == OrderStatus.REJECTED
        assert cash_delta == 0.0


class TestMultiLegNoFabricatedLegPrice:
    def test_leg_without_a_price_rejects_instead_of_borrowing_the_limit(self):
        broker = _broker()
        legs = [{"symbol": _LONG, "side": "buy"}, {"symbol": _SHORT, "side": "sell"}]
        res, cash_delta = _multi_leg(broker, legs, limit=2.00)
        # Before the fix: FILLED @ 2.00 from two invented 1.00 legs, cash -201.30.
        assert res.status == OrderStatus.REJECTED
        assert "missing price for option leg" in (res.error_message or "").lower()
        assert cash_delta == 0.0

    def test_one_priced_one_unpriced_leg_rejects(self):
        broker = _broker()
        legs = [{"symbol": _LONG, "side": "buy", "price": 3.0}, {"symbol": _SHORT, "side": "sell"}]
        res, cash_delta = _multi_leg(broker, legs, limit=2.50)
        assert res.status == OrderStatus.REJECTED
        assert cash_delta == 0.0

    def test_bid_ask_fields_still_price_a_leg(self):
        broker = _broker()
        legs = [{"symbol": _LONG, "side": "buy", "ask": 3.0}, {"symbol": _SHORT, "side": "sell", "bid": 1.0}]
        res, _ = _multi_leg(broker, legs, limit=2.50)
        assert res.status == OrderStatus.FILLED
        assert res.filled_avg_price == pytest.approx(2.00)


# ---------------------------------------------------------------------------
# P5 (follow-up): the account snapshot says when equity holds a cost mark
# ---------------------------------------------------------------------------
class TestAccountSnapshotMarkIsEstimated:
    def _held(self):
        broker = _broker()
        assert _submit(broker, _intent(qty=10.0, client_order_id="p5"), 100.0).status == OrderStatus.FILLED
        return broker

    def test_flag_set_when_a_position_has_no_live_mark(self):
        broker = self._held()
        with patch("data.paper_account_store._fetch_stock_prices", return_value={}):
            acct = broker.store.get_account()
            acct2, positions = broker.store.get_account_and_positions()
        assert acct.mark_is_estimated is True
        assert acct2.mark_is_estimated is True
        assert all(p.mark_is_estimated for p in positions)

    def test_flag_clear_when_every_position_is_marked(self):
        broker = self._held()
        with patch("data.paper_account_store._fetch_stock_prices", return_value={"X": 101.0}):
            acct = broker.store.get_account()
            acct2, _ = broker.store.get_account_and_positions()
        assert acct.mark_is_estimated is False
        assert acct2.mark_is_estimated is False

    def test_flat_account_is_not_estimated(self):
        acct = _broker().store.get_account()
        assert acct.mark_is_estimated is False
