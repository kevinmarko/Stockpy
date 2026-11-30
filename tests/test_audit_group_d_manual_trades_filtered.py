"""Audit group D (w033): MCP ``execute_paper_trade`` rows ('Manual Trade') are
not model evidence, so ``calibration_curve`` and ``evaluate_portfolio`` must
read only allowlisted model trades (``execution/model_trade_policy.py``)."""
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from evaluation_engine import EvaluationEngine, calibration_curve
from transactions_store import TransactionsStore


def _store():
    return TransactionsStore(db_url="sqlite:///:memory:")


def _closed(store, strategy, conviction, *, entry=100.0, exit_=110.0, sym="AAA", days=5):
    t0 = datetime(2026, 6, 1) + timedelta(days=days)
    tid = store.record_trade(symbol=sym, side="long", entry_ts=t0, entry_price=entry,
                             shares=1.0, strategy=strategy, conviction=conviction)
    store.close_trade(tid, exit_ts=t0 + timedelta(days=1), exit_price=exit_)


def test_calibration_curve_ignores_manual_rows():
    s = _store()
    for i in range(5):                       # model: all losers at conviction .85
        _closed(s, "main_pipeline", 0.85, exit_=90.0, days=i)
    for i in range(5):                       # manual: all winners at conviction .85
        _closed(s, "Manual Trade", 0.85, exit_=120.0, days=10 + i)
    out = calibration_curve(s, n_bins=10, min_trades_per_bin=5)
    hi = out[(out["bin_low"] >= 0.8 - 1e-9) & (out["bin_high"] <= 0.9 + 1e-9)].iloc[0]
    assert hi["count"] == 5
    assert hi["win_rate"] == 0.0


def test_calibration_curve_manual_only_is_empty():
    s = _store()
    for i in range(6):
        _closed(s, "Manual Trade", 0.85, days=i)
    out = calibration_curve(s, n_bins=10, min_trades_per_bin=5)
    assert out.empty or int(out["count"].sum()) == 0


class _Hist:
    def __init__(self, frames):
        self._f = frames

    def get_trade_histories_batch(self, symbols):
        return {k: v.copy() for k, v in self._f.items() if k in symbols}


def _bars():
    idx = pd.date_range("2026-06-01", periods=40, freq="D")
    return pd.DataFrame({"High": 112.0, "Low": 98.0, "Close": 100.0}, index=idx)


def _trade_row(strategy, entry_ts, entry_price):
    return {"entry_ts": entry_ts, "exit_ts": entry_ts + timedelta(days=3),
            "entry_price": entry_price, "exit_price": entry_price, "shares": 1.0,
            "side": "long", "strategy": strategy, "notes": None, "conviction": np.nan}


def _run(frame):
    df = pd.DataFrame([{"Symbol": "AAA", "Price": 100.0, "position_size": 1000.0}])
    out = EvaluationEngine().evaluate_portfolio(
        df, data_provider={"AAA": _bars()}, transactions_store=_Hist({"AAA": frame}),
        assess_portfolio_heat=False)
    return out.iloc[0]


def test_evaluate_portfolio_latest_manual_row_does_not_drive_metrics():
    model = _trade_row("main_pipeline", datetime(2026, 6, 5), 100.0)
    manual_newer = _trade_row("Manual Trade", datetime(2026, 6, 20), 80.0)
    with_manual = _run(pd.DataFrame([model, manual_newer]))
    model_only = _run(pd.DataFrame([model]))
    for col in ("MAE", "MFE"):
        assert with_manual[col] == model_only[col]


def test_evaluate_portfolio_manual_only_history_is_nan():
    row = _run(pd.DataFrame([_trade_row("Manual Trade", datetime(2026, 6, 5), 100.0)]))
    assert np.isnan(row["MAE"]) and np.isnan(row["MFE"])
    # opting out measures it as given (retrospective composer's isolated store)
    df = pd.DataFrame([{"Symbol": "AAA", "Price": 100.0, "position_size": 1000.0}])
    raw = EvaluationEngine().evaluate_portfolio(
        df, data_provider={"AAA": _bars()},
        transactions_store=_Hist({"AAA": pd.DataFrame([_trade_row("Manual Trade", datetime(2026, 6, 5), 100.0)])}),
        assess_portfolio_heat=False, model_trades_only=False).iloc[0]
    assert not np.isnan(raw["MAE"])
