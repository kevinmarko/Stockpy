"""
InvestYo Quant Platform - Volatility Targeting Tests
=======================================================
Unit tests for sizing/vol_target.py: single-asset and portfolio-level
volatility-target position weighting.
"""

import math
import numpy as np
import pandas as pd
import pytest

from sizing.vol_target import volatility_target_weight, portfolio_vol_target


# =============================================================================
# volatility_target_weight
# =============================================================================
def test_volatility_target_weight_known_scenario():
    """realized_vol=0.20, target=0.10 -> weight = 0.5."""
    weight = volatility_target_weight(realized_vol=0.20, target_vol=0.10, max_leverage=2.0)
    assert math.isclose(weight, 0.5, rel_tol=1e-9)


def test_volatility_target_weight_caps_at_max_leverage():
    """Very low realized_vol would imply huge leverage -- must cap."""
    weight = volatility_target_weight(realized_vol=0.01, target_vol=0.10, max_leverage=2.0)
    assert weight == 2.0


def test_volatility_target_weight_zero_vol_saturates_at_cap():
    """Degenerate zero-vol case: no risk to size against, saturate at the cap
    rather than divide by zero."""
    weight = volatility_target_weight(realized_vol=0.0, target_vol=0.10, max_leverage=2.0)
    assert weight == 2.0


def test_volatility_target_weight_nan_input_returns_nan():
    weight = volatility_target_weight(realized_vol=float("nan"), target_vol=0.10)
    assert math.isnan(weight)


def test_volatility_target_weight_none_input_returns_nan():
    weight = volatility_target_weight(realized_vol=None, target_vol=0.10)
    assert math.isnan(weight)


def test_volatility_target_weight_never_negative():
    weight = volatility_target_weight(realized_vol=1000.0, target_vol=0.10, max_leverage=2.0)
    assert weight >= 0.0


# =============================================================================
# portfolio_vol_target
# =============================================================================
def test_portfolio_vol_target_scales_to_target():
    """A diagonal (uncorrelated) covariance matrix should scale positions so
    realized portfolio vol exactly hits target_vol (when not leverage-capped)."""
    symbols = ["A", "B"]
    # Two uncorrelated assets, vol=0.20 each.
    cov = pd.DataFrame(
        [[0.04, 0.0], [0.0, 0.04]],  # variance = vol^2 = 0.04
        index=symbols, columns=symbols,
    )
    positions = {"A": 1.0, "B": 1.0}
    scaled = portfolio_vol_target(positions, cov, target_vol=0.10, max_leverage=2.0)

    w = np.array([scaled["A"], scaled["B"]])
    realized_vol = math.sqrt(w @ cov.to_numpy() @ w)
    assert math.isclose(realized_vol, 0.10, rel_tol=1e-6)
    # Relative weights between symbols preserved (equal positions stay equal).
    assert math.isclose(scaled["A"], scaled["B"], rel_tol=1e-9)


def test_portfolio_vol_target_caps_at_max_leverage():
    symbols = ["A", "B"]
    # Very low vol -> would require huge leverage to hit target_vol.
    cov = pd.DataFrame([[0.0001, 0.0], [0.0, 0.0001]], index=symbols, columns=symbols)
    positions = {"A": 1.0, "B": 1.0}
    scaled = portfolio_vol_target(positions, cov, target_vol=0.10, max_leverage=2.0)
    w = np.array([scaled["A"], scaled["B"]])
    realized_vol = math.sqrt(w @ cov.to_numpy() @ w)
    # Capped scalar means realized vol falls short of target.
    assert realized_vol < 0.10
    assert math.isclose(scaled["A"], 2.0, rel_tol=1e-9)


def test_portfolio_vol_target_excludes_missing_symbols():
    """Symbols absent from cov_matrix get weight 0.0, not fabricated leverage."""
    cov = pd.DataFrame([[0.04]], index=["A"], columns=["A"])
    positions = {"A": 1.0, "B": 1.0}  # "B" has no covariance data
    scaled = portfolio_vol_target(positions, cov, target_vol=0.10, max_leverage=2.0)
    assert scaled["B"] == 0.0
    assert scaled["A"] > 0.0


