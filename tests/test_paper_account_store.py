import sqlite3
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from data.paper_account_store import PaperAccountStore, PaperClosedTrade, PaperOrder, PaperPosition
from db_config import session_scope
from execution.broker_base import OrderStatus
from settings import settings

# We will use an in-memory SQLite DB for tests
TEST_DB_URL = "sqlite:///:memory:"

@pytest.fixture(autouse=True)
def _starting_cash_100k(monkeypatch):
    """These tests are calibrated on a $100k paper account; the field default
    became $1M on 2026-11-25 (pinned by test_starting_cash_default_is_1m)."""
    monkeypatch.setattr(settings, "FMP_PAPER_STARTING_CASH", 100000.0)


def test_starting_cash_default_is_1m():
    from settings import Settings

    assert Settings.model_fields["FMP_PAPER_STARTING_CASH"].default == 1_000_000.0


@pytest.fixture
def store():
    # Use write mode to create tables in memory
    s = PaperAccountStore(db_url=TEST_DB_URL)
    yield s
    
@pytest.fixture
def readonly_store(tmp_path):
    # Use a non-existent file in a temporary directory
    db_file = tmp_path / "missing.db"
    s = PaperAccountStore(db_url=f"sqlite:///{db_file}", readonly=True)
    yield s

def test_paper_account_creation(store):
    account = store.get_account()
    # settings.FMP_PAPER_STARTING_CASH (pinned to $100k by the autouse fixture)
    assert account.cash == 100000.0
    assert account.equity == account.cash

def test_apply_fill_buy_and_sell(store):
    # Mocked so this test never depends on real network reachability --
    # get_account()/get_open_positions() call _fetch_stock_prices to
    # mark open positions to market.
    with patch("data.paper_account_store._fetch_stock_prices", return_value={'AAPL': 150.0}):
        # Buy 10 AAPL at 150
        initial_cash = store.get_account().cash
        success = store.apply_fill("client_order_1", "AAPL", "buy", 10.0, 150.0, 5.0)
        assert success is True

        account = store.get_account()
        assert account.cash == initial_cash - (1500.0 + 5.0)

        positions = store.get_open_positions()
        assert len(positions) == 1
        assert positions[0].symbol == "AAPL"
        assert positions[0].qty == 10.0
        assert positions[0].avg_entry_price == 150.0

        # Sell 5 AAPL at 160
        success = store.apply_fill("client_order_2", "AAPL", "sell", 5.0, 160.0, 5.0)
        assert success is True

        account = store.get_account()
        assert account.cash == initial_cash - 1505.0 + (800.0 - 5.0)

        positions = store.get_open_positions()
        assert len(positions) == 1
        assert positions[0].qty == 5.0
        assert positions[0].avg_entry_price == 150.0

def test_sell_full_position_removes_it(store):
    with patch("data.paper_account_store._fetch_stock_prices", return_value={}):
        store.apply_fill("client_order_5", "AAPL", "buy", 10.0, 150.0, 0.0)
        success = store.apply_fill("client_order_6", "AAPL", "sell", 10.0, 150.0, 0.0)
        assert success is True
        assert store.get_open_positions() == []

def test_insufficient_funds(store):
    success = store.apply_fill("client_order_3", "TSLA", "buy", 10000.0, 1000.0, 0.0)
    assert success is False
    # Check rejection order is recorded
    orders = store.get_orders()
    assert len(orders) == 1
    assert orders[0].status == OrderStatus.REJECTED

def test_sell_full_position_with_float_drift_succeeds(store):
    """A full-position sell where pos.qty has drifted to
    12.499999999999998 (float noise) for a requested qty=12.5 must succeed,
    not be wrongly rejected by an exact `<` comparison (Finding 28)."""
    with patch("data.paper_account_store._fetch_stock_prices", return_value={}):
        # Buy in three fractional chunks so the summed qty carries the same
        # kind of float noise a real fill sequence would produce.
        store.apply_fill("drift_buy_1", "AAPL", "buy", 4.166666666666666, 150.0, 0.0)
        store.apply_fill("drift_buy_2", "AAPL", "buy", 4.166666666666666, 150.0, 0.0)
        store.apply_fill("drift_buy_3", "AAPL", "buy", 4.166666666666666, 150.0, 0.0)

        success = store.apply_fill("drift_sell", "AAPL", "sell", 12.5, 150.0, 0.0)
        assert success is True
        assert store.get_open_positions() == []

        orders = store.get_orders()
        sell_order = next(o for o in orders if o.client_order_id == "drift_sell")
        assert sell_order.status == OrderStatus.FILLED


def test_insufficient_inventory(store):
    success = store.apply_fill("client_order_4", "AAPL", "sell", 100.0, 150.0, 0.0)
    assert success is False
    orders = store.get_orders()
    assert len(orders) == 1
    assert orders[0].status == OrderStatus.REJECTED

def test_readonly_degradation(readonly_store):
    # Should not crash, just return empty/0
    account = readonly_store.get_account()
    assert account.cash == 0.0
    
    pos = readonly_store.get_open_positions()
    assert len(pos) == 0
    
    orders = readonly_store.get_orders()
    assert len(orders) == 0

def test_reset_account_readonly(tmp_path):
    from data.paper_account_store import PaperAccountStore
    # Explicit isolated db_url (matches the readonly_store fixture above) --
    # create_readonly_db_engine legitimately rejects ":memory:" (this
    # repo's autouse _isolate_paper_and_transactions_db_in_tests fixture's
    # default for an omitted db_url), and this test's intent is only to
    # verify the readonly-mode guard raises, not to exercise any real query
    # against a populated DB, so a nonexistent file path is fine.
    db_file = tmp_path / "readonly_reset.db"
    store = PaperAccountStore(db_url=f"sqlite:///{db_file}", readonly=True)
    with pytest.raises(RuntimeError, match="Cannot reset account in readonly mode"):
        store.reset_account()

def test_reset_account_clears_data(tmp_path):
    import os
    from settings import settings
    from data.paper_account_store import PaperAccountStore
    db_path = tmp_path / "test_reset.db"
    store = PaperAccountStore(f"sqlite:///{db_path}")
    
    # Needs to ensure table exists and can apply fill
    store.apply_fill("123", "AAPL", "buy", 10, 150.0, 0.0)
    
    # Reset
    store.reset_account()
    
    assert len(store.get_open_positions()) == 0
    assert len(store.get_orders()) == 0
    account = store.get_account()
    assert account.cash == settings.FMP_PAPER_STARTING_CASH


def test_reset_account_with_custom_starting_cash(tmp_path):
    from settings import settings
    from data.paper_account_store import PaperAccountStore
    db_path = tmp_path / "test_reset_custom_cash.db"
    store = PaperAccountStore(f"sqlite:///{db_path}")

    store.apply_fill("custom_cash_1", "AAPL", "buy", 10, 150.0, 0.0)

    # Reset with an explicit override -- must NOT fall back to
    # settings.FMP_PAPER_STARTING_CASH.
    custom_cash = 25000.0
    store.reset_account(starting_cash=custom_cash)

    assert len(store.get_open_positions()) == 0
    assert len(store.get_orders()) == 0
    account = store.get_account()
    assert account.cash == custom_cash
    assert account.cash != settings.FMP_PAPER_STARTING_CASH

    # Reset again with no argument -- must fall back to the default.
    store.apply_fill("custom_cash_2", "MSFT", "buy", 5, 300.0, 0.0)
    store.reset_account()

    assert len(store.get_open_positions()) == 0
    assert len(store.get_orders()) == 0
    account = store.get_account()
    assert account.cash == settings.FMP_PAPER_STARTING_CASH


def test_apply_multi_leg_debit_spread_fill(store):
    """Multi-leg debit spread fills atomically, deducting net debit + commission,
    and creating long and short leg positions."""
    initial_cash = store.get_account().cash

    legs = [
        {"symbol": "AAPL 2026-09-18 $150.00 CALL", "side": "buy", "qty": 2.0, "fill_price": 250.0},
        {"symbol": "AAPL 2026-09-18 $155.00 CALL", "side": "sell", "qty": 2.0, "fill_price": 100.0},
    ]
    # Net debit: (2.50 - 1.00) * 100 * 2 = $300.00 debit. Commission: 0.65 * 2 * 2 = $2.60
    commission = 2.60
    net_debit = 300.0
    net_cash_impact = -(net_debit + commission)

    success = store.apply_multi_leg_fill(
        client_order_id="multi_order_1",
        symbol="AAPL",
        strategy_name="Bull Call Spread",
        contracts=2,
        legs=legs,
        net_cash_impact=net_cash_impact,
        commission_and_fees=commission,
    )
    assert success is True

    acc = store.get_account()
    assert acc.cash == initial_cash + net_cash_impact

    positions = store.get_open_positions()
    assert len(positions) == 2

    long_pos = next(p for p in positions if "$150.00" in p.symbol)
    short_pos = next(p for p in positions if "$155.00" in p.symbol)

    assert long_pos.qty == 2.0
    assert short_pos.qty == -2.0

    # Orders check: parent + 2 legs recorded
    orders = store.get_orders()
    assert len(orders) == 3
    parent = next(o for o in orders if o.client_order_id == "multi_order_1")
    assert parent.status == OrderStatus.FILLED


def test_apply_multi_leg_credit_spread_fill(store):
    """Multi-leg credit spread fills atomically, adding net credit - commission,
    and creating short and long leg positions."""
    initial_cash = store.get_account().cash

    legs = [
        {"symbol": "AAPL 2026-09-18 $145.00 PUT", "side": "sell", "qty": 1.0, "fill_price": 200.0},
        {"symbol": "AAPL 2026-09-18 $140.00 PUT", "side": "buy", "qty": 1.0, "fill_price": 80.0},
    ]
    # Net credit: (2.00 - 0.80) * 100 * 1 = $120.00 credit. Commission: 0.65 * 1 * 2 = $1.30
    commission = 1.30
    net_credit = 120.0
    net_cash_impact = net_credit - commission
    # Max risk collateral: (145 - 140 - 1.20) * 100 = $380.00
    collateral = 380.0

    success = store.apply_multi_leg_fill(
        client_order_id="credit_order_1",
        symbol="AAPL",
        strategy_name="Bull Put Spread",
        contracts=1,
        legs=legs,
        net_cash_impact=net_cash_impact,
        commission_and_fees=commission,
        collateral_required=collateral,
    )
    assert success is True

    acc = store.get_account()
    assert acc.cash == initial_cash + net_cash_impact

    positions = store.get_open_positions()
    assert len(positions) == 2
    short_put = next(p for p in positions if "$145.00" in p.symbol)
    assert short_put.qty == -1.0


