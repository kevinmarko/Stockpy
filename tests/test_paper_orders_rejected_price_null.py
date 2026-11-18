"""
tests/test_paper_orders_rejected_price_null.py
==============================================
CONSTRAINT #4 regression for ``PaperAccountStore.get_full_orders`` (the
read path behind ``GET /pilots/paper-broker/orders``): a REJECTED order has
``filled_avg_price=None``, and the serializer used to emit ``"price": 0.0``
for it, which the Paper Broker screen rendered as "$0.00". It must be None.

Kept in its own file (not tests/test_paper_account_store.py) so it does not
collide with concurrent edits to that suite.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from data.paper_account_store import PaperAccountStore


@pytest.fixture
def store():
    return PaperAccountStore(db_url="sqlite:///:memory:")


def test_rejected_order_price_is_none_not_zero(store):
    # 10,000 x $1,000 is far beyond the starting cash -> REJECTED, no fill.
    assert store.apply_fill("rej_1", "TSLA", "buy", 10000.0, 1000.0, 0.0) is False
    orders = store.get_full_orders()
    assert len(orders) == 1
    row = orders[0]
    assert row["status"].lower() == "rejected"
    assert row["price"] is None
    assert row["filled_avg_price"] is None


def test_filled_order_price_is_the_fill_price(store):
    with patch("data.paper_account_store._fetch_stock_prices", return_value={"AAPL": 150.0}):
        assert store.apply_fill("fill_1", "AAPL", "buy", 10.0, 150.0, 0.0) is True
    orders = store.get_full_orders()
    assert len(orders) == 1
    assert orders[0]["price"] == pytest.approx(150.0)
