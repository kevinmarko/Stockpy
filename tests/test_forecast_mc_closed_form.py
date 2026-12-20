"""Closed-form Gaussian Monte Carlo (2026-12 forecast review follow-up).

``ForecastingEngine.run_monte_carlo`` used to simulate 4000 paths of i.i.d.
N(mu, sigma^2) daily log returns. Their sum over T days is exactly
N(mu*T, sigma^2*T), so the terminal-price statistics have closed forms:

    median = S0 * exp(mu*T)
    mean   = S0 * exp(mu*T + sigma^2*T/2)
    p5/p95 = S0 * exp(mu*T -/+ z*sigma*sqrt(T)),  z = Phi^-1(0.95)

These tests pin the exact values, agreement with an independent large
simulation, determinism (no RNG), and that the early-return contract is
unchanged.
"""
from __future__ import annotations

import math
import statistics
from unittest import mock

import numpy as np
import pytest

import forecasting_engine as fe
from forecasting_engine import ForecastingEngine

Z95 = statistics.NormalDist().inv_cdf(0.95)


@pytest.fixture
def engine():
    # The method uses no instance state; skip the heavy constructor.
    return ForecastingEngine.__new__(ForecastingEngine)


def _expected(s0, mu, sigma, T):
    drift, spread = mu * T, sigma * math.sqrt(T)
    return (
        s0 * math.exp(drift + 0.5 * spread ** 2),
        s0 * math.exp(drift - Z95 * spread),
        s0 * math.exp(drift + Z95 * spread),
        s0 * math.exp(drift),
    )


CASES = [
    (100.0, 0.0, 0.02, 1),
    (100.0, 0.0005, 0.02, 10),
    (37.5, -0.001, 0.035, 30),
    (412.0, 0.0002, 0.012, 60),
    (100.0, 0.0, 0.03, 90),
]


class TestExactValues:
    def test_z_constant(self):
        assert fe._MC_Z95 == pytest.approx(1.6448536269514722, abs=1e-15)

    @pytest.mark.parametrize("s0, mu, sigma, T", CASES)
    def test_matches_formulas(self, engine, s0, mu, sigma, T):
        got = engine.run_monte_carlo(s0, mu, sigma, T, return_median=True)
        for g, e in zip(got, _expected(s0, mu, sigma, T)):
            assert g == pytest.approx(e, rel=1e-12)

    @pytest.mark.parametrize("s0, mu, sigma, T", CASES)
    def test_three_tuple_is_the_first_three(self, engine, s0, mu, sigma, T):
        three = engine.run_monte_carlo(s0, mu, sigma, T)
        four = engine.run_monte_carlo(s0, mu, sigma, T, return_median=True)
        assert len(three) == 3 and len(four) == 4
        assert three == four[:3]

    @pytest.mark.parametrize("T", [1, 10, 30, 90])
    def test_zero_drift_median_is_exactly_the_price(self, engine, T):
        assert engine.run_monte_carlo(100.0, 0.0, 0.025, T, return_median=True)[3] == 100.0

    @pytest.mark.parametrize("s0, mu, sigma, T", CASES)
    def test_mean_over_median_is_the_lognormal_factor(self, engine, s0, mu, sigma, T):
        mean, _, _, median = engine.run_monte_carlo(s0, mu, sigma, T, return_median=True)
        assert mean / median == pytest.approx(math.exp(0.5 * sigma ** 2 * T), rel=1e-12)

    def test_zero_sigma_collapses_to_the_drift_path(self, engine):
        mean, p5, p95, median = engine.run_monte_carlo(100.0, 0.001, 0.0, 20, return_median=True)
        e = 100.0 * math.exp(0.02)
        assert mean == pytest.approx(e) and p5 == pytest.approx(e)
        assert p95 == pytest.approx(e) and median == pytest.approx(e)

    def test_band_scale_widens_around_the_median(self, engine):
        s0, mu, sigma, T, k = 100.0, 0.0003, 0.02, 30, 1.4
        mean, p5, p95, median = engine.run_monte_carlo(
            s0, mu, sigma, T, return_median=True, band_scale=k)
        e_mean, _, _, e_med = _expected(s0, mu, sigma, T)
        spread = sigma * math.sqrt(T)
        assert mean == pytest.approx(e_mean, rel=1e-12)
        assert median == pytest.approx(e_med, rel=1e-12)
        assert p5 == pytest.approx(e_med * math.exp(-k * Z95 * spread), rel=1e-12)
        assert p95 == pytest.approx(e_med * math.exp(k * Z95 * spread), rel=1e-12)

    def test_band_log_shift_moves_only_the_band(self, engine):
        s0, mu, sigma, T, shift = 100.0, 0.0003, 0.02, 30, -0.006
        mean, p5, p95, median = engine.run_monte_carlo(
            s0, mu, sigma, T, return_median=True, band_log_shift=shift)
        e_mean, e_p5, e_p95, e_med = _expected(s0, mu, sigma, T)
        assert mean == pytest.approx(e_mean, rel=1e-12)
        assert median == pytest.approx(e_med, rel=1e-12)
        assert p5 == pytest.approx(e_p5 * math.exp(shift), rel=1e-12)
        assert p95 == pytest.approx(e_p95 * math.exp(shift), rel=1e-12)