def test_apply_multi_leg_insufficient_cash(store):
    """Order is rejected if account cash is insufficient for the debit or collateral."""
    legs = [
        {"symbol": "AAPL 2026-09-18 $150.00 CALL", "side": "buy", "qty": 1000.0, "fill_price": 500.0},
    ]
    success = store.apply_multi_leg_fill(
        client_order_id="too_big_order",
        symbol="AAPL",
        strategy_name="Call",
        contracts=1000,
        legs=legs,
        net_cash_impact=-1000000.0,
        commission_and_fees=1000.0,
    )
    assert success is False

    orders = store.get_orders()
    assert len(orders) == 1
    assert orders[0].status == OrderStatus.REJECTED


def test_settle_expired_options(store):
    """Expired options are settled at intrinsic value and removed from open positions."""
    from datetime import date
    # Add an in-the-money Call option that expired in the past
    store.apply_fill(
        client_order_id="expired_call_order",
        symbol="AAPL 2023-01-20 $150.00 CALL",
        side="buy",
        qty=2.0,
        fill_price=5.0,
        status="FILLED",
    )
    # Add an out-of-the-money Put option that expired in the past
    store.apply_fill(
        client_order_id="expired_put_order",
        symbol="AAPL 2023-01-20 $100.00 PUT",
        side="buy",
        qty=1.0,
        fill_price=2.0,
        status="FILLED",
    )


    class MockQuote:
        price = 160.0

    class MockMarketProvider:
        def get_latest_quote(self, ticker):
            return MockQuote()

        def get_quotes_batch(self, symbols):
            # Mirrors MarketDataProvider.get_quotes_batch()'s real contract
            # (settle_expired_options was migrated to call this instead of
            # get_latest_quote() per symbol -- F6,
            # docs/module_efficiency_redundancy_audit.md).
            return {s.upper(): MockQuote() for s in symbols}

    # Settle with current date in 2024 (past expiration)
    settled = store.settle_expired_options(
        market_provider=MockMarketProvider(),
        current_date=date(2024, 1, 1),
    )

    assert len(settled) == 2
    call_settle = next(s for s in settled if s["option_type"] == "CALL")
    assert call_settle["intrinsic_per_share"] == 10.0  # 160 - 150
    assert call_settle["cash_settlement"] == 2000.0  # 10.0 * 2 * 100
    assert call_settle["status"] == "SETTLED"

    put_settle = next(s for s in settled if s["option_type"] == "PUT")
    assert put_settle["intrinsic_per_share"] == 0.0  # max(0, 100 - 160)
    assert put_settle["cash_settlement"] == 0.0
    assert put_settle["status"] == "EXPIRED"

    # All positions should now be closed
    assert len(store.get_open_positions()) == 0


def test_settle_expired_options_batch_quote_failure_skips_all_without_fabricating(store):
    """F6 regression (docs/module_efficiency_redundancy_audit.md): the old
    per-position loop caught a get_latest_quote() exception per symbol and
    left that one position open (never fabricating spot=strike, CONSTRAINT
    #4). The migrated get_quotes_batch() call must degrade the same way on
    a total batch failure -- every expired position stays open rather than
    the whole call raising or fabricating a settlement.
    """
    from datetime import date

    store.apply_fill(
        client_order_id="expired_call_order_2",
        symbol="AAPL 2023-01-20 $150.00 CALL",
        side="buy",
        qty=1.0,
        fill_price=5.0,
        status="FILLED",
    )

    class RaisingMarketProvider:
        def get_latest_quote(self, ticker):
            raise RuntimeError("market data outage")

        def get_quotes_batch(self, symbols):
            raise RuntimeError("market data outage")

    settled = store.settle_expired_options(
        market_provider=RaisingMarketProvider(),
        current_date=date(2024, 1, 1),
    )

    assert settled == []
    # Position stays open -- never force-settled at a fabricated intrinsic.
    assert len(store.get_open_positions()) == 1


def test_settle_expired_options_batch_partial_coverage_settles_only_resolved_tickers(store):
    """A get_quotes_batch() result missing one of the requested tickers
    (F6's documented dead-letter-per-symbol contract) must settle only the
    tickers it actually resolved, leaving the unresolved one's position
    open -- exactly like the old per-position try/except skipping just the
    one ticker whose get_latest_quote() call failed.
    """
    from datetime import date

    store.apply_fill(
        client_order_id="expired_call_aapl",
        symbol="AAPL 2023-01-20 $150.00 CALL",
        side="buy",
        qty=1.0,
        fill_price=5.0,
        status="FILLED",
    )
    store.apply_fill(
        client_order_id="expired_call_msft",
        symbol="MSFT 2023-01-20 $150.00 CALL",
        side="buy",
        qty=1.0,
        fill_price=5.0,
        status="FILLED",
    )

    class MockQuote:
        def __init__(self, price):
            self.price = price

    class PartialMarketProvider:
        def get_latest_quote(self, ticker):
            if ticker == "AAPL":
                return MockQuote(160.0)
            raise RuntimeError("no quote for this ticker")

        def get_quotes_batch(self, symbols):
            # MSFT deliberately absent -- mirrors get_quotes_batch()'s real
            # dead-letter contract (a symbol that failed to resolve is
            # simply absent from the returned dict, never raises).
            return {"AAPL": MockQuote(160.0)}

    settled = store.settle_expired_options(
        market_provider=PartialMarketProvider(),
        current_date=date(2024, 1, 1),
    )

    assert len(settled) == 1
    assert settled[0]["ticker"] == "AAPL"

    open_symbols = {p.symbol for p in store.get_open_positions()}
    assert "MSFT 2023-01-20 $150.00 CALL" in open_symbols
    assert "AAPL 2023-01-20 $150.00 CALL" not in open_symbols


def test_apply_fill_reject_zero_price(store):
    """Fills with zero or negative price must be rejected."""
    success = store.apply_fill("client_order_zero", "AAPL", "buy", 10.0, 0.0, 0.0)
    assert success is False
    orders = store.get_orders()
    assert len(orders) == 1
    assert orders[0].status == OrderStatus.REJECTED

def test_apply_multi_leg_reject_zero_price(store):
    """Multi-leg orders with any zero price leg must be rejected entirely."""
    legs = [
        {"symbol": "AAPL 2026-09-18 $150.00 CALL", "side": "buy", "qty": 1.0, "fill_price": 500.0},
        {"symbol": "AAPL 2026-09-18 $155.00 CALL", "side": "sell", "qty": 1.0, "fill_price": 0.0},
    ]
    success = store.apply_multi_leg_fill(
        client_order_id="multi_zero",
        symbol="AAPL",
        strategy_name="Bull Call Spread",
        contracts=1,
        legs=legs,
        net_cash_impact=-500.0,
        commission_and_fees=1.30,
    )
    assert success is False
    orders = store.get_orders()
    assert len(orders) == 1
    assert orders[0].status == OrderStatus.REJECTED

def test_apply_roll_fill_reject_zero_price(store):
    """Roll orders with any zero price leg must be rejected entirely."""
    close_legs = [
        {"symbol": "AAPL 2026-09-18 $150.00 CALL", "side": "sell", "qty": 1.0, "fill_price": 0.0},
    ]
    open_legs = [
        {"symbol": "AAPL 2026-10-16 $150.00 CALL", "side": "buy", "qty": 1.0, "fill_price": 600.0},
    ]
    success = store.apply_roll_fill(
        client_order_id="roll_zero",
        symbol="AAPL",
        close_legs=close_legs,
        open_legs=open_legs,
        contracts=1,
    )
    assert success is False
    orders = store.get_orders()
    assert len(orders) == 1
    assert orders[0].status == OrderStatus.REJECTED


# ─────────────────────────────────────────────────────────────────────────────
# PR 872 remediation: closed-trade PnL arithmetic regression tests
# ─────────────────────────────────────────────────────────────────────────────

def test_option_realized_pnl_is_per_contract_not_100x(store):
    """Bug 1 regression: option entry/exit prices passed to apply_fill are
    already per-CONTRACT dollar amounts (matching every real writer in this
    codebase -- see apply_roll_fill's own docstring). _record_closed_trade
    must NOT re-apply a x100 multiplier on top of that.

    1 contract, BUY open @ $500/contract, SELL close @ $502/contract,
    commission on the closing leg = $0.65. Expected realized_pnl:
        (502 - 500) * 1 - 0.65 == 1.35
    NOT 200.0 (the old, un-fixed x100-multiplied number) and NOT 2.0 - 0.65
    misapplied some other way -- exactly 1.35.
    """
    symbol = "AAPL 2026-09-18 $150.00 CALL"
    success = store.apply_fill(
        "opt_buy_1", symbol, "buy", 1.0, 500.0,
        commission_and_fees=0.0, status=OrderStatus.FILLED,
    )
    assert success is True

    commission = 0.65
    success = store.apply_fill(
        "opt_sell_1", symbol, "sell", 1.0, 502.0,
        commission_and_fees=commission, status=OrderStatus.FILLED,
    )
    assert success is True

    with session_scope(store.Session) as session:
        row = (
            session.query(PaperClosedTrade)
            .filter_by(symbol=symbol, close_reason="flatten")
            .first()
        )
        assert row is not None
        assert row.realized_pnl == pytest.approx(1.35)
        assert row.realized_pnl != pytest.approx(200.0)


