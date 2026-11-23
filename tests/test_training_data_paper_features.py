"""
tests/test_training_data_paper_features.py
=========================================
Tests for the new paper execution features in ml/training_data.py
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from ml.training_data import _pit_ticker_row


def test_pit_ticker_row_with_paper_orders():
    # Setup dummy price history to avoid NaN for technical features
    dates = pd.date_range("2023-01-01", periods=100, freq="B")
    close = pd.Series(np.linspace(100, 110, 100), index=dates)
    # tz-aware as_of_date to test timezone coercion!
    as_of_date = pd.Timestamp("2023-05-01", tz="America/New_York")
    symbol = "AAPL"
    
    # Paper orders history (some outside 30d window, some exactly on/after as_of_date)
    paper_orders = pd.DataFrame([
        # 1. 40 days ago (should be excluded - outside 30d window)
        {"client_order_id": "1", "symbol": "AAPL", "side": "buy", "qty": 10, "target_qty": 10, "filled_qty": 10, "timestamp": pd.Timestamp("2023-03-20")},
        # 2. 15 days ago (should be included)
        {"client_order_id": "2", "symbol": "AAPL", "side": "buy", "qty": 20, "target_qty": 25, "filled_qty": 10, "timestamp": pd.Timestamp("2023-04-16")},
        # 3. 5 days ago (should be included)
        {"client_order_id": "3", "symbol": "AAPL", "side": "sell", "qty": 10, "target_qty": 10, "filled_qty": 10, "timestamp": pd.Timestamp("2023-04-26")},
        # 4. Exactly on as_of_date (should be strictly excluded - lookahead!)
        {"client_order_id": "4", "symbol": "AAPL", "side": "buy", "qty": 100, "target_qty": 100, "filled_qty": 100, "timestamp": pd.Timestamp("2023-05-01")},
        # 5. Different symbol (should be excluded)
        {"client_order_id": "5", "symbol": "MSFT", "side": "buy", "qty": 10, "target_qty": 10, "filled_qty": 10, "timestamp": pd.Timestamp("2023-04-20")},
    ])
    
    row = _pit_ticker_row(close, symbol, as_of_date, paper_orders)
    
    # We expect only orders 2 and 3 to be included in the 30d window.
    # History flag should be 1.0 (metadata for monitoring)
    assert row["paper_has_history_30d"] == 1.0
    
    # Total qty = 20 + 10 = 30
    # Filled qty = 10 + 10 = 20
    # Fill rate = 20 / 30 = 0.666...
    assert pytest.approx(row["paper_fill_rate_30d"], 0.001) == 20 / 30

    # Conviction features
    assert row["paper_order_count_30d"] == 2.0
    # squared CV of [20, 10]: var(ddof=1)=50, mean=15 -> 50/225
    assert pytest.approx(row["paper_size_variance_30d"], 0.001) == 50.0 / 225.0
    # Qty sum = 30. Target qty sum = 25 + 10 = 35. Ratio = 30 / 35.
    assert pytest.approx(row["paper_size_vs_kelly_ratio_30d"], 0.001) == 30.0 / 35.0
    
    # Outcome features - mock doesn't trigger triple_barrier without price movement
    # So we don't assert the exact hit rate here yet, just check they are present or NaN
    assert "paper_hit_rate_30d" in row
    assert "paper_avg_realized_pnl_30d" in row


def test_pit_ticker_row_empty_paper_orders():
    dates = pd.date_range("2023-01-01", periods=100, freq="B")
    close = pd.Series(np.linspace(100, 110, 100), index=dates)
    as_of_date = pd.Timestamp("2023-05-01")
    symbol = "AAPL"
    
    # Empty DataFrame with same columns
    paper_orders = pd.DataFrame(columns=["client_order_id", "symbol", "side", "qty", "filled_qty", "timestamp"])
    
    row = _pit_ticker_row(close, symbol, as_of_date, paper_orders)
    
    assert row["paper_has_history_30d"] == 0.0
    assert np.isnan(row["paper_fill_rate_30d"])
    assert np.isnan(row["paper_order_count_30d"])
    assert np.isnan(row["paper_size_variance_30d"])
    assert np.isnan(row["paper_size_vs_kelly_ratio_30d"])
    assert np.isnan(row["paper_hit_rate_30d"])
    assert np.isnan(row["paper_avg_realized_pnl_30d"])

def test_pit_ticker_row_no_paper_orders_passed():
    dates = pd.date_range("2023-01-01", periods=100, freq="B")
    close = pd.Series(np.linspace(100, 110, 100), index=dates)

    row = _pit_ticker_row(close)

    assert row["paper_has_history_30d"] == 0.0
    assert np.isnan(row["paper_fill_rate_30d"])
    assert np.isnan(row["paper_order_count_30d"])
    assert np.isnan(row["paper_size_variance_30d"])
    assert np.isnan(row["paper_size_vs_kelly_ratio_30d"])
    assert np.isnan(row["paper_hit_rate_30d"])
    assert np.isnan(row["paper_avg_realized_pnl_30d"])






# ── 2026-11-23: model-trade filter + unit-free definitions ────────────────────
from ml.training_data import _paper_features_for_symbol  # noqa: E402


def _closed(**kw):
    base = {"trade_id": 1, "strategy_id": "main_pipeline", "symbol": "AAPL", "qty": 10.0,
            "entry_ts": pd.Timestamp("2023-04-01"), "entry_price": 100.0,
            "exit_ts": pd.Timestamp("2023-04-20"), "realized_pnl": 50.0}
    base.update(kw)
    return base


def test_loaders_drop_non_model_strategies(monkeypatch, tmp_path):
    from sqlalchemy import create_engine
    import ml.training_data as td

    eng = create_engine(f"sqlite:///{tmp_path/'p.db'}")
    pd.DataFrame([
        {"client_order_id": "a", "symbol": "AAPL", "qty": 10, "filled_qty": 10, "strategy_id": "main_pipeline", "timestamp": "2023-04-10"},
        {"client_order_id": "b", "symbol": "AAPL", "qty": 99, "filled_qty": 99, "strategy_id": "manual_trade", "timestamp": "2023-04-11"},
        {"client_order_id": "c", "symbol": "AAPL", "qty": 99, "filled_qty": 99, "strategy_id": None, "timestamp": "2023-04-12"},
    ]).to_sql("paper_orders", eng, index=False)
    pd.DataFrame([
        _closed(trade_id=1, exit_ts="2023-04-20"),
        _closed(trade_id=2, strategy_id="delta_hedge", realized_pnl=-999.0, exit_ts="2023-04-21"),
    ]).to_sql("paper_closed_trades", eng, index=False)

    class _Store:
        engine = eng
        def __init__(self, *a, **k):
            pass

    monkeypatch.setattr("data.paper_account_store.PaperAccountStore", _Store)
    orders = td._load_all_paper_orders()
    trades = td._load_all_paper_closed_trades()
    assert list(orders["client_order_id"]) == ["a"]
    assert list(trades["trade_id"]) == [1]


def test_manual_trade_row_does_not_change_features(monkeypatch):
    import ml.training_data as td
    from execution.model_trade_policy import filter_model_trades

    base = pd.DataFrame([{"symbol": "AAPL", "qty": 10.0, "filled_qty": 10.0, "target_qty": 10.0,
                          "strategy_id": "main_pipeline", "timestamp": pd.Timestamp("2023-04-20")}])
    noisy = pd.concat([base, pd.DataFrame([{"symbol": "AAPL", "qty": 500.0, "filled_qty": 500.0,
                                            "target_qty": 500.0, "strategy_id": "manual_trade",
                                            "timestamp": pd.Timestamp("2023-04-21")}])], ignore_index=True)
    asof = pd.Timestamp("2023-05-01")
    f_clean = _paper_features_for_symbol("AAPL", asof, base, None)
    f_noisy = _paper_features_for_symbol(
        "AAPL", asof, filter_model_trades(noisy, strategy_col="strategy_id", ledger="paper"), None)
    assert pd.Series(f_clean).equals(pd.Series(f_noisy))  # NaN-aware


def test_size_variance_is_squared_cv_and_unit_free():
    asof = pd.Timestamp("2023-05-01")

    def orders(scale):
        return pd.DataFrame({"symbol": "AAPL", "qty": [10.0 * scale, 30.0 * scale],
                             "filled_qty": [1.0, 1.0], "timestamp": [pd.Timestamp("2023-04-10")] * 2})

    a = _paper_features_for_symbol("AAPL", asof, orders(1), None)["paper_size_variance_30d"]
    b = _paper_features_for_symbol("AAPL", asof, orders(1000), None)["paper_size_variance_30d"]
    assert a == pytest.approx(200.0 / 400.0)  # var=200, mean=20
    assert a == pytest.approx(b)
    one = _paper_features_for_symbol("AAPL", asof, orders(1).iloc[:1], None)
    assert one["paper_size_variance_30d"] == 0.0
    zero = orders(1).assign(qty=[0.0, 0.0])
    assert np.isnan(_paper_features_for_symbol("AAPL", asof, zero, None)["paper_size_variance_30d"])


def test_avg_realized_pnl_is_mean_return_on_entry_notional():
    asof = pd.Timestamp("2023-05-01")
    orders = pd.DataFrame({"symbol": ["AAPL"], "qty": [1.0], "filled_qty": [1.0],
                           "timestamp": [pd.Timestamp("2023-04-10")]})
    trades = pd.DataFrame([
        _closed(trade_id=1, entry_price=100.0, qty=10.0, realized_pnl=50.0),    # +5%
        _closed(trade_id=2, entry_price=200.0, qty=5.0, realized_pnl=-30.0),    # -3%
        _closed(trade_id=3, entry_price=float("nan"), qty=5.0, realized_pnl=999.0),  # no notional: skipped
    ])
    out = _paper_features_for_symbol("AAPL", asof, orders, trades)
    assert out["paper_avg_realized_pnl_30d"] == pytest.approx((0.05 - 0.03) / 2)
    # scale-free: 100x the position size and pnl gives the same return
    big = trades.assign(qty=trades["qty"] * 100, realized_pnl=trades["realized_pnl"] * 100)
    assert _paper_features_for_symbol("AAPL", asof, orders, big)["paper_avg_realized_pnl_30d"] == pytest.approx(0.01)
    none_ok = trades.assign(entry_price=0.0)
    assert np.isnan(_paper_features_for_symbol("AAPL", asof, orders, none_ok)["paper_avg_realized_pnl_30d"])
