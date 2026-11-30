"""Audit group E, w043: ``compute_max_drawdown`` must count a first-day loss.

Bug: ``running_max = equity.cummax()`` started the peak at the first day's
equity, not at the starting capital 1.0, so a loss on the very first bar was
never a drawdown. Returns ``[-0.60, 0.0, 0.001]`` read as a 0.0 drawdown, and
every gate that reads this function (the options stress windows, the
harness's MaxDD < 30% deployability leg, CPCV's ``mean_oos_max_dd``) could
pass a strategy that lost 60% on day one. ``validation/paper_rules_replay.py
::_max_drawdown`` already seeded the peak with ``clip(lower=1.0)``.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

import validation.harness as harness_module
from execution.cost_model import TieredCostModel
from validation.harness import StrategyValidationHarness
from validation.metrics import run_cpcv_evaluation
from validation.stress_scenarios import (
    MAX_STRESS_DRAWDOWN,
    StressScenario,
    compute_max_drawdown,
    run_stress_scenario,
)
from validation.thresholds import MAX_DRAWDOWN_MAX


class TestComputeMaxDrawdownFirstDayLoss:
    def test_first_day_loss_is_a_drawdown_from_starting_capital(self):
        returns = pd.Series([-0.60, 0.0, 0.001])
        assert compute_max_drawdown(returns) == pytest.approx(0.60, abs=1e-12)

    def test_first_day_loss_then_new_high_keeps_the_first_trough(self):
        # 1.0 -> 0.9 -> 1.17 -> 1.053: the deeper fall is the first day's 10%.
        returns = pd.Series([-0.10, 0.30, -0.10])
        assert compute_max_drawdown(returns) == pytest.approx(0.10, abs=1e-12)

    def test_gain_first_is_unchanged(self):
        # The peak above 1.0 is the running max as before.
        returns = pd.Series([0.10, -0.50])
        assert compute_max_drawdown(returns) == pytest.approx(0.50, abs=1e-12)

    def test_all_gains_is_zero_drawdown(self):
        assert compute_max_drawdown(pd.Series([0.01, 0.02, 0.0])) == pytest.approx(0.0, abs=1e-15)

    def test_day_one_wipeout_is_still_total(self):
        assert compute_max_drawdown(pd.Series([-1.0, 0.1])) == pytest.approx(1.0, abs=1e-12)

    def test_empty_is_still_nan(self):
        assert np.isnan(compute_max_drawdown(pd.Series(dtype=float)))


def test_stress_window_with_a_first_day_crash_fails_the_gate():
    """A 60% day-one loss in a stress window is above MAX_STRESS_DRAWDOWN."""
    assert MAX_STRESS_DRAWDOWN < 0.60
    idx = pd.bdate_range("2020-02-20", periods=20)
    rets = pd.Series([-0.60] + [0.001] * 19, index=idx)
    scenario = StressScenario("FIRST_DAY_CRASH", "2020-02-20", "2020-03-18", 0.5, "synthetic")
    result = run_stress_scenario(lambda s, e: rets, scenario)
    assert result.max_drawdown == pytest.approx(0.60, abs=1e-12)
    assert result.passed is False


@pytest.fixture
def _offline_harness(monkeypatch):
    monkeypatch.setattr(
        harness_module, "get_universe_with_survivorship_warning",
        lambda _d: (["SYN"], {"n_current": 1, "n_at_date": 1,
                              "n_delisted_in_period": 0, "estimated_bias_pct": 0.5}),
    )
    monkeypatch.setattr(harness_module, "_spy_return_series", lambda oos_index, s, e: None)


def _first_day_crash_xy(n: int = 300):
    idx = pd.date_range("2015-01-01", periods=n, freq="B")
    rng = np.random.default_rng(7)
    # Day one loses 45%; afterwards a calm, slightly positive series whose own
    # drawdowns stay far below 30%.
    vals = rng.normal(0.0008, 0.002, size=n)
    vals[0] = -0.45
    rets = pd.Series(vals, index=idx)
    X = pd.DataFrame({"feat": np.arange(n, dtype=float)}, index=idx)
    return X, rets


def _strategy_fn(rets: pd.Series):
    def strategy_fn(X_train, y_train, X_test, y_test):
        return [{
            "params": "first_day_crash",
            "train_returns": rets.reindex(y_train.index).dropna(),
            "test_returns": rets.reindex(y_test.index).dropna(),
            "turnover": 0.0,
        }]
    return strategy_fn


def test_harness_maxdd_gate_sees_a_first_day_loss(tmp_path, _offline_harness):
    X, rets = _first_day_crash_xy()
    harness = StrategyValidationHarness(
        strategy_fn=_strategy_fn(rets),
        universe_fn=lambda _d: ["SYN"],
        cost_model=TieredCostModel(),
        n_cpcv_splits=5,
        n_test_splits=2,
        reports_dir=str(tmp_path),
    )
    report = harness.run(start_date="2015-01-01", end_date="2016-03-01", X=X, y=rets,
                         strategy_name="first_day_crash")
    assert report.max_dd >= 0.45 - 1e-9
    assert report.max_dd >= MAX_DRAWDOWN_MAX


def test_cpcv_mean_oos_max_dd_counts_the_first_day_loss():
    X, rets = _first_day_crash_xy()
    out = run_cpcv_evaluation(_strategy_fn(rets), X, rets, n_splits=5, n_test_splits=2)
    # Every CPCV path whose first test block is the first block starts with
    # the -45% day, so the mean over paths is well above what the calm
    # remainder alone produces (each path's own drawdown is under 2%).
    calm = run_cpcv_evaluation(_strategy_fn(rets.iloc[1:]), X.iloc[1:], rets.iloc[1:],
                               n_splits=5, n_test_splits=2)
    assert out["mean_oos_max_dd"] > calm["mean_oos_max_dd"] + 0.1