def test_short_equity_close_sign_non_regression(store):
    """Non-regression: the audit found the long/short sign logic in
    _record_closed_trade was already correct pre-fix; only the option x100
    multiplier and the realized_pnl_pct guard changed. A short equity
    position that is bought back at a lower price must realize a POSITIVE
    PnL: entry $100/share short, cover $90/share, 10 shares, no commission
    -> (100 - 90) * 10 == 100.0.
    """
    success = store.apply_fill(
        "short_open", "TSLA", "sell", 10.0, 100.0,
        commission_and_fees=0.0, allow_short=True,
    )
    assert success is True

    success = store.apply_fill(
        "short_close", "TSLA", "buy", 10.0, 90.0,
        commission_and_fees=0.0,
    )
    assert success is True

    with session_scope(store.Session) as session:
        row = session.query(PaperClosedTrade).filter_by(symbol="TSLA").first()
        assert row is not None
        assert row.side == "sell"
        assert row.realized_pnl == pytest.approx(100.0)


def test_get_full_closed_trades_returns_attribution_and_pnl(store):
    """get_full_closed_trades() is the read path for paper_closed_trades --
    verify it surfaces strategy attribution and realized PnL faithfully,
    and that realized_pnl_pct is never fabricated to 0.0 (CONSTRAINT #4)."""
    success = store.apply_fill(
        "attr_buy", "MSFT", "buy", 10.0, 100.0,
        commission_and_fees=0.0, strategy_id="strategy_A",
    )
    assert success is True
    success = store.apply_fill(
        "attr_sell", "MSFT", "sell", 10.0, 110.0,
        commission_and_fees=0.0, strategy_id="strategy_A",
    )
    assert success is True

    trades = store.get_full_closed_trades()
    assert len(trades) == 1
    t = trades[0]
    assert t["symbol"] == "MSFT"
    assert t["strategy_id"] == "strategy_A"
    assert t["side"] == "BUY"  # the position's own side (a long, opened via buy)
    assert t["realized_pnl"] == pytest.approx(100.0)
    assert t["realized_pnl_pct"] is not None
    assert t["realized_pnl_pct"] == pytest.approx(0.10)
    assert t["close_reason"] == "flatten"
    assert t["exit_ts"] is not None


def test_get_full_closed_trades_untagged_and_degenerate_pct(store):
    """A default (no explicit strategy_id) close lands under 'untagged',
    and realized_pnl_pct stays None -- not a fabricated 0.0 -- when the
    average entry price is degenerate."""
    success = store.apply_fill(
        "untagged_buy", "GOOG", "buy", 1.0, 100.0, commission_and_fees=0.0,
    )
    assert success is True
    success = store.apply_fill(
        "untagged_sell", "GOOG", "sell", 1.0, 105.0, commission_and_fees=0.0,
    )
    assert success is True

    trades = store.get_full_closed_trades(symbol="GOOG")
    assert len(trades) == 1
    assert trades[0]["strategy_id"] == "untagged"


def test_get_full_closed_trades_limit_and_ordering(store):
    """limit caps the result and results come back most-recent-exit-first."""
    for i, (sym, entry, exit_) in enumerate([("A", 10.0, 11.0), ("B", 20.0, 21.0), ("C", 30.0, 31.0)]):
        assert store.apply_fill(f"buy_{i}", sym, "buy", 1.0, entry, commission_and_fees=0.0)
        assert store.apply_fill(f"sell_{i}", sym, "sell", 1.0, exit_, commission_and_fees=0.0)

    all_trades = store.get_full_closed_trades()
    assert len(all_trades) == 3

    limited = store.get_full_closed_trades(limit=1)
    assert len(limited) == 1
    # Most recent close (symbol C, exit inserted last) comes back first.
    assert limited[0]["symbol"] == "C"


def test_get_full_closed_trades_readonly_cold_start(readonly_store):
    """Mirrors test_readonly_degradation: a genuinely-missing DB file
    degrades to an honest empty list, never an exception (CONSTRAINT #6)."""
    assert readonly_store.get_full_closed_trades() == []


def test_settle_expired_options_profit_matches_cash_credit(store):
    """Bug 2 regression: settle_expired_options's `intrinsic` is a per-SHARE
    dollar amount (proven by cash_settlement's own *100.0 conversion), but
    pos.avg_entry_price is per-CONTRACT -- it must be converted to
    per-contract before being handed to _record_closed_trade as exit_price,
    so the closed-trade ledger row and the real cash credit agree.

    1 contract, BUY open @ $500/contract. Expires ITM with spot=$157,
    strike=$150 -> intrinsic = $7.00/share -> cash credit = 7.00*1*100 =
    $700.00. Expected realized_pnl = (700 - 500) * 1 = $200.00, matching
    the SIGN and rough MAGNITUDE of the real $700 cash credit (not the old
    buggy apples-to-oranges (7 - 500) subtraction).
    """
    symbol = "AAPL 2020-01-17 $150.00 CALL"
    with patch("data.paper_account_store._fetch_stock_prices", return_value={'AAPL': 157.0}):
        success = store.apply_fill(
            "settle_buy", symbol, "buy", 1.0, 500.0,
            commission_and_fees=0.0, status=OrderStatus.FILLED,
        )
        assert success is True

        cash_before = store.get_account().cash

        class MockQuote:
            price = 157.0

        class MockMarketProvider:
            def get_latest_quote(self, ticker):
                return MockQuote()

            def get_quotes_batch(self, symbols):
                # Mirrors MarketDataProvider.get_quotes_batch()'s real
                # contract (settle_expired_options was migrated to call
                # this instead of get_latest_quote() per symbol -- F6,
                # docs/module_efficiency_redundancy_audit.md).
                return {s.upper(): MockQuote() for s in symbols}

        from datetime import date
        settled = store.settle_expired_options(
            market_provider=MockMarketProvider(),
            current_date=date(2024, 1, 1),
        )
        assert len(settled) == 1
        assert settled[0]["cash_settlement"] == pytest.approx(700.0)

        cash_after = store.get_account().cash

    # Real cash credit actually applied to the account.
    assert cash_after - cash_before == pytest.approx(700.0)

    with session_scope(store.Session) as session:
        row = (
            session.query(PaperClosedTrade)
            .filter_by(symbol=symbol, close_reason="expiry_settlement")
            .first()
        )
        assert row is not None
        assert row.realized_pnl > 0
        assert row.realized_pnl == pytest.approx(200.0)


def test_realized_pnl_pct_none_for_degenerate_avg_entry_price(store):
    """Bug 3 regression: a position with avg_entry_price <= 0 (real production
    rows can have this -- see scripts/purge_corrupt_paper_options.py) must
    close with realized_pnl_pct == None, never a fabricated 0.0 (CONSTRAINT
    #4). Guard threshold must be `>= 1e-12`, never an exact `> 0` check.
    """
    corrupt_pos = PaperPosition(
        symbol="CORRUPT", strategy_id="untagged", pilot_id=None,
        experiment_arm=None, qty=10.0, avg_entry_price=0.0, entry_ts=None,
    )
    with session_scope(store.Session) as session:
        store._record_closed_trade(session, corrupt_pos, 10.0, 50.0, "flatten", 0.0)

    with session_scope(store.Session) as session:
        row = session.query(PaperClosedTrade).filter_by(symbol="CORRUPT").first()
        assert row is not None
        assert row.realized_pnl_pct is None


def test_closed_trade_has_real_entry_ts_and_positive_holding_period(store):
    """Bug 4 regression: PaperPosition.entry_ts is set at open time and must
    survive into the closed-trade ledger row (not falsified to exit_ts /
    "now"), and holding_period_days must be computed from the real gap.
    """
    with patch("data.paper_account_store._fetch_stock_prices", return_value={}):
        success = store.apply_fill("ht_buy", "AAPL", "buy", 10.0, 100.0, 0.0)
        assert success is True

        # Simulate a real 5-day holding period by moving the position's
        # recorded entry_ts back in time (apply_fill itself always stamps a
        # real "now" on open -- this only manufactures a time gap for the
        # test, it does not touch the code path under test).
        with session_scope(store.Session) as session:
            pos = (
                session.query(PaperPosition)
                .filter_by(symbol="AAPL", strategy_id="untagged")
                .first()
            )
            assert pos.entry_ts is not None
            pos.entry_ts = pos.entry_ts - timedelta(days=5)

        success = store.apply_fill("ht_sell", "AAPL", "sell", 10.0, 110.0, 0.0)
        assert success is True

    with session_scope(store.Session) as session:
        row = (
            session.query(PaperClosedTrade)
            .filter_by(symbol="AAPL", close_reason="flatten")
            .first()
        )
        assert row is not None
        assert row.entry_ts is not None
        assert row.exit_ts is not None
        assert row.entry_ts < row.exit_ts
        assert row.holding_period_days is not None
        assert row.holding_period_days > 0
        assert row.holding_period_days == pytest.approx(5.0, abs=0.1)


# ─────────────────────────────────────────────────────────────────────────────
# PR 872 remediation, Agent 3: migration safety (Bug 6) + untagged fallback
# semantics (Bug 7) + the stray strategy_name-in-symbol rejection label.
# ─────────────────────────────────────────────────────────────────────────────


def _create_legacy_paper_positions_db(db_path, rows):
    """Hand-build a pre-strategy_id `paper_positions` table (single-column
    PK, nullable qty/avg_entry_price -- matching the real legacy shape
    before the strategy_id/composite-PK rebuild existed) plus a minimal
    `paper_account` row, entirely via raw sqlite3 so PaperAccountStore's
    own migration code is never invoked while seeding the fixture.
    """
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE paper_positions ("
            "symbol VARCHAR(64) PRIMARY KEY, "
            "qty REAL, "
            "avg_entry_price REAL"
            ")"
        )
        conn.execute("CREATE TABLE paper_account (id INTEGER PRIMARY KEY, cash_balance REAL NOT NULL)")
        conn.execute("INSERT INTO paper_account (id, cash_balance) VALUES (1, 100000.0)")
        for symbol, qty, avg_entry_price in rows:
            conn.execute(
                "INSERT INTO paper_positions (symbol, qty, avg_entry_price) VALUES (?, ?, ?)",
                (symbol, qty, avg_entry_price),
            )
        conn.commit()
    finally:
        conn.close()


