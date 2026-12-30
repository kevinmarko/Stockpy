"""
tests/test_regime_diagnostics.py
================================
Unit tests for validation/regime_diagnostics.py and HMM model comparison.
"""

import math
import numpy as np
import pandas as pd
import pytest

from regime.hmm_regime import HMMRegimeDetector, build_feature_matrix
import validation.regime_diagnostics as regime_diagnostics
from validation.regime_diagnostics import (
    compare_model_configurations,
    evaluate_state_performance,
    run_walk_forward_evaluation,
    select_optimal_model,
)


@pytest.fixture
def sample_feature_df():
    """Generates synthetic price and macro series for 200 trading days."""
    np.random.seed(42)
    dates = pd.date_range(start="2023-01-01", periods=200, freq="B")

    # Calm regime for first 100 days, volatile for next 100 days
    calm_rets = np.random.normal(0.0008, 0.005, 100)
    turb_rets = np.random.normal(-0.0005, 0.020, 100)
    spy_return = np.concatenate([calm_rets, turb_rets])

    prices = 100.0 * np.cumprod(1.0 + spy_return)
    spy_price_df = pd.DataFrame({"Close": prices}, index=dates)

    vix = np.concatenate([np.random.uniform(12, 16, 100), np.random.uniform(22, 35, 100)])
    vix_series = pd.Series(vix, index=dates)

    yc = np.concatenate([np.random.uniform(0.5, 1.2, 100), np.random.uniform(-0.5, 0.2, 100)])
    yc_series = pd.Series(yc, index=dates)

    return build_feature_matrix(spy_price_df, vix_series, yc_series)


def test_walk_forward_evaluation_schema_and_length(sample_feature_df):
    """Walk forward should produce records for each row after min_fit_rows."""
    min_rows = 50
    wf_df = run_walk_forward_evaluation(
        sample_feature_df,
        n_states=3,
        covariance_type="diag",
        retrain_freq_days=7,
        min_fit_rows=min_rows,
        random_state=42,
    )

    expected_len = len(sample_feature_df) - min_rows
    assert len(wf_df) == expected_len
    assert "dominant_state" in wf_df.columns
    assert "dominant_label" in wf_df.columns
    assert "risk_on_probability" in wf_df.columns
    assert "spy_return" in wf_df.columns

    # Probabilities must be in [0, 1]
    assert (wf_df["risk_on_probability"] >= 0.0).all()
    assert (wf_df["risk_on_probability"] <= 1.0).all()


def test_evaluate_state_performance_metrics(sample_feature_df):
    """Verifies state performance calculation produces valid Sharpe, Vol, and MaxDD."""
    wf_df = run_walk_forward_evaluation(
        sample_feature_df,
        n_states=3,
        covariance_type="diag",
        min_fit_rows=50,
        random_state=42,
    )

    perf = evaluate_state_performance(wf_df, return_column="spy_return")

    assert "total_days" in perf
    assert perf["total_days"] == len(wf_df)
    assert "state_metrics" in perf

    for state, m in perf["state_metrics"].items():
        assert m["days_count"] > 0
        # None (with a reason) only for a 1-day state, never a fabricated 0.0.
        if m["annualized_volatility"] is None:
            assert m["days_count"] < 2
            assert m["unavailable_reasons"]["annualized_volatility"] == "fewer_than_2_days"
        else:
            assert m["annualized_volatility"] >= 0.0
        assert -1.0 <= m["max_drawdown"] <= 0.0
        assert 0.0 <= m["win_rate"] <= 1.0


def test_compare_model_configurations_ranks_by_aic(sample_feature_df):
    """Verifies model comparison ranks candidate configurations by AIC ascending."""
    comp = compare_model_configurations(
        sample_feature_df,
        state_counts=[2, 3],
        covariance_types=["diag", "full"],
        random_state=42,
    )

    assert len(comp) == 4
    # Check sorted ascending by AIC
    aics = [c["aic"] for c in comp]
    assert all(a is not None for a in aics)
    assert aics == sorted(aics)

    for item in comp:
        assert "n_states" in item
        assert "covariance_type" in item
        assert "log_likelihood" in item
        assert "aic" in item
        assert "bic" in item
        assert item["n_parameters"] > 0


def test_extreme_market_conditions():
    """Verify that degenerate/extreme conditions do not cause crashes or NaN outputs."""
    np.random.seed(42)
    dates = pd.date_range(start="2023-01-01", periods=150, freq="B")
    
    spy_return = np.random.normal(0.0008, 0.005, 150)
    # 1. Flash crash: -15% return on day 100
    spy_return[100] = -0.15
    # 2. Zero volatility period: Days 110-120 exactly 0 return
    spy_return[110:120] = 0.0
    
    prices = 100.0 * np.cumprod(1.0 + spy_return)
    spy_price_df = pd.DataFrame({"Close": prices}, index=dates)
    
    # 3. Inverted yield curve: strongly negative
    yc = np.random.uniform(0.5, 1.2, 150)
    yc[130:140] = -2.5
    yc_series = pd.Series(yc, index=dates)
    
    vix = np.random.uniform(12, 16, 150)
    # VIX spike
    vix[100:105] = 80.0
    vix_series = pd.Series(vix, index=dates)
    
    features = build_feature_matrix(spy_price_df, vix_series, yc_series)
    
    wf_df = run_walk_forward_evaluation(
        features,
        n_states=3,
        covariance_type="diag",
        retrain_freq_days=7,
        min_fit_rows=50,
        random_state=42,
    )
    
    assert not wf_df["risk_on_probability"].isna().any()
    assert (wf_df["risk_on_probability"] >= 0.0).all()
    assert (wf_df["risk_on_probability"] <= 1.0).all()


