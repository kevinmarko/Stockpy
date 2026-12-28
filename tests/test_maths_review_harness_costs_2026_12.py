"""Harness costs come from the supplied model, per side; flat days are not trades (maths review, 2026-12-28)."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from execution.cost_model import TieredCostModel
from validation.harness import StrategyValidationHarness
from validation.metrics import run_cpcv_evaluation


def _harness(fn=lambda *a: [], model=None, **kw):
    return StrategyValidationHarness(
        strategy_fn=fn, universe_fn=lambda _d: ["SYN"], cost_model=model or TieredCostModel(),
        n_cpcv_splits=5, n_test_splits=2, record_to_history_db=False, **kw,
    )


@pytest.mark.parametrize("tier,market_cap", [("large_cap", 50e9), ("mid_cap", 5e9), ("small_cap", 1e9), ("illiquid", 1e8)])
def test_rate_is_one_side_of_the_models_own_round_trip(tier, market_cap):
    model = TieredCostModel()
    buy = model.calculate_cost("BUY", 100, 100.0, market_cap=market_cap)["total_bps"]
    sell = model.calculate_cost("SELL", 100, 100.0, market_cap=market_cap)["total_bps"]
    h = _harness(cost_tier=tier)
    # A full round trip is 2.0 of turnover and must cost one buy plus one sell.
    drag = -h._apply_cost_model(pd.Series([0.0]), turnover=2.0).iloc[0]
    assert drag * 10000 == pytest.approx(buy + sell)


def test_the_supplied_model_is_used():
    cheap, dear = TieredCostModel(slippage_bps_market_order=1.0), TieredCostModel(slippage_bps_market_order=30.0)
    assert _harness(model=dear)._cost_rate() - _harness(model=cheap)._cost_rate() == pytest.approx(29e-4)


def test_tier_comes_from_the_adapter_then_defaults_to_mid_cap():
    def fn(*a):
        return []

    assert _harness(fn).cost_tier == "mid_cap"
    fn.cost_tier = "large_cap"
    assert _harness(fn).cost_tier == "large_cap"
    assert _harness(fn, cost_tier="illiquid").cost_tier == "illiquid"
    with pytest.raises(ValueError):
        _harness(cost_tier="typo")._cost_rate()


def test_registry_tiers():
    from scripts.refresh_validations import STRATEGY_REGISTRY, _registry_cost_tier

    assert _registry_cost_tier("rsi2_mean_reversion") == "large_cap"
    assert _registry_cost_tier("deep_value_edgar_pit") == "large_cap"
    assert _registry_cost_tier("lgbm_ranker") == "mid_cap"
    for name, (_a, _t, universe) in STRATEGY_REGISTRY.items():
        assert _registry_cost_tier(name) == ("large_cap" if isinstance(universe, list) else "mid_cap")


def _sparse_book(n=400):
    """In the market one day in ten, right 60% of the time."""
    idx = pd.bdate_range("2019-01-01", periods=n)
    r = np.zeros(n)
    r[::10] = np.where(np.arange(len(r[::10])) % 5 < 3, 0.01, -0.01)
    return pd.Series(r, index=idx)


@pytest.mark.parametrize("oos_gate", [False, True])
def test_flat_days_are_not_losing_trades(tmp_path, monkeypatch, oos_gate):
    from settings import settings

    monkeypatch.setattr(settings, "VALIDATION_HARNESS_OOS_GATE_ENABLED", oos_gate)
    book = _sparse_book()

    def fn(X_train, y_train, X_test, y_test):
        return [{"params": "sparse", "train_returns": book.reindex(X_train.index),
                 "test_returns": book.reindex(X_test.index), "turnover": 0.02}]

    X = pd.DataFrame({"f": np.arange(len(book))}, index=book.index)
    report = _harness(fn, reports_dir=str(tmp_path), cost_tier="large_cap").run(
        start_date="2019-01-01", end_date="2020-07-10", X=X, y=book, strategy_name="sparse")
    assert report.hit_rate == pytest.approx(0.6, abs=0.03)  # was 0.06
    assert report.avg_trade_pct == pytest.approx(0.002, abs=0.0007)
    summary = report.to_summary_dict()
    assert summary["cost_tier"] == "large_cap"
    assert summary["cost_bps_per_side"] == pytest.approx(5.613, abs=0.01)


def test_cpcv_hit_rate_without_costs_is_unchanged():
    book = _sparse_book()
    X = pd.DataFrame({"f": np.arange(len(book))}, index=book.index)

    def fn(X_train, y_train, X_test, y_test):
        return [{"params": 0, "train_returns": book.reindex(X_train.index), "test_returns": book.reindex(X_test.index)}]

    plain = run_cpcv_evaluation(fn, X, book, n_splits=5, n_test_splits=2)
    costed = run_cpcv_evaluation(fn, X, book, n_splits=5, n_test_splits=2, cost_model_fn=lambda r, t: r - 1e-5)
    assert plain["mean_oos_hit_rate"] == pytest.approx(costed["mean_oos_hit_rate"])
