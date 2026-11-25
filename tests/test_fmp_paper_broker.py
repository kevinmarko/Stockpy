"""tests/test_fmp_paper_broker.py

Sync test functions driving the broker's async methods via asyncio.run() --
matches this repo's established pattern for broker tests; this
codebase has no pytest-asyncio/anyio plugin registered, and pytest.ini's
--strict-markers makes an unregistered @pytest.mark.anyio fail collection
outright rather than silently no-op.
"""
import asyncio
import os
from unittest.mock import patch

import pytest

from execution.fmp_paper_broker import FMPPaperBroker
from execution.broker_base import OrderIntent, OrderSide, OrderType, OrderStatus
from execution.order_manager import OrderManager
from execution.kill_switch import GlobalKillSwitch
from settings import settings


def _db_url() -> str:
    """File-backed DB: submit_order now runs store I/O in a worker thread, and a
    ``:memory:`` SQLite DB is private to each thread's connection."""
    import tempfile
    return "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="fmp_paper_"), "paper.db")


@pytest.fixture(autouse=True)
def _no_quote_age_check_by_default(monkeypatch):
    """Most fixtures here carry no quote timestamp; the stale-quote rule has
    its own tests below that re-enable it explicitly."""
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0.0, raising=False)


def _intent(**overrides):
    defaults = {
        "strategy_id": "test_strat",
        "symbol": "AAPL",
        "side": OrderSide.BUY,
        "qty": 10.0,
        "order_type": OrderType.MARKET,
        "client_order_id": "test_order_1",
    }
    defaults.update(overrides)
    return OrderIntent(**defaults)


def test_submit_order_success():
    broker = FMPPaperBroker(db_url=_db_url())
    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0, "marketCap": 2e12}]):
        result = asyncio.run(broker.submit_order(_intent()))

    assert result.status == OrderStatus.FILLED
    assert result.filled_qty == 10.0
    assert result.filled_avg_price == 150.0

    event = asyncio.run(broker.stream_queue.get())
    assert event.event_type == "fill"
    assert event.client_order_id == "test_order_1"
    assert event.filled_qty == 10.0


def test_submit_order_fmp_empty_quote_is_an_error_not_a_crash():
    broker = FMPPaperBroker(db_url=_db_url())
    with patch("data.fmp_client.quote", return_value=[]):
        result = asyncio.run(broker.submit_order(_intent(client_order_id="test_order_2")))

    assert result.status == OrderStatus.ERROR
    assert "not found" in result.error_message.lower()


def test_submit_order_fmp_exception_is_an_error_not_a_crash():
    broker = FMPPaperBroker(db_url=_db_url())
    with patch("data.fmp_client.quote", side_effect=RuntimeError("network down")):
        result = asyncio.run(broker.submit_order(_intent(client_order_id="test_order_2b")))

    assert result.status == OrderStatus.ERROR
    assert "network down" in result.error_message


def test_submit_order_invalid_price_is_rejected():
    broker = FMPPaperBroker(db_url=_db_url())
    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 0.0}]):
        result = asyncio.run(broker.submit_order(_intent(client_order_id="test_order_2c")))

    assert result.status == OrderStatus.ERROR
    assert "invalid price" in result.error_message.lower()


def test_submit_order_dry_run_never_touches_quote_or_store():
    """dry_run=True must short-circuit before any quote fetch or store write
    -- the dry-run pattern every broker adapter shares (Finding 10)."""
    broker = FMPPaperBroker(db_url=_db_url())
    intent = _intent(client_order_id="dry_run_order")
    intent.dry_run = True
    with patch("data.fmp_client.quote") as mock_quote:
        result = asyncio.run(broker.submit_order(intent))
        mock_quote.assert_not_called()

    assert result.status == OrderStatus.ACCEPTED
    assert result.broker_order_id is None
    # Store must be untouched -- no order recorded, no fill applied.
    assert broker.store.get_orders() == []
    assert broker.store.get_open_positions() == []