def test_migration_success_preserves_legacy_positions(tmp_path):
    """Happy path: a legacy single-PK paper_positions table with valid rows
    is rebuilt into the composite (symbol, strategy_id) PK schema, and the
    rows survive, tagged 'untagged' (since their real strategy is
    genuinely unknown)."""
    db_file = tmp_path / "legacy_ok.db"
    _create_legacy_paper_positions_db(db_file, [("AAPL", 10.0, 150.0), ("MSFT", -5.0, 300.0)])

    store = PaperAccountStore(db_url=f"sqlite:///{db_file}")

    with patch("data.paper_account_store._fetch_stock_prices", return_value={}):
        positions = {p.symbol: p for p in store.get_open_positions()}
    assert set(positions) == {"AAPL", "MSFT"}
    assert positions["AAPL"].qty == pytest.approx(10.0)
    assert positions["AAPL"].strategy_id == "untagged"
    assert positions["MSFT"].qty == pytest.approx(-5.0)

    # A second construction against the same (now-migrated) DB must be a
    # no-op, not attempt the destructive rebuild again.
    store2 = PaperAccountStore(db_url=f"sqlite:///{db_file}")
    with patch("data.paper_account_store._fetch_stock_prices", return_value={}):
        positions2 = {p.symbol: p for p in store2.get_open_positions()}
    assert set(positions2) == {"AAPL", "MSFT"}


def test_migration_partial_failure_preserves_original_data(tmp_path):
    """Bug 6 regression: a legacy row with a NULL qty (violates the new
    table's NOT NULL constraint) must cause the WHOLE migration to roll
    back -- not leave an empty new paper_positions table with the real
    data silently dropped in an orphaned old_paper_positions. Construction
    must raise loudly (fail closed, CONSTRAINT #6), and the ORIGINAL data
    must still be present and readable afterward."""
    db_file = tmp_path / "legacy_corrupt.db"
    _create_legacy_paper_positions_db(
        db_file,
        [("AAPL", 10.0, 150.0), ("MSFT", None, 300.0)],
    )

    with pytest.raises(RuntimeError, match="paper_positions migration failed"):
        PaperAccountStore(db_url=f"sqlite:///{db_file}")

    # Original data intact and readable -- NOT silently lost. No orphaned
    # old_paper_positions table should be left behind either (the whole
    # transaction rolled back, including the RENAME).
    conn = sqlite3.connect(str(db_file))
    try:
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "paper_positions" in tables
        assert "old_paper_positions" not in tables

        rows = sorted(
            conn.execute("SELECT symbol, qty, avg_entry_price FROM paper_positions").fetchall()
        )
    finally:
        conn.close()
    assert rows == [("AAPL", 10.0, 150.0), ("MSFT", None, 300.0)]


def test_migration_raises_on_unsupported_backend(monkeypatch):
    """Bug 6 point 3: a non-SQLite backend that still needs the legacy ->
    composite-PK migration must raise loudly instead of the old
    SQLite-only PRAGMA check silently no-op'ing (swallowed by the former
    broad `except`), which would otherwise leave the ORM's composite-PK
    model disagreeing with a live single-PK table."""
    import data.paper_account_store as pas_module

    store = PaperAccountStore.__new__(PaperAccountStore)

    class FakeURL:
        database = "ignored"

        def get_backend_name(self):
            return "postgresql"

    class FakeEngine:
        url = FakeURL()

    store.engine = FakeEngine()

    class FakeInspector:
        def has_table(self, name):
            return True

        def get_columns(self, name):
            # Legacy shape: no strategy_id column.
            return [{"name": "symbol"}, {"name": "qty"}, {"name": "avg_entry_price"}]

    monkeypatch.setattr(pas_module, "inspect", lambda engine: FakeInspector())

    with pytest.raises(RuntimeError, match="postgresql"):
        store._migrate_paper_positions_schema()


def test_untagged_fallback_does_not_silently_close_by_default(store):
    """Bug 7 regression: a strategy_A sell-to-open request with no existing
    strategy_A position must NOT silently reinterpret an existing
    'untagged' long as the position being closed, under the new default
    (allow_untagged_fallback=False). The untagged position stays
    untouched and strategy_A gets its own new short position instead."""
    with patch("data.paper_account_store._fetch_stock_prices", return_value={'AAPL': 150.0}):
        # Legacy untagged long position (e.g. from a Bug 6 migration).
        assert store.apply_fill("legacy_buy", "AAPL", "buy", 10.0, 100.0, 0.0) is True

        # strategy_A sells AAPL with no existing strategy_A position --
        # this must open a NEW short for strategy_A, not close 'untagged'.
        success = store.apply_fill(
            "stratA_sell", "AAPL", "sell", 5.0, 150.0, 0.0,
            allow_short=True, strategy_id="strategy_A",
        )
        assert success is True

    # Assertions run inside the session scope -- SQLAlchemy expires ORM
    # attributes on commit, so reading them after the session has closed
    # (and committed) raises DetachedInstanceError.
    with session_scope(store.Session) as session:
        untagged_pos = session.query(PaperPosition).filter_by(symbol="AAPL", strategy_id="untagged").first()
        strat_a_pos = session.query(PaperPosition).filter_by(symbol="AAPL", strategy_id="strategy_A").first()
        closed_untagged = session.query(PaperClosedTrade).filter_by(strategy_id="untagged").all()

        assert untagged_pos is not None
        assert untagged_pos.qty == pytest.approx(10.0)  # untouched

        assert strat_a_pos is not None
        assert strat_a_pos.qty == pytest.approx(-5.0)  # its own new short

        assert closed_untagged == []  # untagged's position was never closed


def test_untagged_fallback_works_when_explicitly_requested(store):
    """The untagged fallback still works when a caller explicitly opts in
    via allow_untagged_fallback=True, and the resulting closed trade is
    correctly attributed to 'untagged' (the actual position owner being
    closed), not to the calling strategy_id."""
    with patch("data.paper_account_store._fetch_stock_prices", return_value={'AAPL': 150.0}):
        assert store.apply_fill("legacy_buy2", "AAPL", "buy", 10.0, 100.0, 0.0) is True

        success = store.apply_fill(
            "stratA_sell2", "AAPL", "sell", 5.0, 150.0, 0.0,
            strategy_id="strategy_A", allow_untagged_fallback=True,
        )
        assert success is True

    with session_scope(store.Session) as session:
        untagged_pos = session.query(PaperPosition).filter_by(symbol="AAPL", strategy_id="untagged").first()
        strat_a_pos = session.query(PaperPosition).filter_by(symbol="AAPL", strategy_id="strategy_A").first()
        closed = session.query(PaperClosedTrade).filter_by(symbol="AAPL").all()

        # The untagged long was reduced (closed against) -- no new
        # strategy_A position was opened.
        assert untagged_pos is not None
        assert untagged_pos.qty == pytest.approx(5.0)
        assert strat_a_pos is None

        assert len(closed) == 1
        assert closed[0].strategy_id == "untagged"


def test_untagged_fallback_multi_leg_gated_by_default(store):
    """The same strict opt-in gate applies to apply_multi_leg_fill's
    per-leg untagged fallback -- a strategy_A multi-leg open must not
    silently borrow an untagged single-leg position on one of its legs."""
    with patch("data.paper_account_store._fetch_stock_prices", return_value={}):
        # Legacy untagged short call position on the leg strategy_A is
        # about to "buy" (which, under the old unconditional fallback,
        # would have been reinterpreted as closing this untagged short).
        assert store.apply_fill(
            "legacy_short_call", "AAPL 2026-09-18 $150.00 CALL", "sell", 2.0, 100.0, 0.0,
            allow_short=True,
        ) is True

        legs = [
            {"symbol": "AAPL 2026-09-18 $150.00 CALL", "side": "buy", "qty": 2.0, "fill_price": 250.0},
            {"symbol": "AAPL 2026-09-18 $155.00 CALL", "side": "sell", "qty": 2.0, "fill_price": 100.0},
        ]
        commission = 2.60
        net_cash_impact = -(300.0 + commission)

        success = store.apply_multi_leg_fill(
            client_order_id="stratA_multi",
            symbol="AAPL",
            strategy_name="Bull Call Spread",
            contracts=2,
            legs=legs,
            net_cash_impact=net_cash_impact,
            commission_and_fees=commission,
            strategy_id="strategy_A",
        )
        assert success is True

    with session_scope(store.Session) as session:
        untagged_short = (
            session.query(PaperPosition)
            .filter_by(symbol="AAPL 2026-09-18 $150.00 CALL", strategy_id="untagged")
            .first()
        )
        strat_a_long = (
            session.query(PaperPosition)
            .filter_by(symbol="AAPL 2026-09-18 $150.00 CALL", strategy_id="strategy_A")
            .first()
        )
        closed_untagged = session.query(PaperClosedTrade).filter_by(strategy_id="untagged").all()

        assert untagged_short is not None
        assert untagged_short.qty == pytest.approx(-2.0)  # untouched
        assert strat_a_long is not None
        assert strat_a_long.qty == pytest.approx(2.0)  # its own new long leg
        assert closed_untagged == []


def test_multi_leg_reject_uses_bare_symbol_not_strategy_prefixed(store):
    """The multi-leg price-validation-rejection path used to insert the
    REJECTED order under f"{strategy_name} {symbol}" instead of the bare
    symbol -- inconsistent with every other rejection/success path in this
    file (strategy attribution lives in strategy_id, not the symbol
    string)."""
    legs = [
        {"symbol": "AAPL 2026-09-18 $150.00 CALL", "side": "buy", "qty": 1.0, "fill_price": 0.0},
    ]
    success = store.apply_multi_leg_fill(
        client_order_id="bad_price_order",
        symbol="AAPL",
        strategy_name="Bull Call Spread",
        contracts=1,
        legs=legs,
        net_cash_impact=-500.0,
        commission_and_fees=1.30,
    )
    assert success is False

    with session_scope(store.Session) as session:
        po = session.query(PaperOrder).filter_by(client_order_id="bad_price_order").first()
        assert po is not None
        assert po.symbol == "AAPL"
        assert "Bull Call Spread" not in po.symbol


