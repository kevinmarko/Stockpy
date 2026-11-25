"""Tests for validation/lab_stats.py (paper lab phase 1 statistics)."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from validation import lab_stats as ls


def _days(n: int) -> pd.DatetimeIndex:
    return pd.bdate_range("2010-01-04", periods=n)


def test_clear_positive_mean_gives_small_p_better():
    rng = np.random.default_rng(1)
    d = pd.Series(rng.normal(0.001, 0.005, 2000), index=_days(2000))
    out = ls.moving_block_bootstrap_mean(d, n_draws=2000)
    assert out["reason"] is None
    assert out["p_better"] < 0.01
    assert out["p_worse"] > 0.99
    assert out["mean_annualized"] == pytest.approx(out["mean_daily"] * 252.0)
    assert out["ci90_low_annualized"] < out["mean_annualized"] < out["ci90_high_annualized"]


def test_negative_mean_gives_small_p_worse():
    rng = np.random.default_rng(2)
    d = pd.Series(rng.normal(-0.001, 0.005, 2000), index=_days(2000))
    out = ls.moving_block_bootstrap_mean(d, n_draws=2000)
    assert out["p_worse"] < 0.01
    assert out["p_better"] > 0.99


def test_noise_is_not_significant_and_p_values_are_bounded():
    rng = np.random.default_rng(3)
    d = pd.Series(rng.normal(0.0, 0.005, 1500), index=_days(1500))
    d = d - d.mean()  # exact zero mean
    out = ls.moving_block_bootstrap_mean(d, n_draws=2000)
    assert 0.2 < out["p_better"] < 0.8
    assert 0.0 < out["p_better"] <= 1.0 and 0.0 < out["p_worse"] <= 1.0


def test_seeded_and_reproducible():
    rng = np.random.default_rng(4)
    d = pd.Series(rng.normal(0.0002, 0.004, 800), index=_days(800))
    a = ls.moving_block_bootstrap_mean(d, n_draws=1000, seed=7)
    b = ls.moving_block_bootstrap_mean(d, n_draws=1000, seed=7)
    c = ls.moving_block_bootstrap_mean(d, n_draws=1000, seed=8)
    assert a == b
    assert a["p_better"] != c["p_better"] or a["ci90_low_annualized"] != c["ci90_low_annualized"]


def test_registered_defaults():
    assert ls.DEFAULT_BLOCK_LEN == 20
    assert ls.DEFAULT_N_DRAWS == 10_000
    d = pd.Series(np.linspace(-0.01, 0.012, 300), index=_days(300))
    out = ls.moving_block_bootstrap_mean(d, n_draws=200)
    assert out["block_len"] == 20 and out["seed"] == ls.DEFAULT_SEED


def test_blocks_respect_serial_correlation():
    """With strongly autocorrelated d_t, 20-day blocks give a wider interval
    than 1-day blocks (which would understate the uncertainty)."""
    rng = np.random.default_rng(5)
    e = rng.normal(0, 0.003, 3000)
    x = np.empty_like(e)
    x[0] = e[0]
    for t in range(1, len(e)):
        x[t] = 0.9 * x[t - 1] + e[t]
    d = pd.Series(x, index=_days(len(x)))
    wide = ls.moving_block_bootstrap_mean(d, block_len=20, n_draws=2000)
    narrow = ls.moving_block_bootstrap_mean(d, block_len=1, n_draws=2000)
    w = wide["ci90_high_annualized"] - wide["ci90_low_annualized"]
    n = narrow["ci90_high_annualized"] - narrow["ci90_low_annualized"]
    assert w > 1.5 * n


def test_too_short_returns_none_with_reason():
    d = pd.Series([0.01] * 30, index=_days(30))
    out = ls.moving_block_bootstrap_mean(d)
    assert out["p_better"] is None and out["mean_daily"] is None
    assert "only 30" in out["reason"]


def test_non_finite_days_are_dropped():
    vals = np.r_[np.full(100, 0.001), [np.nan, np.inf, -np.inf]]
    d = pd.Series(vals, index=_days(len(vals)))
    out = ls.moving_block_bootstrap_mean(d, n_draws=200)
    assert out["n"] == 100


def test_sharpe_drawdown_and_correlation():
    idx = _days(252)
    r = pd.Series(np.tile([0.01, -0.005], 126), index=idx)
    sr = ls.annualized_sharpe(r)
    assert sr == pytest.approx(r.mean() / r.std(ddof=1) * math.sqrt(252))
    assert ls.annualized_sharpe(pd.Series(0.001, index=idx)) is None
    dd = ls.max_drawdown(pd.Series([0.1, -0.5, 0.2], index=_days(3)))
    assert dd == pytest.approx(-0.5)
    assert ls.max_drawdown(pd.Series(dtype=float)) is None
    assert ls.return_correlation(r, r) == pytest.approx(1.0)
    assert ls.return_correlation(r.iloc[:10], r.iloc[:10]) is None


def test_detectable_gain_matches_lab_readme_numbers():
    # lab_README.md: 12 months at rho 0.95 detects about 0.79;
    # l1_momentum.md: 21 years at rho 0.9 detects about 0.24.
    assert ls.detectable_sharpe_gain(1.0, 0.95) == pytest.approx(0.79, abs=0.01)
    assert ls.detectable_sharpe_gain(21.0, 0.9) == pytest.approx(0.24, abs=0.01)
    assert ls.detectable_sharpe_gain(0.0, 0.9) is None
    assert ls.detectable_sharpe_gain(10.0, 1.0) is None