def test_submit_order_missing_market_cap_uses_none_not_zero():
    """A quote payload missing marketCap must feed TieredCostModel a real
    None, not a fabricated 0.0 -- a fabricated 0.0 routes to the smallest
    ('illiquid', 20.0 bps) liquidity tier instead of the unknown-market-cap
    ('large_cap', 1.0 bps) fallback, a ~20x cost misclassification
    (Finding 21)."""
    broker = FMPPaperBroker(db_url=_db_url())
    captured = {}
    real_calc = broker.cost_model.calculate_cost

    def spy_calc(*args, **kwargs):
        captured["market_cap"] = kwargs.get("market_cap")
        return real_calc(*args, **kwargs)

    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0}]), \
         patch.object(broker.cost_model, "calculate_cost", side_effect=spy_calc):
        result = asyncio.run(broker.submit_order(_intent(client_order_id="no_mcap")))

    assert result.status == OrderStatus.FILLED
    assert captured["market_cap"] is None
    assert broker.cost_model.get_liquidity_tier(captured["market_cap"]) == "large_cap"


def test_submit_order_fills_multi_leg_options_order():
    # Multi-leg options orders with leg pricing execute atomically via FMPPaperBroker
    broker = FMPPaperBroker(db_url=_db_url())
    intent = _intent(
        strategy_id="bull_call_spread",
        symbol="AAPL",
        qty=2.0,
        legs=[
            {"symbol": "AAPL 2026-09-18 $150.00 CALL", "ratio_qty": 1.0, "side": OrderSide.BUY, "price": 2.50},
            {"symbol": "AAPL 2026-09-18 $155.00 CALL", "ratio_qty": 1.0, "side": OrderSide.SELL, "price": 1.00},
        ]
    )
    result = asyncio.run(broker.submit_order(intent))

    assert result.status == OrderStatus.FILLED
    assert result.filled_qty == 2.0
    assert result.filled_avg_price == 1.50

    positions = broker.store.get_open_positions()
    assert len(positions) == 2
    long_leg = next(p for p in positions if "$150.00" in p.symbol)
    short_leg = next(p for p in positions if "$155.00" in p.symbol)
    assert long_leg.qty == 2.0
    assert short_leg.qty == -2.0



@pytest.mark.parametrize("bad_price", [float("nan"), float("inf")])
def test_submit_order_rejects_non_finite_option_leg_price(bad_price):
    """Bug sweep 2026-11 (data layer, P4): `leg_price <= 0` is False for NaN,
    so a NaN leg price used to reach the paper ledger as a real fill price.
    It must be rejected as a missing price before any ledger write."""
    broker = FMPPaperBroker(db_url=_db_url())
    cash_before = broker.store.get_account().cash
    intent = _intent(
        strategy_id="bull_call_spread", symbol="AAPL", qty=1.0,
        legs=[
            {"symbol": "AAPL 2026-09-18 $150.00 CALL", "ratio_qty": 1.0, "side": OrderSide.BUY, "price": 2.50},
            {"symbol": "AAPL 2026-09-18 $155.00 CALL", "ratio_qty": 1.0, "side": OrderSide.SELL, "price": bad_price},
        ],
    )
    result = asyncio.run(broker.submit_order(intent))
    assert result.status == OrderStatus.REJECTED
    assert "missing price for option leg" in (result.error_message or "").lower()
    assert broker.store.get_open_positions() == []
    assert broker.store.get_account().cash == pytest.approx(cash_before)


def test_submit_order_rejects_non_positive_quantity():
    broker = FMPPaperBroker(db_url=_db_url())
    with patch("data.fmp_client.quote") as mock_quote:
        result = asyncio.run(broker.submit_order(_intent(qty=0.0)))
        mock_quote.assert_not_called()

    assert result.status == OrderStatus.REJECTED
    assert "invalid order quantity" in result.error_message.lower()


@pytest.mark.parametrize("qty", [float("nan"), float("inf"), -1.0])
def test_submit_order_rejects_non_finite_quantity(qty):
    # NaN is False for `qty <= 0`, so a NaN qty used to slip through to the fill.
    broker = FMPPaperBroker(db_url=_db_url())
    with patch("data.fmp_client.quote") as mock_quote:
        result = asyncio.run(broker.submit_order(_intent(qty=qty)))
        mock_quote.assert_not_called()
    assert result.status == OrderStatus.REJECTED
    assert "invalid order quantity" in result.error_message.lower()


def test_submit_order_rejects_nan_quote_price():
    broker = FMPPaperBroker(db_url=_db_url())
    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": float("nan")}]):
        result = asyncio.run(broker.submit_order(_intent()))
    assert result.status == OrderStatus.ERROR
    assert "invalid price" in result.error_message.lower()
    assert broker.store.get_open_positions() == []