class TestAgreesWithSimulation:
    @pytest.mark.parametrize("mu, sigma, T", [(0.0, 0.02, 1), (0.0005, 0.02, 10), (0.0, 0.03, 90)])
    def test_large_independent_simulation(self, engine, mu, sigma, T):
        """An independent 200k-path simulation of the sum of T daily shocks
        lands within a few standard errors of the closed form."""
        rng = np.random.default_rng(20261220)
        n = 200_000
        log_ret = mu * T + sigma * rng.standard_normal((n, T)).sum(axis=1)
        sim = 100.0 * np.exp(log_ret)
        mean, p5, p95, median = engine.run_monte_carlo(100.0, mu, sigma, T, return_median=True)
        spread = sigma * math.sqrt(T)
        # Log-space tolerance ~ 5 standard errors of a quantile estimate.
        tol = 5 * spread * 2.5 / math.sqrt(n)
        assert abs(math.log(np.median(sim) / median)) < tol
        assert abs(math.log(np.percentile(sim, 5) / p5)) < tol
        assert abs(math.log(np.percentile(sim, 95) / p95)) < tol
        assert abs(math.log(sim.mean() / mean)) < tol


class TestDeterministic:
    def test_draws_no_random_numbers(self, engine):
        with mock.patch("numpy.random.default_rng", side_effect=AssertionError("RNG used")), \
                mock.patch("numpy.random.normal", side_effect=AssertionError("RNG used")):
            out = engine.run_monte_carlo(100.0, 0.0002, 0.02, 30, return_median=True)
        assert all(math.isfinite(v) for v in out)

    @pytest.mark.parametrize("seed, sims", [(None, 4000), (1, 4000), (99, 10), (7, 100_000)])
    def test_seed_and_simulations_do_not_change_the_result(self, engine, seed, sims):
        base = engine.run_monte_carlo(100.0, 0.0002, 0.02, 30, return_median=True)
        assert engine.run_monte_carlo(
            100.0, 0.0002, 0.02, 30, simulations=sims, seed=seed, return_median=True) == base


class TestEarlyReturnsUnchanged:
    def test_non_positive_horizon_or_simulations_returns_start_price(self, engine):
        assert engine.run_monte_carlo(100.0, 0.0, 0.02, 0) == (100.0,) * 3
        assert engine.run_monte_carlo(100.0, 0.0, 0.02, 10, simulations=0, return_median=True) == (100.0,) * 4

    @pytest.mark.parametrize("mu, sigma", [(float("nan"), 0.02), (0.0, float("inf")), (0.0, -0.01),
                                           (0.06, 0.01), (0.0, 0.6)])
    def test_unusable_inputs_give_nan(self, engine, mu, sigma):
        out = engine.run_monte_carlo(100.0, mu, sigma, 10, return_median=True)
        assert len(out) == 4 and all(math.isnan(v) for v in out)