# ---------------------------------------------------------------------------
# Honest None (never 0.0) for unmeasurable per-state metrics
# ---------------------------------------------------------------------------


def _wf(labels_and_returns):
    rows = []
    for label, rets in labels_and_returns:
        rows.extend({"dominant_label": label, "spy_return": r} for r in rets)
    idx = pd.date_range("2024-01-01", periods=len(rows), freq="B")
    return pd.DataFrame(rows, index=idx)


def test_state_performance_degenerate_vol_sharpe_is_none_with_reason():
    wf = _wf([("bull", [0.001] * 10), ("bear", [0.01, -0.02, 0.005, -0.01, 0.02])])
    perf = evaluate_state_performance(wf)
    bull = perf["state_metrics"]["bull"]
    assert bull["annualized_volatility"] < 1e-12
    assert bull["sharpe_ratio"] is None
    assert bull["unavailable_reasons"]["sharpe_ratio"] == "degenerate_volatility"
    # all-positive returns: no down days -> Sortino unmeasurable, not 0.0
    assert bull["sortino_ratio"] is None
    assert bull["unavailable_reasons"]["sortino_ratio"] == "no_down_days"
    # Measured state keeps real, finite ratios and no reasons.
    bear = perf["state_metrics"]["bear"]
    assert bear["sharpe_ratio"] is not None and math.isfinite(bear["sharpe_ratio"])
    assert bear["sortino_ratio"] is not None and math.isfinite(bear["sortino_ratio"])
    assert bear["unavailable_reasons"] == {}


def test_state_performance_single_day_state_vol_none_and_monotonicity_unverified():
    wf = _wf([
        ("bull", [0.001, 0.002, -0.001, 0.003]),
        ("sideways", [0.004]),
        ("bear", [0.01, -0.03, 0.02, -0.02]),
    ])
    perf = evaluate_state_performance(wf)
    side = perf["state_metrics"]["sideways"]
    assert side["annualized_volatility"] is None
    assert side["sharpe_ratio"] is None
    assert side["unavailable_reasons"]["annualized_volatility"] == "fewer_than_2_days"
    # A real 1-day win rate / drawdown is still measured.
    assert side["win_rate"] == 1.0
    assert side["max_drawdown"] == 0.0
    # One of the three vols is unmeasured -> the gate is unverifiable (None),
    # never a comparison against a fabricated 0.0.
    assert perf["volatility_monotonicity"] is None


def test_state_performance_strict_json_after_conversion():
    import json

    wf = _wf([("bull", [0.001] * 5), ("bear", [-0.01, -0.02])])
    perf = evaluate_state_performance(wf)
    dumped = json.dumps(perf, allow_nan=False)
    assert '"sharpe_ratio": null' in dumped


class _FakeDetector:
    """Stands in for HMMRegimeDetector in compare_model_configurations: a
    configuration's AIC/BIC come from a table, None = non-finite fit."""

    table = {}

    def __init__(self, n_states, covariance_type, **_kw):
        self.key = (n_states, covariance_type)

    def fit(self, _df):
        return self

    def compute_diagnostics(self, _df):
        aic, bic = self.table[self.key]
        return {
            "n_parameters": 10,
            "log_likelihood": None if aic is None else -1.0,
            "aic": aic,
            "bic": bic,
            "expected_durations_days": {},
        }


def test_model_selection_skips_none_criterion(monkeypatch):
    _FakeDetector.table = {
        (2, "diag"): (None, None),      # non-finite fit
        (3, "diag"): (120.0, 150.0),
        (4, "diag"): (100.0, 160.0),
    }
    monkeypatch.setattr(regime_diagnostics, "HMMRegimeDetector", _FakeDetector)
    df = pd.DataFrame({"x": [0.0]})

    comp = compare_model_configurations(df, state_counts=[2, 3, 4], covariance_types=["diag"])
    # Measured AICs ascending, the unmeasured configuration last.
    assert [c["n_states"] for c in comp] == [4, 3, 2]

    best_bic = select_optimal_model(df, max_states=4, criterion="bic", covariance_types=("diag",))
    assert best_bic["n_states"] == 3
    best_aic = select_optimal_model(df, max_states=4, criterion="aic", covariance_types=("diag",))
    assert best_aic["n_states"] == 4


def test_model_selection_all_unmeasured_raises(monkeypatch):
    _FakeDetector.table = {(2, "diag"): (None, None), (3, "diag"): (None, None)}
    monkeypatch.setattr(regime_diagnostics, "HMMRegimeDetector", _FakeDetector)
    with pytest.raises(ValueError, match="finite BIC"):
        select_optimal_model(
            pd.DataFrame({"x": [0.0]}), max_states=3, criterion="bic", covariance_types=("diag",)
        )


def test_state_performance_first_day_loss_is_a_drawdown():
    """-10% then flat: the state's max drawdown is -10%, not 0 (the peak starts
    at the 1.0 the slice began from, as compute_max_drawdown does)."""
    perf = evaluate_state_performance(_wf([("risk_off", [-0.10, 0.0, 0.0])]))
    assert perf["state_metrics"]["risk_off"]["max_drawdown"] == pytest.approx(-0.10)