def test_submit_order_marketable_limit_buy_fills_at_quote():
    # BUY limit at $160, quote is $150 -- already marketable (better than
    # asked), fills for real like a real broker's price improvement.
    broker = FMPPaperBroker(db_url=_db_url())
    intent = _intent(order_type=OrderType.LIMIT, limit_price=160.0)
    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0}]):
        result = asyncio.run(broker.submit_order(intent))

    assert result.status == OrderStatus.FILLED
    assert result.filled_avg_price == 150.0


def test_submit_order_unmarketable_limit_buy_is_rejected_not_mis_filled():
    # BUY limit at $100, quote is $150 -- not marketable. V1 has no
    # resting-order book, so this must be an honest rejection, never a
    # fill at a price the order never asked for.
    broker = FMPPaperBroker(db_url=_db_url())
    intent = _intent(order_type=OrderType.LIMIT, limit_price=100.0)
    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0}]):
        result = asyncio.run(broker.submit_order(intent))

    assert result.status == OrderStatus.REJECTED
    assert "not marketable" in result.error_message.lower()


def test_submit_order_unmarketable_limit_sell_is_rejected():
    # SELL limit at $160, quote is $150 -- asking for more than the market
    # will pay right now, not marketable.
    broker = FMPPaperBroker(db_url=_db_url())
    intent = _intent(side=OrderSide.SELL, order_type=OrderType.LIMIT, limit_price=160.0)
    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0}]):
        result = asyncio.run(broker.submit_order(intent))

    assert result.status == OrderStatus.REJECTED


def test_submit_order_limit_missing_limit_price_is_rejected():
    broker = FMPPaperBroker(db_url=_db_url())
    intent = _intent(order_type=OrderType.LIMIT, limit_price=None)
    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0}]):
        result = asyncio.run(broker.submit_order(intent))

    assert result.status == OrderStatus.REJECTED
    assert "limit_price" in result.error_message.lower()


def test_submit_order_insufficient_funds():
    # A tiny starting cash balance guarantees apply_fill's real insufficient-
    # funds path fires -- not a mocked store, the actual PaperAccountStore.
    from db_config import session_scope
    from data.paper_account_store import PaperAccount

    broker = FMPPaperBroker(db_url=_db_url())
    with session_scope(broker.store.Session) as session:
        acc = session.query(PaperAccount).filter_by(id=1).first()
        acc.cash_balance = 10.0

    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0}]):
        result = asyncio.run(broker.submit_order(_intent(client_order_id="test_order_3")))

    assert result.status == OrderStatus.REJECTED
    assert "insufficient" in result.error_message.lower()


def test_submit_order_readonly_mode_never_writes(tmp_path):
    # create_readonly_db_engine deliberately raises for :memory: (an
    # unenforceable read-only guarantee on an empty, private db) -- use a
    # real (missing) file, matching test_paper_account_store.py's
    # readonly_store fixture.
    broker = FMPPaperBroker(db_url=f"sqlite:///{tmp_path / 'missing.db'}", readonly=True)
    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0}]):
        result = asyncio.run(broker.submit_order(_intent()))

    assert result.status == OrderStatus.ERROR
    assert "readonly" in result.error_message.lower()


def test_cancel_order_returns_false_orders_fill_immediately():
    broker = FMPPaperBroker(db_url=_db_url())
    assert asyncio.run(broker.cancel_order("any_id")) is False


def test_get_account_and_positions_reflect_a_real_fill(tmp_path):
    # :memory: is one private db PER CONNECTION -- get_open_positions/
    # get_account run through asyncio.to_thread (a different real OS
    # thread), which would silently see an empty, table-less database. A
    # real file matches actual production usage and avoids that footgun.
    broker = FMPPaperBroker(db_url=f"sqlite:///{tmp_path / 'paper.db'}")
    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0}]):
        asyncio.run(broker.submit_order(_intent()))

    with patch("data.paper_account_store._fetch_stock_prices", return_value={'AAPL': 150.0}):
        positions = asyncio.run(broker.get_open_positions())
        account = asyncio.run(broker.get_account())

    assert len(positions) == 1
    assert positions[0].symbol == "AAPL"
    assert positions[0].qty == 10.0
    assert account.cash < settings.FMP_PAPER_STARTING_CASH  # starting cash minus the fill cost


