"""Realized Slippage is the entry fill against the price the decision used.

It used to compare the entry with the latest market price, which is the
trade's price drift: a stock bought at 100 and now at 200 showed -50%.
"""
from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine, text

from evaluation_engine import EvaluationEngine
from execution.trade_context import entry_slippage, entry_slippage_by_trade
from transactions_store import TransactionsStore

ENTRY = pd.Timestamp("2026-06-01 14:30")
EXIT = pd.Timestamp("2026-06-12 19:00")


def _context(price):
    return json.dumps({"price_at_decision": price})


@pytest.mark.parametrize("fill, side, decision, expected", [
    (100.10, "buy", 100.0, 0.001),
    (99.90, "long", 100.0, -0.001),
    (99.90, "short", 100.0, 0.001),  # a short that sold lower got a worse fill
    (100.10, "sell", 100.0, -0.001),
])
def test_positive_is_a_worse_fill_on_either_side(fill, side, decision, expected):
    assert entry_slippage(fill, side, _context(decision)) == pytest.approx(expected)


@pytest.mark.parametrize("fill, side, context", [
    (100.0, "buy", None),
    (100.0, "buy", "not json"),
    (100.0, "buy", "[1]"),
    (100.0, "buy", _context(None)),
    (100.0, "buy", _context(0.0)),
    (float("nan"), "buy", _context(100.0)),
    (None, "buy", _context(100.0)),
    (100.0, None, _context(100.0)),
])
def test_an_unrecorded_input_is_unavailable_not_zero(fill, side, context):
    assert entry_slippage(fill, side, context) is None


@pytest.mark.parametrize("ratios", [[4.0], [0.1], [2.0, 3.0]])
def test_a_split_while_held_is_not_slippage(ratios):
    # paper_account_store._adjust_entry_snapshot_for_split rebases entry_price only.
    fill = 100.10
    for r in ratios:
        fill /= r
    context = json.dumps({"price_at_decision": 100.0, "corporate_actions": [
        {"action": "split", "ex_date": "2026-06-05", "ratio": r} for r in ratios]})
    assert entry_slippage(fill, "buy", context) == pytest.approx(0.001)


def test_a_split_applied_by_the_real_store_code():
    from types import SimpleNamespace

    from data.paper_account_store import PaperAccountStore

    snap = SimpleNamespace(entry_price=400.4, qty=10.0, key_indicators_json=_context(400.0))
    query = SimpleNamespace(filter_by=lambda **_: SimpleNamespace(first=lambda: snap))
    session = SimpleNamespace(query=lambda _model: query)
    assert PaperAccountStore._adjust_entry_snapshot_for_split(session, "s1", 4.0, "AAPL", "2026-06-05")
    assert snap.entry_price == pytest.approx(100.1)
    assert entry_slippage(snap.entry_price, "buy", snap.key_indicators_json) == pytest.approx(0.001)


def test_a_split_with_no_usable_ratio_is_unavailable():
    context = json.dumps({"price_at_decision": 100.0, "corporate_actions": [{"action": "split", "ratio": None}]})
    assert entry_slippage(25.0, "buy", context) is None


def _ledger(tmp_path, *, decision=100.0, fill=100.10, with_paper=True):
    store = TransactionsStore(db_url=f"sqlite:///{tmp_path / 'ledger.db'}")
    trade_id = store.record_trade(symbol="AAPL", side="long", entry_ts=ENTRY, entry_price=fill,
                                  shares=10, strategy="main_pipeline")
    store.close_trade(trade_id=trade_id, exit_ts=EXIT, exit_price=150.0)
    if with_paper:
        with store.engine.begin() as conn:
            conn.execute(text("CREATE TABLE paper_closed_trades "
                              "(trade_id INTEGER, bridged_trade_id INTEGER, entry_snapshot_id TEXT)"))
            conn.execute(text("CREATE TABLE paper_entry_snapshots "
                              "(snapshot_id TEXT, entry_price REAL, side TEXT, key_indicators_json TEXT)"))
            conn.execute(text("INSERT INTO paper_closed_trades VALUES (1, :t, 's1')"), {"t": trade_id})
            conn.execute(text("INSERT INTO paper_entry_snapshots VALUES ('s1', :f, 'buy', :c)"),
                         {"f": fill, "c": _context(decision)})
    return store, trade_id


def _bars(last_close):
    index = pd.bdate_range("2026-05-25", "2026-06-30")
    close = np.linspace(100.0, last_close, len(index))
    return pd.DataFrame({"Open": close, "High": close + 3, "Low": close - 3, "Close": close,
                         "Volume": 1e6}, index=index)


@pytest.mark.parametrize("last_close", [50.0, 200.0])
def test_a_later_price_move_is_not_slippage(tmp_path, last_close):
    store, _ = _ledger(tmp_path)
    df = pd.DataFrame({"Symbol": ["AAPL"], "Price": [last_close]})
    out = EvaluationEngine().evaluate_portfolio(
        df, data_provider={"AAPL": _bars(last_close)}, transactions_store=store, assess_portfolio_heat=False)
    assert out["Realized Slippage"].iloc[0] == pytest.approx(0.001)


def test_a_trade_without_a_decision_record_is_nan(tmp_path):
    store, trade_id = _ledger(tmp_path, with_paper=False)
    assert entry_slippage_by_trade(store.engine, [trade_id]) == {}
    out = EvaluationEngine().evaluate_portfolio(
        pd.DataFrame({"Symbol": ["AAPL"], "Price": [200.0]}),
        data_provider={"AAPL": _bars(200.0)}, transactions_store=store, assess_portfolio_heat=False)
    assert math.isnan(out["Realized Slippage"].iloc[0])


def test_the_batch_read_covers_many_ids_and_never_raises(tmp_path):
    store, trade_id = _ledger(tmp_path)
    got = entry_slippage_by_trade(store.engine, [trade_id, *range(10_000, 12_000)])
    assert got == {trade_id: pytest.approx(0.001)}
    assert entry_slippage_by_trade(None, [1]) == {}
    assert entry_slippage_by_trade(create_engine("sqlite://"), [1]) == {}
    assert entry_slippage_by_trade(store.engine, [None]) == {}
