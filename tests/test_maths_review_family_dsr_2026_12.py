"""The family-wise DSR must actually correct for the other strategies (maths review, 2026-12-28)."""
from __future__ import annotations

import logging

import numpy as np
import pytest

from validation.metrics import deflated_sharpe_ratio
from validation.multiple_testing import deflated_sharpe_family, family_effective_trials, family_z_variance

FLOOR = 1e-6  # run_cpcv_evaluation's placeholder variance for a single trial


def _family(z, freq, t_obs, n_trials=None, sr_var=None):
    """Strategies with the given t-statistics at their own frequency and length."""
    z, freq, t_obs = (np.asarray(a, dtype=float) for a in (z, freq, t_obs))
    sr = z * np.sqrt(freq) / np.sqrt(t_obs - 1)
    k = len(z)
    return deflated_sharpe_family(
        list(sr), list(n_trials or [1] * k), sr_variance=list(sr_var if sr_var is not None else [FLOOR] * k),
        skew=[0.0] * k, kurtosis=[3.0] * k, n_observations=list(t_obs), freq=list(freq),
    )


def _null_z(k, seed=0):
    z = np.random.default_rng(seed).normal(size=k)
    return (z - z.mean()) / z.std(ddof=1)


def test_single_trial_family_is_really_deflated():
    """37 single-trial strategies, best z = 3.35: the bar is E[max of 37] at the no-edge spread of 1."""
    z = np.append(_null_z(36), 3.35)
    k = len(z)
    r = _family(z, [252] * k, [1260] * k)[-1]
    sr = 3.35 * np.sqrt(252 / 1259)
    expected = deflated_sharpe_ratio(sr, k, 252 / 1259, 0.0, 3.0, 1260, 252)
    assert r.dsr_family_corrected == pytest.approx(expected, abs=1e-12)
    old = deflated_sharpe_ratio(sr, k, FLOOR, 0.0, 3.0, 1260, 252)
    assert old > 0.999 and r.dsr_family_corrected < 0.95


def test_frequency_and_length_do_not_change_the_correction():
    """The same t-statistic gives the same family threshold for daily, weekly and monthly strategies."""
    z = np.append(_null_z(20, seed=3), [2.5, 2.5, 2.5])
    freq = [252] * 20 + [252, 52, 12]
    t_obs = [1260] * 20 + [2520, 520, 240]
    a, b, c = (r.dsr_family_corrected for r in _family(z, freq, t_obs)[-3:])
    assert a == pytest.approx(b, abs=0.01) and b == pytest.approx(c, abs=0.01)


def test_family_never_exceeds_own():
    rng = np.random.default_rng(7)
    for _ in range(50):
        k = int(rng.integers(2, 40))
        n = [int(v) for v in rng.integers(1, 12, size=k)]
        var = [FLOOR if m == 1 else float(rng.uniform(0.001, 1.0)) for m in n]
        for r in _family(rng.normal(1, 1.5, k), rng.choice([252, 52, 12], k), rng.integers(60, 3000, k), n, var):
            assert r.dsr_family_corrected <= r.dsr_single_strategy


def test_equal_sharpes_still_get_a_correction():
    rs = _family([2.0] * 37, [252] * 37, [1260] * 37)
    assert family_z_variance([1.0] * 37, [1260] * 37, [252] * 37) == pytest.approx(5 / 41)
    assert rs[0].dsr_family_corrected < deflated_sharpe_ratio(2.0 * np.sqrt(252 / 1259), 37, FLOOR, 0, 3, 1260) - 0.001


def test_small_families_lean_on_the_null_value():
    assert family_z_variance([1.0, 1.5], [253, 253], [252, 252]) == pytest.approx((5 + 0.125) / 6)


def test_a_terrible_or_a_brilliant_member_does_not_raise_the_bar():
    z = list(_null_z(17))
    k = [252] * 18, [1260] * 18
    plain = _family(z + [2.5], *k)[-1]
    with_disaster = _family([-9.0] + z[1:] + [2.5], *k)[-1]
    assert with_disaster.dsr_family_corrected == pytest.approx(plain.dsr_family_corrected, abs=0.01)
    assert family_z_variance([0.0, 10.0], [253, 253], [252, 252]) == 1.0


def test_near_copies_count_as_one_try():
    # Trial variance in t units: ~0 for copies, 1 (252/252 * 1.0) when independent.
    assert family_effective_trials([20, 20], [1e-6, 1.0], [253, 253], [252, 252]) == 21
    assert family_effective_trials([1, 5], [FLOOR, np.nan], [253, 253], [252, 252]) == 6


def test_more_untried_strategies_make_it_stricter_but_do_not_enter_the_spread():
    base = dict(sr_variance=[FLOOR] * 3, skew=[0.0] * 3, kurtosis=[3.0] * 3, n_observations=[1260] * 3, freq=[252] * 3)
    small = deflated_sharpe_family([1.5, 0.2, 0.4], [1, 1, 1], **base)
    grown = {k: v + [None] * 20 for k, v in base.items()}
    large = deflated_sharpe_family([1.5, 0.2, 0.4] + [None] * 20, [1] * 23, **grown)
    assert large[0].n_trials_family == 23
    assert large[0].dsr_family_corrected < small[0].dsr_family_corrected
    assert np.isnan(large[5].dsr_family_corrected)


def test_spread_from_one_measured_strategy_is_unavailable(caplog):
    with caplog.at_level(logging.WARNING, logger="validation.multiple_testing"):
        rs = deflated_sharpe_family([1.5, 1.0], [5, 5], sr_variance=0.05, n_observations=[500, None], freq=252)
    assert np.isfinite(rs[0].dsr_single_strategy) and np.isnan(rs[0].dsr_family_corrected)
    assert rs[0].family_correction_applied is False
    assert any("unavailable" in r.message for r in caplog.records)


def test_a_family_of_one_equals_its_own_dsr():
    r = deflated_sharpe_family([1.5], [10], sr_variance=0.5)[0]
    assert r.dsr_family_corrected == r.dsr_single_strategy