def test_get_orders_returns_recorded_fill(tmp_path):
    broker = FMPPaperBroker(db_url=f"sqlite:///{tmp_path / 'paper.db'}")
    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0}]):
        asyncio.run(broker.submit_order(_intent()))

    orders = asyncio.run(broker.get_orders())
    assert len(orders) == 1
    assert orders[0].status == OrderStatus.FILLED
    assert orders[0].client_order_id == "test_order_1"


# ---------------------------------------------------------------------------
# Integration: dropping into OrderManager gets kill-switch/dry-run gating
# for free, with no separate wiring -- confirms the "drop-in broker" design
# goal actually holds for FMPPaperBroker.
# ---------------------------------------------------------------------------


def test_order_manager_dry_run_never_touches_the_broker(tmp_path):
    broker = FMPPaperBroker(db_url=_db_url())
    kill_switch = GlobalKillSwitch(sentinel_file=tmp_path / "KILL_SWITCH")
    manager = OrderManager(broker, dry_run=True, kill_switch=kill_switch)

    with patch("data.fmp_client.quote") as mock_quote:
        result = asyncio.run(
            manager.submit_order_with_idempotency(_intent(client_order_id=None))
        )
        mock_quote.assert_not_called()

    assert result.status == OrderStatus.ACCEPTED
    assert result.broker_order_id is None


def test_order_manager_kill_switch_blocks_submission(tmp_path):
    from execution.kill_switch import KillSwitchActiveError

    broker = FMPPaperBroker(db_url=_db_url())
    kill_switch = GlobalKillSwitch(sentinel_file=tmp_path / "KILL_SWITCH")
    kill_switch.activate("test halt")
    manager = OrderManager(broker, kill_switch=kill_switch)

    with patch("data.fmp_client.quote") as mock_quote:
        with pytest.raises(KillSwitchActiveError):
            asyncio.run(manager.submit_order_with_idempotency(_intent(client_order_id=None)))
        mock_quote.assert_not_called()


def test_order_manager_live_submission_reaches_the_paper_broker(tmp_path):
    broker = FMPPaperBroker(db_url=_db_url())
    kill_switch = GlobalKillSwitch(sentinel_file=tmp_path / "KILL_SWITCH")
    manager = OrderManager(broker, dry_run=False, kill_switch=kill_switch)

    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0}]):
        result = asyncio.run(
            manager.submit_order_with_idempotency(_intent(client_order_id=None))
        )

    assert result.status == OrderStatus.FILLED
    assert result.filled_avg_price == 150.0


# ---------------------------------------------------------------------------
# Stale-quote rejection (holiday / early close / halt)
# ---------------------------------------------------------------------------

def _with_max_age(monkeypatch, seconds=900.0):
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", seconds, raising=False)


def test_stale_quote_is_rejected(monkeypatch):
    import time as _time
    _with_max_age(monkeypatch)
    broker = FMPPaperBroker(db_url=_db_url())
    old = _time.time() - 3 * 3600
    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0, "timestamp": old}]):
        result = asyncio.run(broker.submit_order(_intent(client_order_id="stale_1")))
    assert result.status == OrderStatus.REJECTED
    assert "stale quote" in result.error_message.lower()
    assert broker.store.get_open_positions() == []


def test_quote_without_timestamp_is_rejected(monkeypatch):
    _with_max_age(monkeypatch)
    broker = FMPPaperBroker(db_url=_db_url())
    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0}]):
        result = asyncio.run(broker.submit_order(_intent(client_order_id="stale_2")))
    assert result.status == OrderStatus.REJECTED
    assert "no timestamp" in result.error_message.lower()


def test_fresh_quote_fills(monkeypatch):
    import time as _time
    _with_max_age(monkeypatch)
    broker = FMPPaperBroker(db_url=_db_url())
    with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 150.0, "timestamp": _time.time() - 30}]):
        result = asyncio.run(broker.submit_order(_intent(client_order_id="fresh_1")))
    assert result.status == OrderStatus.FILLED


# ---------------------------------------------------------------------------
# A/B/C rule-testing arm tag (OrderIntent.experiment_arm)
# ---------------------------------------------------------------------------

def _arm_entry_ctx():
    import pandas as pd
    from execution import trade_context as tc

    row = pd.Series({"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Score": 82,
                     "Kelly Target": 0.05, "Price": 100.0})
    return tc.build_entry_context(row, sizing_source="kelly", effective_weight=0.05,
                                  equity=100_000.0, price=100.0)