def test_retag_position_simple_move(store):
    """retag_position moves a position with no existing target row."""
    with patch("data.paper_account_store._fetch_stock_prices", return_value={}):
        assert store.apply_fill("retag_buy", "AAPL", "buy", 10.0, 150.0, 0.0) is True

    moved = store.retag_position("AAPL", "untagged", "strategy_B")
    assert moved is True

    with session_scope(store.Session) as session:
        untagged_pos = session.query(PaperPosition).filter_by(symbol="AAPL", strategy_id="untagged").first()
        strat_b_pos = session.query(PaperPosition).filter_by(symbol="AAPL", strategy_id="strategy_B").first()

        assert untagged_pos is None
        assert strat_b_pos is not None
        assert strat_b_pos.qty == pytest.approx(10.0)
        assert strat_b_pos.avg_entry_price == pytest.approx(150.0)


def test_retag_position_returns_false_when_no_source(store):
    assert store.retag_position("AAPL", "untagged", "strategy_B") is False


def test_retag_position_merges_with_existing_target_same_sign(store):
    """When the target (symbol, to_strategy_id) already has a same-sign
    position, retag_position weighted-averages the two cost bases rather
    than raising a PK collision."""
    with patch("data.paper_account_store._fetch_stock_prices", return_value={}):
        # untagged: 10 shares @ 100
        assert store.apply_fill("merge_untagged_buy", "AAPL", "buy", 10.0, 100.0, 0.0) is True
        # strategy_B already has its own: 10 shares @ 200
        assert store.apply_fill(
            "merge_stratb_buy", "AAPL", "buy", 10.0, 200.0, 0.0, strategy_id="strategy_B",
        ) is True

    moved = store.retag_position("AAPL", "untagged", "strategy_B")
    assert moved is True

    with session_scope(store.Session) as session:
        untagged_pos = session.query(PaperPosition).filter_by(symbol="AAPL", strategy_id="untagged").first()
        strat_b_pos = session.query(PaperPosition).filter_by(symbol="AAPL", strategy_id="strategy_B").first()

        assert untagged_pos is None
        assert strat_b_pos is not None
        assert strat_b_pos.qty == pytest.approx(20.0)
        # Weighted average: (10*100 + 10*200) / 20 == 150
        assert strat_b_pos.avg_entry_price == pytest.approx(150.0)


# ---------------------------------------------------------------------------
# transactions_store bridge (PR 872 remediation, Task 1: same-process WAL
# contention repro + fix, non-atomicity fix, fails-open visibility fix).
# ---------------------------------------------------------------------------


def test_transactions_store_bridge_lands_row_fast_and_correctly(tmp_path, monkeypatch):
    """A bridged closed trade must land in transactions_store's real `trades`
    table (not just "no exception raised"), on the SAME db_url the
    PaperAccountStore itself was constructed with, and without an anomalous
    multi-second stall (the empirically-confirmed same-process WAL-writer
    contention this fix closes -- see _record_closed_trade's own comment for
    the full repro writeup). Uses a real, file-backed SQLite DB (not
    `:memory:`) so this actually exercises db_config.py's WAL + busy_timeout
    PRAGMAs, matching the incident's real conditions."""
    monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)

    db_path = tmp_path / "bridge_fast.db"
    db_url = f"sqlite:///{db_path}"
    store = PaperAccountStore(db_url=db_url)
    assert store._transactions_store is not None

    assert store.apply_fill("bridge_buy", "TEST", "buy", 10.0, 100.0, strategy_id="main_pipeline") is True

    t0 = time.time()
    assert store.apply_fill("bridge_sell", "TEST", "sell", 10.0, 110.0, strategy_id="main_pipeline") is True
    elapsed = time.time() - t0

    assert store._transactions_bridge_failures == 0
    # Generous bound: a genuinely-contended second connection under this
    # file's own busy_timeout=5000ms PRAGMA would take multiple seconds;
    # the fixed (session-shared) path costs the same single write as any
    # other apply_fill call, empirically ~5ms alone. 1.0 s was too tight for
    # a loaded `make ci` run (1.025 s seen under -n auto, 2026-11-10); 2.5 s
    # still fails a multi-second stall (checked by injecting a 3 s one).
    assert elapsed < 2.5, f"bridge write took {elapsed:.3f}s -- possible regression to lock contention"

    import transactions_store
    ts = transactions_store.TransactionsStore(db_url=db_url)
    df = ts.closed_trades_df()
    assert len(df) == 1
    row = df.iloc[0]
    assert row["symbol"] == "TEST"
    assert row["strategy"] == "main_pipeline"
    assert row["entry_price"] == pytest.approx(100.0)
    assert row["exit_price"] == pytest.approx(110.0)
    assert row["shares"] == pytest.approx(10.0)


def test_transactions_store_bridge_failure_is_non_fatal_and_visible(monkeypatch, caplog):
    """A bridge write that fails must (a) leave the paper close fully
    successful (position closed, cash updated) and (b) be OBSERVABLE --
    both the in-process failure counter and a greppable WARNING log."""
    monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True)

    store = PaperAccountStore(db_url="sqlite:///:memory:")
    assert store._transactions_store is not None

    def _boom(*args, **kwargs):
        raise RuntimeError("forced bridge failure for test")

    monkeypatch.setattr(store._transactions_store, "record_trade", _boom)

    assert store.apply_fill("boom_buy", "TEST", "buy", 5.0, 50.0, strategy_id="main_pipeline") is True

    with caplog.at_level("WARNING"):
        assert store.apply_fill("boom_sell", "TEST", "sell", 5.0, 55.0, strategy_id="main_pipeline") is True

    # (a) The paper close itself is unaffected by the bridge failure.
    assert store.get_open_positions() == []
    account = store.get_account()
    assert account.cash == pytest.approx(100000.0 - 5.0 * 50.0 + 5.0 * 55.0)

    # (b) Visible: counter incremented, and a stable greppable log message.
    assert store._transactions_bridge_failures == 1
    assert any(
        "transactions_store bridge failed" in rec.message for rec in caplog.records
    ), "expected a greppable 'transactions_store bridge failed' WARNING log"


def test_transactions_store_bridge_enabled_by_default(tmp_path):
    """PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED defaults True (operator
    decision, 2026-09: paper outcomes feed the models) -- a store built with
    today's real default settings constructs the bridge companion store."""
    assert settings.PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED is True
    db_url = f"sqlite:///{tmp_path / 'bridge_on.db'}"
    store = PaperAccountStore(db_url=db_url)
    assert store._transactions_store is not None


def test_transactions_store_bridge_off_when_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", False)
    db_url = f"sqlite:///{tmp_path / 'bridge_off.db'}"
    store = PaperAccountStore(db_url=db_url)
    assert store._transactions_store is None


# ---------------------------------------------------------------------------
# Test-isolation regression (2026-08 incident): constructing PaperAccountStore
# or TransactionsStore WITHOUT an explicit db_url must never resolve to the
# real, shared ~/.stockpy_local/quant_platform.db during a test run -- see
# conftest.py::_isolate_paper_and_transactions_db_in_tests's own docstring
# for the full incident writeup (260 synthetic rows leaked into the live
# `trades` table before this fixture existed).
# ---------------------------------------------------------------------------


def _live_db_path() -> str:
    """The real, resolved path the fixture must never let a test hit --
    read directly from db_config (bypassing the autouse-patched module-local
    names in data.paper_account_store/transactions_store) so this helper
    itself can't be fooled by the same patch it's verifying."""
    import db_config
    return str(db_config.resolve_database_url())


def test_paper_account_store_default_db_url_is_isolated_from_live_db(tmp_path):
    """A PaperAccountStore constructed with NO db_url (the exact call shape
    that leaked test data into the live DB) must resolve to the isolated
    per-test temp-file db the autouse conftest fixture patches in -- inside
    THIS test's own tmp_path, never the real ~/.stockpy_local/quant_platform.db
    -- proven by asserting the resolved URL is neither the live path nor
    ":memory:" (the fixture deliberately uses neither; see its own
    docstring for why), and genuinely lives under this test's tmp_path."""
    store = PaperAccountStore()
    resolved = str(store.engine.url)
    assert resolved != f"sqlite:///{_live_db_path()}"
    assert "quant_platform.db" not in resolved
    assert str(tmp_path) in resolved


def test_transactions_store_default_db_url_is_isolated_from_live_db(tmp_path):
    """Same guarantee as above, for transactions_store.TransactionsStore
    directly -- this is the module the bridge's implicit companion store
    construction (data/paper_account_store.py's _transactions_store) relies
    on when a caller omits db_url."""
    import transactions_store
    store = transactions_store.TransactionsStore()
    resolved = str(store.engine.url)
    assert resolved != f"sqlite:///{_live_db_path()}"
    assert "quant_platform.db" not in resolved
    assert str(tmp_path) in resolved


def test_paper_account_store_and_transactions_store_share_the_same_isolated_db(tmp_path):
    """The two stores' default resolution must point at the SAME isolated
    per-test db as each other (not merely 'each is isolated from the live
    db, but from each other too') -- this is exactly the property
    tests/test_investyo_mcp_server.py::TestGetOrderExecutionHistory relies
    on (it constructs a TransactionsStore() to seed rows, then calls a real
    MCP tool that constructs its OWN, separate TransactionsStore() to read
    them back)."""
    import transactions_store
    pas_store = PaperAccountStore()
    ts_store = transactions_store.TransactionsStore()
    assert str(pas_store.engine.url) == str(ts_store.engine.url)


