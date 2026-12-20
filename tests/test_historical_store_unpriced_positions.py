"""
tests/test_historical_store_unpriced_positions.py
=================================================
CONSTRAINT #4 regression for ``HistoricalStore.latest_account_snapshot``:
an unpriced Robinhood holding (current_price / market_value / unrealized_pl
None) must read back as None, not ``or 0.0`` (which also made the P&L%
division raise and the whole snapshot read return None). A legacy row
written before the fix with the ``price or 0.0`` stand-in (price 0.0) also
reads back as unpriced.

Kept in its own file so it does not collide with concurrent edits to
tests/test_historical_store.py.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pytest

from data.historical_store import HistoricalStore
from data.robinhood_portfolio import AccountSnapshot, PortfolioPosition


def _snapshot(*positions: PortfolioPosition) -> AccountSnapshot:
    return AccountSnapshot(
        positions={p.symbol: p for p in positions},
        buying_power=100.0,
        total_equity=1000.0,
        total_dividends=0.0,
        fetched_at=datetime.now(timezone.utc),
    )


def _priced() -> PortfolioPosition:
    return PortfolioPosition(
        symbol="AAPL", quantity=10.0, average_cost=100.0, current_price=110.0,
        market_value=1100.0, unrealized_pl=100.0, unrealized_pl_pct=10.0,
        dividends_received=2.0, name="Apple",
    )


def _unpriced() -> PortfolioPosition:
    return PortfolioPosition(
        symbol="UNPX", quantity=4.0, average_cost=50.0, current_price=None,
        market_value=None, unrealized_pl=None, unrealized_pl_pct=None,
        dividends_received=None, name="Unpriced Co",
    )


def test_unpriced_position_round_trips_as_none(tmp_path):
    store = HistoricalStore(db_path=str(tmp_path / "hs.db"))
    assert store.save_account_snapshot(_snapshot(_priced(), _unpriced())) > 0

    loaded = store.latest_account_snapshot()
    assert loaded is not None
    unpx = loaded.positions["UNPX"]
    assert unpx.quantity == pytest.approx(4.0)
    assert unpx.average_cost == pytest.approx(50.0)
    assert unpx.current_price is None
    assert unpx.market_value is None
    assert unpx.unrealized_pl is None
    assert unpx.unrealized_pl_pct is None
    assert unpx.dividends_received is None

    aapl = loaded.positions["AAPL"]
    assert aapl.current_price == pytest.approx(110.0)
    assert aapl.market_value == pytest.approx(1100.0)
    assert aapl.unrealized_pl == pytest.approx(100.0)
    assert aapl.unrealized_pl_pct == pytest.approx(10.0)


def test_legacy_zero_price_row_reads_back_unpriced(tmp_path):
    """A row written before the fix stored price 0.0, market_value 0.0 and
    unrealized_pl = -cost_basis; it must not resurface as a -100 % loss."""
    db = tmp_path / "hs.db"
    store = HistoricalStore(db_path=str(db))
    snap_id = store.save_account_snapshot(_snapshot(_priced()))
    assert snap_id > 0
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO account_positions (snapshot_id, symbol, qty, avg_cost, current_price,"
            " market_value, unrealized_pl, dividends_received, name)"
            " VALUES (?, 'OLDX', 4.0, 50.0, 0.0, 0.0, -200.0, 0.0, 'Old')",
            (snap_id,),
        )
    pos = store.latest_account_snapshot().positions["OLDX"]
    assert pos.current_price is None
    assert pos.market_value is None
    assert pos.unrealized_pl is None
    assert pos.unrealized_pl_pct is None


def test_zero_cost_basis_reads_back_with_none_pl(tmp_path):
    store = HistoricalStore(db_path=str(tmp_path / "hs.db"))
    free = PortfolioPosition(
        symbol="FREE", quantity=3.0, average_cost=0.0, current_price=20.0,
        market_value=60.0, unrealized_pl=None, unrealized_pl_pct=None,
        dividends_received=0.0, name="Free",
    )
    assert store.save_account_snapshot(_snapshot(free)) > 0
    pos = store.latest_account_snapshot().positions["FREE"]
    assert pos.current_price == pytest.approx(20.0)
    assert pos.market_value == pytest.approx(60.0)
    assert pos.unrealized_pl is None
    assert pos.unrealized_pl_pct is None
