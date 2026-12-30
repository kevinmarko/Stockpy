"""One Sortino formula everywhere: downside deviation over ALL periods.

``validation.metrics.downside_deviation`` = ``sqrt(mean(min(r, 0)^2))``
(Sortino & Price 1994) is the single implementation. Before 2026-11-18 most
sites used ``std()`` of the negative returns alone, which measures how much
the losses vary around their own mean, not how large they are; regime
diagnostics averaged the squared losses over the down days only. The
``refresh_validations`` signal-replay adapters therefore validated a
different Sortino from the one the live ``sortino_drawdown`` signal trades
on. Every number below is worked by hand.
"""

import math

import numpy as np
import pandas as pd
import pytest

from validation.metrics import (
    downside_deviation,
    rolling_downside_deviation,
    sortino_ratio,
)


def test_downside_deviation_hand_worked():
    # min(r, 0)^2 = [0, 1e-4, 0, 9e-4]; mean over all FOUR periods = 2.5e-4.
    r = [0.01, -0.01, 0.02, -0.03]
    assert downside_deviation(r) == pytest.approx(math.sqrt(2.5e-4))


def test_constant_losses_are_real_downside_risk():
    # Lose exactly 1% on every down day. std() of the losses is 0, so the old
    # formula reported no downside risk (Sortino NaN or inf). The true
    # deviation is sqrt((1e-4 + 1e-4) / 4) = 0.0070711.
    r = pd.Series([0.02, -0.01, 0.02, -0.01])
    assert r[r < 0].std() == pytest.approx(0.0)
    dd = downside_deviation(r)
    assert dd == pytest.approx(math.sqrt(5e-5))
    # mean 0.005 / 0.0070711 * sqrt(252) = 11.2250
    assert sortino_ratio(r, freq=252) == pytest.approx(0.005 / math.sqrt(5e-5) * math.sqrt(252))


def test_down_days_only_average_overstated_it():
    # regime_diagnostics' old variant: mean over the 2 down days, not all 4.
    r = np.array([0.01, -0.01, 0.02, -0.03])
    old = math.sqrt(np.mean(r[r < 0] ** 2))
    assert old / downside_deviation(r) == pytest.approx(1 / math.sqrt(2 / 4))


def test_no_losing_period_is_nan_not_inf_or_zero():
    assert math.isnan(sortino_ratio([0.01, 0.02, 0.0], freq=252))
    assert math.isnan(sortino_ratio([], freq=252))
    assert downside_deviation([0.01, 0.02]) == 0.0
    assert math.isnan(downside_deviation([]))


def test_non_finite_returns_are_ignored():
    assert downside_deviation([0.01, np.nan, -0.02, np.inf]) == pytest.approx(
        downside_deviation([0.01, -0.02])
    )


def test_rolling_matches_the_scalar_on_each_trailing_window_and_is_causal():
    rng = np.random.default_rng(4)
    r = pd.Series(rng.normal(0.0005, 0.01, 120))
    roll = rolling_downside_deviation(r, window=30, min_periods=10)
    for t in (9, 29, 64, 119):
        start = max(0, t - 29)
        assert roll.iloc[t] == pytest.approx(downside_deviation(r.iloc[start:t + 1]))
    assert np.isnan(roll.iloc[8])  # fewer than min_periods
    future = r.copy()
    future.iloc[70:] = -0.5
    assert rolling_downside_deviation(future, 30, 10).iloc[:70].equals(roll.iloc[:70])


def test_live_processing_engine_uses_the_shared_formula():
    from processing_engine import downside_deviation as live_dd
    r = [0.01, -0.01, 0.02, -0.03]
    assert live_dd(r) == downside_deviation(r)


def test_sortino_replay_adapter_matches_the_live_formula():
    """The validation replay's rolling Sortino on a date equals the live
    processing_engine formula over the trailing 504 returns."""
    from scripts.refresh_validations import _build_sortino_drawdown_adapter

    rng = np.random.default_rng(11)
    idx = pd.bdate_range("2015-01-02", periods=700)
    spy = pd.Series(200.0 * np.cumprod(1 + rng.normal(0.0004, 0.011, 700)), index=idx)
    X, _y, _pre = _build_sortino_drawdown_adapter(spy)
    day = X.index[-1]
    ret = spy.pct_change()
    window = ret.loc[:day].iloc[-504:]
    live = (window.mean() * 252) / (downside_deviation(window) * np.sqrt(252))
    assert X.loc[day, "Sortino_504D"] == pytest.approx(live, rel=1e-9)


def test_numba_metrics_no_downside_is_nan_and_no_trades_hit_rate_is_nan():
    from numba_backtest_loop import compute_numba_backtest_metrics

    equity = np.array([100.0, 101.0, 102.0, 103.0])  # never down
    trades = np.zeros((0, 6))
    m = compute_numba_backtest_metrics(equity, trades)
    assert math.isnan(m["sortino"])  # was inf
    assert math.isnan(m["hit_rate"])  # was 0.0 with no closed trade


def test_numba_metrics_unmeasured_figures_are_nan_not_zero():
    """A flat equity curve has no volatility, so its Sharpe cannot be measured
    and must not read 0.0 (a measured "no edge")."""
    from numba_backtest_loop import compute_numba_backtest_metrics

    equity = np.array([100.0, 100.0, 100.0, 100.0])
    m = compute_numba_backtest_metrics(equity, np.zeros((0, 6)))
    assert math.isnan(m["sharpe"])
    assert m["ulcer_index"] == 0.0  # measured: there was no drawdown


def test_numba_metrics_pass_nan_through(monkeypatch):
    """Whatever the shared formulas cannot measure stays NaN in the result."""
    import validation.metrics as vm
    from numba_backtest_loop import compute_numba_backtest_metrics

    for name in ("sharpe_ratio", "ulcer_index", "ulcer_performance_index", "profit_factor"):
        monkeypatch.setattr(vm, name, lambda *a, **k: float("nan"))
    m = compute_numba_backtest_metrics(np.array([100.0, 101.0, 99.0]), np.zeros((0, 6)))
    for key in ("sharpe", "ulcer_index", "ulcer_performance_index", "profit_factor"):
        assert math.isnan(m[key]), key