# ---------------------------------------------------------------------------
# Entry costs on the realized P&L (2026-11) and NaN-safe fill guards
# ---------------------------------------------------------------------------

def _closed_rows(store):
    with session_scope(store.Session) as s:
        return [
            (r.realized_pnl, r.realized_pnl_pct, r.commission, r.exit_price)
            for r in s.query(PaperClosedTrade).order_by(PaperClosedTrade.trade_id).all()
        ]


def test_round_trip_pnl_includes_entry_and_exit_costs(store):
    # Buy 100 @ $100 with $5.50 entry costs, sell 100 @ $100 with $5.79 exit
    # costs. True P&L = -5.50 - 5.79 = -11.29 on a $10,000 notional
    # = -0.1129%. It used to record -5.79 and a 0.0% return.
    assert store.apply_fill("rt-b", "AAA", "buy", 100.0, 100.0, commission_and_fees=5.50)
    assert store.apply_fill("rt-s", "AAA", "sell", 100.0, 100.0, commission_and_fees=5.79)
    [(pnl, pct, comm, exit_px)] = _closed_rows(store)
    assert pnl == pytest.approx(-11.29, abs=1e-9)
    assert pct == pytest.approx(-11.29 / 10_000.0, abs=1e-12)
    assert comm == pytest.approx(5.79)  # this close's exit cost
    assert exit_px == pytest.approx(100.0)  # the real fill stays on the row
    # Cash agrees: 100,000 - 10,005.50 + 9,994.21 = 99,988.71.
    assert store.get_account().cash == pytest.approx(99_988.71, abs=1e-9)


def test_partial_closes_prorate_entry_costs(store):
    # Buy 100 with $10 entry costs, then two sells of 40 and 60 at the entry
    # price with no exit cost: entry costs are prorated 40/100 then 60/60.
    assert store.apply_fill("pc-b", "BBB", "buy", 100.0, 50.0, commission_and_fees=10.0)
    assert store.apply_fill("pc-s1", "BBB", "sell", 40.0, 50.0, commission_and_fees=0.0)
    assert store.apply_fill("pc-s2", "BBB", "sell", 60.0, 50.0, commission_and_fees=0.0)
    (pnl1, pct1, _, _), (pnl2, pct2, _, _) = _closed_rows(store)
    assert pnl1 == pytest.approx(-4.0)
    assert pnl2 == pytest.approx(-6.0)
    assert pct1 == pytest.approx(-4.0 / 2_000.0)
    assert pct2 == pytest.approx(-6.0 / 3_000.0)


def test_averaging_in_accumulates_entry_costs(store):
    assert store.apply_fill("av-b1", "CCC", "buy", 10.0, 10.0, commission_and_fees=1.0)
    assert store.apply_fill("av-b2", "CCC", "buy", 10.0, 10.0, commission_and_fees=2.0)
    assert store.apply_fill("av-s", "CCC", "sell", 20.0, 11.0, commission_and_fees=0.5)
    [(pnl, pct, _, _)] = _closed_rows(store)
    # (11 - 10) x 20 = 20 gross, minus 3.0 entry and 0.5 exit = 16.5 on $200.
    assert pnl == pytest.approx(16.5)
    assert pct == pytest.approx(16.5 / 200.0)


@pytest.mark.parametrize("qty,price,fees", [
    (float("nan"), 100.0, 0.0),
    (float("inf"), 100.0, 0.0),
    (1.0, float("nan"), 0.0),
    (1.0, float("inf"), 0.0),
    (1.0, 100.0, float("nan")),
    (1.0, 100.0, -1.0),
    (0.0, 100.0, 0.0),
])
def test_apply_fill_refuses_non_finite_inputs(store, qty, price, fees):
    # NaN is False for `x <= 0` and for `cash < cost`, so these used to fill
    # and leave a NaN cash balance / position.
    cash_before = store.get_account().cash
    assert store.apply_fill("nan-1", "DDD", "buy", qty, price, commission_and_fees=fees) is False
    assert store.get_account().cash == pytest.approx(cash_before)
    assert store.get_open_positions() == []


@pytest.mark.parametrize("bad_kwargs", [
    {"commission_and_fees": float("nan")},
    {"fill_price": float("nan")},
    {"commission_and_fees": -1.0},
])
def test_retry_of_filled_order_with_invalid_input_stays_a_no_op(store, bad_kwargs):
    """Regression (bug sweep 2026-11, data layer, F4): apply_fill validated its
    inputs BEFORE the already-FILLED idempotency check, and the reject branch's
    _insert_order overwrote the existing row's status. So a retry of a FILLED
    client_order_id with a NaN/invalid price or fee turned the row into
    REJECTED (cash and position untouched), and the next valid retry passed
    _already_filled and debited cash a second time. A FILLED id must stay a
    no-op that returns the original result (docs/BUG_HUNTING_PROCESS.md §4.B)."""
    fill = {"fill_price": 100.0, "commission_and_fees": 1.0}
    assert store.apply_fill("dup-1", "AAA", "buy", 10.0, **fill) is True
    cash_after_first = store.get_account().cash

    retry = {**fill, **bad_kwargs}
    assert store.apply_fill("dup-1", "AAA", "buy", 10.0, **retry) is True
    [order] = [o for o in store.get_orders(limit=10) if o.client_order_id == "dup-1"]
    assert str(getattr(order.status, "value", order.status)) == "filled"

    # A later valid retry must not fill again.
    assert store.apply_fill("dup-1", "AAA", "buy", 10.0, **fill) is True
    assert store.get_account().cash == pytest.approx(cash_after_first)
    [pos] = store.get_open_positions()
    assert pos.qty == pytest.approx(10.0)


def test_insert_order_never_downgrades_a_filled_row(store):
    """Store-level backstop for the same bug: no reject path may rewrite a
    FILLED paper_orders row (every reject branch goes through _insert_order)."""
    from db_config import session_scope
    from execution.broker_base import OrderStatus

    assert store.apply_fill("dup-2", "BBB", "buy", 5.0, 50.0) is True
    with session_scope(store.Session) as session:
        store._insert_order(session, "dup-2", "BBB", "buy", 5.0, 0.0, None, OrderStatus.REJECTED)
    [order] = [o for o in store.get_orders(limit=10) if o.client_order_id == "dup-2"]
    assert str(getattr(order.status, "value", order.status)) == "filled"
    assert order.filled_qty == pytest.approx(5.0)


def test_entry_fees_column_added_to_existing_db_with_zero_default(tmp_path):
    # A DB created before the column existed: the ALTER adds it, and the
    # existing row's entry fees -- genuinely unknown -- default to 0.0.
    db_file = tmp_path / "pre_entry_fees.db"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute(
            "CREATE TABLE paper_positions (symbol VARCHAR(64) NOT NULL, "
            "strategy_id VARCHAR(100) DEFAULT 'untagged' NOT NULL, pilot_id VARCHAR(100), "
            "experiment_arm VARCHAR(100), qty REAL NOT NULL, avg_entry_price REAL NOT NULL, "
            "entry_ts DATETIME, entry_snapshot_id VARCHAR(64), PRIMARY KEY (symbol, strategy_id))"
        )
        conn.execute("CREATE TABLE paper_account (id INTEGER PRIMARY KEY, cash_balance REAL NOT NULL)")
        conn.execute("INSERT INTO paper_account (id, cash_balance) VALUES (1, 100000.0)")
        conn.execute(
            "INSERT INTO paper_positions (symbol, strategy_id, qty, avg_entry_price) "
            "VALUES ('OLD', 'main_pipeline', 10.0, 20.0)"
        )
        conn.commit()
    finally:
        conn.close()

    # A read-only store on the NOT-yet-migrated DB can still load positions
    # (the column is deferred out of the default SELECT).
    ro = PaperAccountStore(db_url=f"sqlite:///{db_file}", readonly=True)
    assert [p.symbol for p in ro.get_open_positions()] == ["OLD"]

    s = PaperAccountStore(db_url=f"sqlite:///{db_file}")
    with session_scope(s.Session) as sess:
        assert sess.query(PaperPosition).filter_by(symbol="OLD").one().entry_fees == 0.0
    # Closing the legacy position charges only the exit cost, as before.
    assert s.apply_fill("old-s", "OLD", "sell", 10.0, 20.0, commission_and_fees=1.0,
                        strategy_id="main_pipeline")
    [(pnl, _, _, _)] = _closed_rows(s)
    assert pnl == pytest.approx(-1.0)


def test_bridge_records_net_of_cost_exit_price(monkeypatch):
    # The Kelly ledger (trades) stores prices only. The bridged row carries a
    # net-of-cost effective exit price so its return equals the paper P&L:
    # entry 100, P&L -11.29 on 100 shares -> exit 100 - 0.1129 = 99.8871.
    import transactions_store

    monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True, raising=False)
    s = PaperAccountStore()  # per-test isolated DB (root conftest)
    assert s.apply_fill("br-b", "EEE", "buy", 100.0, 100.0, commission_and_fees=5.50,
                        strategy_id="main_pipeline")
    assert s.apply_fill("br-s", "EEE", "sell", 100.0, 100.0, commission_and_fees=5.79,
                        strategy_id="main_pipeline")
    closed = transactions_store.TransactionsStore().closed_trades_df()
    assert len(closed) == 1
    row = closed.iloc[0]
    assert row["entry_price"] == pytest.approx(100.0)
    assert row["exit_price"] == pytest.approx(99.8871, abs=1e-9)
    assert (row["exit_price"] - row["entry_price"]) * row["shares"] == pytest.approx(-11.29, abs=1e-9)
    assert "fill 100" in row["notes"]


# ─────────────────────────────────────────────────────────────────────────────
# Bug sweep 2026-11 (data layer, P4): NaN inputs to the multi-leg / roll fills
# and a NaN spot in settle_expired_options.
# docs/known_issues/data_sweep_paper_rag_jules_2026_11.md
# ─────────────────────────────────────────────────────────────────────────────

_NAN = float("nan")
_INF = float("inf")