def _arm_values(broker, table):
    import sqlite3

    path = str(broker.store.engine.url.database)
    con = sqlite3.connect(path)
    try:
        return [r[0] for r in con.execute(f"SELECT experiment_arm FROM {table}")]
    finally:
        con.close()


def _arm_quote(price):
    return patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": price, "marketCap": 2e12}])


def test_experiment_arm_is_written_on_buy_and_close():
    arm = "s2_atr_stop:B"
    broker = FMPPaperBroker(db_url=_db_url())
    with _arm_quote(100.0):
        buy = asyncio.run(broker.submit_order(_intent(
            client_order_id="arm_buy", experiment_arm=arm, decision_context=_arm_entry_ctx())))
    assert buy.status == OrderStatus.FILLED
    assert _arm_values(broker, "paper_orders") == [arm]
    assert _arm_values(broker, "paper_positions") == [arm]
    assert _arm_values(broker, "paper_entry_snapshots") == [arm]

    with _arm_quote(110.0):
        sell = asyncio.run(broker.submit_order(_intent(
            client_order_id="arm_sell", side=OrderSide.SELL, experiment_arm=arm)))
    assert sell.status == OrderStatus.FILLED
    assert _arm_values(broker, "paper_closed_trades") == [arm]
    assert set(_arm_values(broker, "paper_orders")) == {arm}


def test_experiment_arm_absent_leaves_null():
    broker = FMPPaperBroker(db_url=_db_url())
    with _arm_quote(100.0):
        asyncio.run(broker.submit_order(_intent(client_order_id="plain_buy",
                                                decision_context=_arm_entry_ctx())))
    with _arm_quote(110.0):
        asyncio.run(broker.submit_order(_intent(client_order_id="plain_sell", side=OrderSide.SELL)))
    for table in ("paper_orders", "paper_entry_snapshots", "paper_closed_trades"):
        vals = _arm_values(broker, table)
        assert vals and all(v is None for v in vals), table


def test_experiment_arm_does_not_change_client_order_id(tmp_path):
    from datetime import datetime, timezone

    class _Rec:
        def __init__(self):
            self.submitted = []

        async def submit_order(self, intent):
            from execution.broker_base import OrderResult
            self.submitted.append(intent)
            return OrderResult(client_order_id=intent.client_order_id, broker_order_id="b",
                               status=OrderStatus.FILLED)

    ts = datetime(2026, 10, 5, 15, 0, tzinfo=timezone.utc)
    ids = []
    for arm in (None, "s2_atr_stop:B"):
        om = OrderManager(_Rec(), dry_run=False,
                          kill_switch=GlobalKillSwitch(sentinel_file=tmp_path / f"KS_{arm}"))
        intent = OrderIntent(strategy_id="main_pipeline", symbol="AAPL", side=OrderSide.BUY,
                             qty=12.5, experiment_arm=arm)
        asyncio.run(om.submit_order_with_idempotency(intent, timestamp=ts))
        ids.append(intent.client_order_id)
    assert ids[0] == ids[1]
    src = open(os.path.join(os.path.dirname(__file__), "..", "execution", "order_manager.py")).read()
    assert "experiment_arm" not in src


@pytest.mark.parametrize("bad_cap", [float("nan"), float("inf"), float("-inf"), "NaN"])
def test_submit_order_nonfinite_market_cap_uses_none(bad_cap):
    """A non-finite marketCap (NaN, +/-inf, or the JSON string "NaN") is an
    unmeasured cap: the broker must hand TieredCostModel a real None, not a
    value that looks like a measurement. NaN is truthy, so the old
    `float(raw) if raw else None` let it through (execution sweep P2)."""
    broker = FMPPaperBroker(db_url=_db_url())
    captured = {}
    real_calc = broker.cost_model.calculate_cost

    def spy_calc(*args, **kwargs):
        captured["market_cap"] = kwargs.get("market_cap")
        return real_calc(*args, **kwargs)

    quote = [{"symbol": "AAPL", "price": 150.0, "marketCap": bad_cap}]
    with patch("data.fmp_client.quote", return_value=quote), \
         patch.object(broker.cost_model, "calculate_cost", side_effect=spy_calc):
        result = asyncio.run(broker.submit_order(_intent(client_order_id=f"bad_mcap_{bad_cap}")))

    assert result.status == OrderStatus.FILLED
    assert captured["market_cap"] is None