def test_portfolio_vol_target_zero_positions_returns_zero():
    cov = pd.DataFrame([[0.04, 0.0], [0.0, 0.04]], index=["A", "B"], columns=["A", "B"])
    positions = {"A": 0.0, "B": 0.0}
    scaled = portfolio_vol_target(positions, cov, target_vol=0.10, max_leverage=2.0)
    assert scaled["A"] == 0.0
    assert scaled["B"] == 0.0


# ---------------------------------------------------------------------------
# Opus API audit f0190 / f0191 (2026-11-30): undefined portfolio risk never
# sizes at max_leverage. Before, a NaN covariance entry or weight (NaN
# variance), a materially negative w' Sigma w (non-PSD estimate), or a NaN
# target_vol / max_leverage all scaled every position to the leverage cap.
# ---------------------------------------------------------------------------

_COV2 = pd.DataFrame([[0.04, 0.01], [0.01, 0.04]], index=["A", "B"], columns=["A", "B"])


def _all_nan(d):
    return all(math.isnan(v) for v in d.values())


def test_portfolio_vol_target_nan_covariance_is_undefined_not_levered():
    cov = _COV2.copy()
    cov.loc["A", "B"] = float("nan")
    out = portfolio_vol_target({"A": 0.5, "B": 0.5}, cov, target_vol=0.10, max_leverage=2.0)
    assert _all_nan(out)


def test_portfolio_vol_target_nan_weight_is_undefined_not_levered():
    out = portfolio_vol_target({"A": float("nan"), "B": 0.5}, _COV2, target_vol=0.10, max_leverage=2.0)
    assert _all_nan(out)


def test_portfolio_vol_target_non_psd_is_undefined_not_levered():
    non_psd = pd.DataFrame([[0.04, 0.10], [0.10, 0.04]], index=["A", "B"], columns=["A", "B"])
    out = portfolio_vol_target({"A": 1.0, "B": -1.0}, non_psd, target_vol=0.10, max_leverage=2.0)
    assert _all_nan(out)


def test_portfolio_vol_target_missing_symbol_stays_zero_when_risk_undefined():
    cov = _COV2.copy()
    cov.loc["A", "A"] = float("nan")
    out = portfolio_vol_target({"A": 0.5, "B": 0.5, "C": 0.5}, cov, target_vol=0.10, max_leverage=2.0)
    assert math.isnan(out["A"]) and math.isnan(out["B"])
    assert out["C"] == 0.0


@pytest.mark.parametrize("target_vol,max_leverage", [
    (float("nan"), 2.0), (0.10, float("nan")), (float("inf"), 2.0), (0.10, -1.0),
])
def test_portfolio_vol_target_unusable_parameters_are_undefined(target_vol, max_leverage):
    out = portfolio_vol_target({"A": 0.5, "B": 0.5}, _COV2,
                               target_vol=target_vol, max_leverage=max_leverage)
    assert _all_nan(out)


def test_portfolio_vol_target_finite_paths_unchanged():
    # Same numbers as before the guard: PSD scaling, infinite-cap scaling,
    # and the documented zero-vol saturation (no observed risk at all).
    out = portfolio_vol_target({"A": 0.6, "B": 0.6}, _COV2, target_vol=0.10, max_leverage=2.0)
    assert out["A"] == 0.6 * (0.10 / math.sqrt(0.036))
    out_inf = portfolio_vol_target({"A": 0.1, "B": 0.1}, _COV2, target_vol=0.10,
                                   max_leverage=float("inf"))
    assert out_inf["A"] == 0.1 * (0.10 / math.sqrt(0.01 * 0.1))
    zero_cov = pd.DataFrame(0.0, index=["A", "B"], columns=["A", "B"])
    assert portfolio_vol_target({"A": 0.4, "B": 0.4}, zero_cov, 0.10, 2.0) == {"A": 0.8, "B": 0.8}