def _good_spread_legs():
    return [
        {"symbol": "AAPL 2026-09-18 $150.00 CALL", "side": "buy", "qty": 1.0, "fill_price": 500.0},
        {"symbol": "AAPL 2026-09-18 $155.00 CALL", "side": "sell", "qty": 1.0, "fill_price": 300.0},
    ]


@pytest.mark.parametrize("leg_override,kwargs_override", [
    ({"fill_price": _NAN}, {}),
    ({"fill_price": _INF}, {}),
    ({"qty": _NAN}, {}),
    ({"qty": 0.0}, {}),
    ({}, {"net_cash_impact": _NAN}),
    ({}, {"commission_and_fees": _NAN}),
    ({}, {"commission_and_fees": -1.0}),
    ({}, {"collateral_required": _NAN}),
])
def test_apply_multi_leg_fill_rejects_non_finite_inputs(store, leg_override, kwargs_override):
    """`price <= 0.0` is False for NaN, so a NaN leg price used to fill, and a
    NaN net_cash_impact made `acc.cash_balance += net_cash_impact` turn the
    paper cash balance NaN for good. The whole order must be REJECTED with
    cash and positions untouched."""
    legs = _good_spread_legs()
    legs[1] = {**legs[1], **leg_override}
    kwargs = dict(
        client_order_id="multi_nan", symbol="AAPL", strategy_name="Bull Call Spread",
        contracts=1, legs=legs, net_cash_impact=-201.30, commission_and_fees=1.30,
    )
    kwargs.update(kwargs_override)
    cash_before = store.get_account().cash
    assert store.apply_multi_leg_fill(**kwargs) is False
    assert store.get_account().cash == pytest.approx(cash_before)
    assert store.get_open_positions() == []
    [order] = store.get_orders()
    assert order.status == OrderStatus.REJECTED


@pytest.mark.parametrize("close_leg_override,kwargs_override", [
    ({"fill_price": _NAN}, {}),
    ({"fill_price": None, "raw_price": _NAN}, {}),
    ({"qty": _NAN}, {}),
    ({}, {"net_cash_impact": _NAN}),
    ({}, {"commission_and_fees": _NAN}),
    ({}, {"collateral_required": _NAN}),
])
def test_apply_roll_fill_rejects_non_finite_inputs(store, close_leg_override, kwargs_override):
    """Same NaN hole as the multi-leg fill: a NaN leg price (or the
    net_cash_impact derived from it) must reject the roll, never NaN the cash."""
    close_legs = [{"symbol": "AAPL 2026-09-18 $150.00 CALL", "side": "sell", "qty": 1.0,
                   "fill_price": 550.0, **close_leg_override}]
    open_legs = [{"symbol": "AAPL 2026-10-16 $150.00 CALL", "side": "buy", "qty": 1.0, "fill_price": 600.0}]
    cash_before = store.get_account().cash
    assert store.apply_roll_fill(
        client_order_id="roll_nan", symbol="AAPL", close_legs=close_legs,
        open_legs=open_legs, contracts=1, **kwargs_override,
    ) is False
    assert store.get_account().cash == pytest.approx(cash_before)
    assert store.get_open_positions() == []
    [order] = store.get_orders()
    assert order.status == OrderStatus.REJECTED


@pytest.mark.parametrize("bad_spot", [_NAN, _INF, -5.0, 0.0])
def test_settle_expired_options_unknown_spot_skips_never_settles_worthless(store, bad_spot):
    """A NaN spot is truthy, and `max(0.0, nan - strike)` is 0.0, so an
    in-the-money option used to settle EXPIRED worthless. A non-finite or
    non-positive spot is "spot unknown": leave the position open this run."""
    from datetime import date

    assert store.apply_fill("itm_call", "AAPL 2023-01-20 $150.00 CALL", "buy", 2.0, 5.0, status="FILLED")
    cash_before = store.get_account().cash

    class BadQuote:
        price = bad_spot

    class Provider:
        def get_quotes_batch(self, symbols):
            return {s.upper(): BadQuote() for s in symbols}

    settled = store.settle_expired_options(market_provider=Provider(), current_date=date(2024, 1, 1))
    assert settled == []
    assert store.get_account().cash == pytest.approx(cash_before)
    [pos] = store.get_open_positions()
    assert pos.qty == pytest.approx(2.0)
def test_entry_snapshot_client_order_id_index_exists_after_write_init(tmp_path):
    from sqlalchemy import inspect

    s = PaperAccountStore(db_url=f"sqlite:///{tmp_path / 'idx.db'}")
    names = {i["name"] for i in inspect(s.engine).get_indexes("paper_entry_snapshots")}
    assert "ix_paper_entry_snapshots_client_order_id" in names
    # Also added to a table that predates the index.
    with s.engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_paper_entry_snapshots_client_order_id")
    s2 = PaperAccountStore(db_url=f"sqlite:///{tmp_path / 'idx.db'}")
    names = {i["name"] for i in inspect(s2.engine).get_indexes("paper_entry_snapshots")}
    assert "ix_paper_entry_snapshots_client_order_id" in names


def test_open_position_entry_info_by_strategy_one_read(store):
    """(entry_ts, entry_snapshot_id) per open position, in one read; unknown
    values stay None (pilots/paper_portfolio.py uses it for the session tags)."""
    from datetime import datetime

    with session_scope(store.Session) as s:
        s.add(PaperPosition(symbol="AAPL", strategy_id="main_pipeline", qty=2.0, avg_entry_price=100.0,
                            entry_ts=datetime(2026, 11, 25, 15, 0), entry_snapshot_id="snap_a"))
        s.add(PaperPosition(symbol="msft", strategy_id="main_pipeline", qty=1.0, avg_entry_price=50.0))
        s.add(PaperPosition(symbol="GONE", strategy_id="main_pipeline", qty=0.0, avg_entry_price=10.0,
                            entry_snapshot_id="snap_closed"))
        s.add(PaperPosition(symbol="AAPL", strategy_id="module/x", qty=1.0, avg_entry_price=100.0,
                            entry_snapshot_id="snap_other"))
    info = store.open_position_entry_info_by_strategy(["main_pipeline"])
    assert info == {
        ("main_pipeline", "AAPL"): (datetime(2026, 11, 25, 15, 0), "snap_a"),
        ("main_pipeline", "MSFT"): (None, None),
    }
    assert store.open_position_entry_info_by_strategy([]) == {}


def test_open_position_entry_info_by_strategy_missing_table(tmp_path):
    """A fresh database with no paper_positions table yet means no positions."""
    db_file = tmp_path / "empty.db"
    sqlite3.connect(db_file).close()
    ro = PaperAccountStore(db_url=f"sqlite:///{db_file}", readonly=True)
    assert ro.open_position_entry_info_by_strategy(["main_pipeline"]) == {}


# ---------------------------------------------------------------------------
# get_account_and_positions: one DB read, one live mark
# ---------------------------------------------------------------------------

def test_get_account_and_positions_matches_the_two_calls_with_one_mark(store):
    calls = []

    def fake_prices(symbols):
        calls.append(list(symbols))
        return {"AAPL": 160.0}  # MSFT has no quote: valued at cost and flagged

    with patch("data.paper_account_store._fetch_stock_prices", side_effect=fake_prices):
        store.apply_fill("both_1", "AAPL", "buy", 10.0, 150.0, 0.0)
        store.apply_fill("both_2", "MSFT", "buy", 2.0, 300.0, 0.0)
        account = store.get_account()
        positions = store.get_open_positions()
        calls.clear()

        both_account, both_positions = store.get_account_and_positions()

    assert len(calls) == 1  # priced once, not once per call
    assert both_account == account
    assert both_positions == positions
    assert both_account.equity == account.cash + 1600.0 + 600.0
    assert {p.symbol: p.mark_is_estimated for p in both_positions} == {"AAPL": False, "MSFT": True}
    assert store.last_unpriced_symbols == ["MSFT"]


def test_get_account_and_positions_with_no_positions_does_not_mark(store):
    with patch("data.paper_account_store._fetch_stock_prices") as fetch:
        account, positions = store.get_account_and_positions()
    fetch.assert_not_called()
    assert positions == []
    assert account.equity == account.cash == account.buying_power == 100000.0


def test_get_account_and_positions_readonly_missing_tables_keeps_the_old_shapes(readonly_store):
    account, positions = readonly_store.get_account_and_positions()
    assert (account.equity, account.cash, account.buying_power) == (0.0, 0.0, 0.0)
    assert positions == []


# --- B8 residual: expired-contract intrinsic on a non-finite spot --------------
# resolve_option_price_per_share's expired branch did `max(0.0, spot - strike)`
# on an unchecked spot: NaN gave 0.0 (a made-up "worthless" price, for a put as
# well as a call) and +inf gave inf. No usable spot now means no price (None),
# the same rule settle_expired_options uses.


@pytest.mark.parametrize("bad_spot", [float("nan"), float("inf"), float("-inf"), 0.0, -5.0])
@pytest.mark.parametrize("opt_type", ["call", "put"])
def test_expired_option_price_without_usable_spot_is_none(bad_spot, opt_type):
    from datetime import datetime, timezone

    from data.paper_account_store import resolve_option_price_per_share

    now = datetime(2026, 11, 25, tzinfo=timezone.utc)
    assert resolve_option_price_per_share("AAPL", "2026-11-20", 100.0, opt_type, bad_spot, now) is None


def test_expired_option_price_with_real_spot_is_intrinsic():
    from datetime import datetime, timezone

    from data.paper_account_store import resolve_option_price_per_share

    now = datetime(2026, 11, 25, tzinfo=timezone.utc)
    assert resolve_option_price_per_share("AAPL", "2026-11-20", 100.0, "call", 120.0, now) == 20.0
    assert resolve_option_price_per_share("AAPL", "2026-11-20", 100.0, "put", 120.0, now) == 0.0
    assert resolve_option_price_per_share("AAPL", "2026-11-20", 100.0, "put", 80.0, now) == 20.0
    assert resolve_option_price_per_share("AAPL", "2026-11-20", 100.0, "call", None, now) is None


# ---------------------------------------------------------------------------
# closed_trades_for_strategies (M1's read: execution/module_sleeve_study.py)
# ---------------------------------------------------------------------------

def test_closed_trades_for_strategies_returns_tagged_rows_oldest_exit_first(store, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0.0, raising=False)
    sid, other = "module/aroon_trend", "module/control_random"
    assert store.apply_fill("b1", "AAA", "buy", 90.0, 10.0, strategy_id=sid)
    assert store.apply_fill("s1", "AAA", "sell", 30.0, 11.0, strategy_id=sid,
                            status="partially_filled", ordered_qty=90.0)
    assert store.apply_fill("s2", "AAA", "sell", 60.0, 12.0, strategy_id=sid)
    assert store.apply_fill("b2", "BBB", "buy", 10.0, 10.0, strategy_id=other)
    assert store.apply_fill("s3", "BBB", "sell", 10.0, 9.0, strategy_id=other)
    rows = store.closed_trades_for_strategies([sid])
    assert [r["strategy_id"] for r in rows] == [sid, sid]
    assert [r["partial_close"] for r in rows] == [True, False]
    assert rows[0]["entry_ts"] == rows[1]["entry_ts"] is not None
    assert [r["trade_id"] for r in rows] == sorted(r["trade_id"] for r in rows)
    for key in ("qty", "entry_price", "exit_ts", "realized_pnl", "realized_pnl_pct", "side", "symbol"):
        assert key in rows[0]
    assert {r["strategy_id"] for r in store.closed_trades_for_strategies([sid, other])} == {sid, other}
    assert store.closed_trades_for_strategies([]) == []
    assert store.closed_trades_for_strategies(["module/none"]) == []
    # The merged round trip is the read's unit: one trip, P&L over the total notional.
    from execution import module_sleeve_study as m1
    from execution.model_trade_policy import merge_round_trips

    [trip] = merge_round_trips(rows, strategy_key="strategy_id", qty_key="qty")
    assert trip["qty"] == pytest.approx(90.0)
    assert trip["realized_pnl_pct"] == pytest.approx(trip["realized_pnl"] / 900.0)
    assert m1.study_trips(rows)["dropped"][sid]["before_registration"] + len(
        m1.study_trips(rows)["trips"][sid]) == 1


def test_closed_trades_for_strategies_without_the_table_is_empty(tmp_path):
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()
    s = PaperAccountStore(db_url=f"sqlite:///{db}", readonly=True)
    assert s.closed_trades_for_strategies(["module/aroon_trend"]) == []


def test_closed_trades_for_strategies_raises_when_the_database_cannot_open(readonly_store):
    """A missing or unopenable file is an error, never "no trades": M1 would
    otherwise read zero trips (and at its hard stop freeze an empty read)."""
    with pytest.raises(Exception):
        readonly_store.closed_trades_for_strategies(["module/aroon_trend"])


def test_closed_trades_for_strategies_refuses_an_untagged_schema(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE paper_closed_trades (trade_id INTEGER PRIMARY KEY, strategy_id TEXT, "
                "symbol TEXT, side TEXT, qty REAL, entry_ts DATETIME, entry_price REAL, exit_ts DATETIME, "
                "exit_price REAL, commission REAL, realized_pnl REAL, realized_pnl_pct REAL, "
                "close_reason TEXT)")
    con.commit()
    con.close()
    s = PaperAccountStore(db_url=f"sqlite:///{db}", readonly=True)
    with pytest.raises(RuntimeError, match="partial_close"):
        s.closed_trades_for_strategies(["module/aroon_trend"])


def test_closed_trades_for_strategies_raises_on_a_database_error(store, monkeypatch):
    from sqlalchemy.exc import OperationalError

    def boom(*a, **k):
        raise OperationalError("select", {}, Exception("locked"))

    monkeypatch.setattr(store, "Session", boom)
    with pytest.raises(Exception):
        store.closed_trades_for_strategies(["module/aroon_trend"])


class TestSplitFullCheckRecords:
    """``paper_corporate_action_full_checks``: the lab split gate's last-full-check record."""

    def _store(self, tmp_path, **kw):
        return PaperAccountStore(db_url=f"sqlite:///{tmp_path / 'fc.db'}", **kw)

    def test_upsert_and_read_back(self, tmp_path):
        from datetime import datetime

        st = self._store(tmp_path)
        assert st.split_full_checks(["x"]) == {}
        a1, a2 = datetime(2026, 11, 20, 15), datetime(2026, 11, 10, 15)
        st.mark_split_full_check("x", "2026-12-01", a1)
        assert st.split_full_checks(["X", "Y"]) == {"X": ("2026-12-01", a1)}
        st.mark_split_full_check("X", "2026-12-03", a2)            # upsert, one row per symbol
        assert st.split_full_checks(["X"]) == {"X": ("2026-12-03", a2)}

    def test_read_only_store_reads_empty_and_refuses_writes(self, tmp_path):
        from datetime import datetime

        st = self._store(tmp_path)
        st.mark_split_full_check("X", "2026-12-01", datetime(2026, 11, 20))
        ro = self._store(tmp_path, readonly=True)
        assert ro.split_full_checks(["X"]) == {}                   # forces the full path
        with pytest.raises(RuntimeError):
            ro.mark_split_full_check("X", "2026-12-01", datetime(2026, 11, 20))

    def test_missing_table_reads_empty_and_reset_keeps_records(self, tmp_path):
        from datetime import datetime
        from sqlalchemy import text

        st = self._store(tmp_path)
        st.mark_split_full_check("X", "2026-12-01", datetime(2026, 11, 20))
        st.reset_account(1000.0)
        assert "X" in st.split_full_checks(["X"])
        with st.engine.begin() as c:
            c.execute(text("DROP TABLE paper_corporate_action_full_checks"))
        assert st.split_full_checks(["X"]) == {}


class TestDividendFullCheckRecords:
    """The same table keyed ``(symbol, "dividend")``: the lab dividend gate's record (2026-12-04)."""

    def _store(self, tmp_path, **kw):
        return PaperAccountStore(db_url=f"sqlite:///{tmp_path / 'fcd.db'}", **kw)

    def test_upsert_per_action_type_and_split_wrappers_unchanged(self, tmp_path):
        from datetime import datetime

        st = self._store(tmp_path)
        a1, a2, a3 = datetime(2026, 11, 20, 15), datetime(2026, 11, 10, 15), datetime(2026, 11, 1, 15)
        assert st.corporate_action_full_checks(["x"], "dividend") == {}
        st.mark_corporate_action_full_check("x", "2026-12-01", a1, "dividend")
        st.mark_split_full_check("X", "2026-11-30", a3)
        assert st.corporate_action_full_checks(["X", "Y"], "dividend") == {"X": ("2026-12-01", a1)}
        assert st.split_full_checks(["X"]) == {"X": ("2026-11-30", a3)}      # a separate record
        assert st.corporate_action_full_checks(["X"], "split") == {"X": ("2026-11-30", a3)}
        st.mark_corporate_action_full_check("X", "2026-12-03", a2, "dividend")   # upsert
        assert st.corporate_action_full_checks(["X"], "dividend") == {"X": ("2026-12-03", a2)}
        assert st.split_full_checks(["X"]) == {"X": ("2026-11-30", a3)}

    def test_per_ledger_files_are_separate(self, tmp_path):
        from datetime import datetime

        lab = PaperAccountStore(db_url=f"sqlite:///{tmp_path / 'lab.db'}", ledger="lab")
        main = PaperAccountStore(db_url=f"sqlite:///{tmp_path / 'main.db'}")
        lab.mark_corporate_action_full_check("X", "2026-12-01", datetime(2026, 11, 20), "dividend")
        assert main.corporate_action_full_checks(["X"], "dividend") == {}

    def test_read_only_reads_empty_and_refuses_writes_and_reset_keeps_records(self, tmp_path):
        from datetime import datetime
        from sqlalchemy import text

        st = self._store(tmp_path)
        st.mark_corporate_action_full_check("X", "2026-12-01", datetime(2026, 11, 20), "dividend")
        ro = self._store(tmp_path, readonly=True)
        assert ro.corporate_action_full_checks(["X"], "dividend") == {}
        with pytest.raises(RuntimeError):
            ro.mark_corporate_action_full_check("X", "2026-12-01", datetime(2026, 11, 20), "dividend")
        st.reset_account(1000.0)
        assert "X" in st.corporate_action_full_checks(["X"], "dividend")
        with st.engine.begin() as c:
            c.execute(text("DROP TABLE paper_corporate_action_full_checks"))
        assert st.corporate_action_full_checks(["X"], "dividend") == {}


def test_unpriced_marks_warning_logs_once_per_symbol_set(store, monkeypatch, caplog):
    """get_account() and get_open_positions() both resolve prices; the
    'no live mark' warning is logged once per (ET date, symbol set), repeats
    at DEBUG. Valuation is unchanged: cost basis + the unpriced flag."""
    import logging

    monkeypatch.setattr("data.paper_account_store._UNPRICED_WARNED", set(), raising=False)
    with patch("data.paper_account_store._fetch_stock_prices", return_value={}):
        store.apply_fill("unpriced_buy_1", "ZZZ", "buy", 10.0, 50.0, 0.0)
        caplog.clear()
        caplog.set_level(logging.DEBUG, logger="data.paper_account_store")
        positions = store._detach_positions(store.get_open_positions())
        first = store._resolve_position_prices(positions)
        second = store._resolve_position_prices(positions)

    marks = [r for r in caplog.records if "no live mark" in r.getMessage()]
    warnings = [r for r in marks if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "ZZZ" in warnings[0].getMessage()
    assert any(r.levelno == logging.DEBUG for r in marks)
    # valuation unchanged: cost basis, flagged unpriced, never a stale price
    assert first["ZZZ"] == 50.0 and second["ZZZ"] == 50.0
    assert first.unpriced == ("ZZZ",) and second.unpriced == ("ZZZ",)
