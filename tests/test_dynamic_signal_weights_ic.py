"""Live IC evidence for dynamic signal weights (``signals/dynamic_weights.py``).

Covers ``module_ic_stats`` / ``daily_ic_series`` / ``newey_west_t``: the
no-lookahead perturbation (mutating closes after ``as_of`` leaves the past IC
bit-identical), Newey-West vs naive t on an autocorrelated series, the
``undefined`` status for a constant score or a thin cross-section (never IC
0), missing bars dropping the pair instead of becoming a 0 return, and the
maturity rule.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from signals.dynamic_weights import (
    daily_ic_series,
    module_ic_stats,
    naive_t,
    newey_west_t,
)


def _fixture(n_days=120, n_syms=25, horizon=10, seed=0, signal_strength=1.0):
    """Closes driven partly by a known score so the IC is positive."""
    rng = np.random.RandomState(seed)
    dates = pd.bdate_range("2026-01-02", periods=n_days)
    syms = [f"S{i:02d}" for i in range(n_syms)]
    scores = pd.DataFrame(rng.uniform(-1, 1, (n_days, n_syms)), index=dates, columns=syms)
    rets = rng.normal(0, 0.01, (n_days, n_syms)) + signal_strength * 0.002 * scores.shift(1).fillna(0).to_numpy()
    closes = pd.DataFrame(100 * np.exp(np.cumsum(rets, axis=0)), index=dates, columns=syms)
    panel = scores.stack().rename("raw_score").reset_index()
    panel.columns = ["trading_date", "symbol", "raw_score"]
    panel["module"] = "alpha"
    return panel, closes


def test_positive_ic_measured_on_matured_days_only():
    panel, closes = _fixture()
    stats = module_ic_stats(panel, closes, horizon=10, window=60)["alpha"]
    assert stats["status"] == "ok"
    assert stats["n_days"] == 60
    assert stats["n_eff"] == pytest.approx(6.0)
    assert stats["mean_ic"] > 0
    assert stats["t_nw"] is not None and stats["t_nw"] > 0
    # Only days whose 10-row horizon matured: the last 10 closes dates are never used.
    ic, matured = daily_ic_series(panel, closes, 10)
    assert matured.index.max() == closes.index[-11]


def test_lookahead_perturbation_future_closes_leave_past_ic_bit_identical():
    panel, closes = _fixture()
    as_of = closes.index[90]
    base = module_ic_stats(panel, closes, horizon=10, window=60, as_of=as_of)
    base_ic, _ = daily_ic_series(panel, closes, 10, as_of=as_of)
    mutated = closes.copy()
    mutated.loc[mutated.index > as_of] = 1e9  # corrupt the future
    mut_panel = panel.copy()
    mut_panel.loc[mut_panel["trading_date"] > as_of, "raw_score"] = -0.123  # future scores too
    after = module_ic_stats(mut_panel, mutated, horizon=10, window=60, as_of=as_of)
    after_ic, _ = daily_ic_series(mut_panel, mutated, 10, as_of=as_of)
    assert base == after
    pd.testing.assert_series_equal(base_ic, after_ic, check_exact=True)


def test_newey_west_t_is_smaller_than_naive_t_on_autocorrelated_series():
    rng = np.random.RandomState(3)
    # AR(1)-ish overlapping-horizon IC series: strongly positively autocorrelated.
    e = rng.normal(0, 1, 400)
    x = np.convolve(e, np.ones(10) / 10, mode="valid") * 0.1 + 0.02
    t_nw, se = newey_west_t(x, 9)
    t_naive = naive_t(x)
    assert t_nw is not None and t_naive is not None and se is not None
    assert abs(t_nw) < abs(t_naive)


def test_newey_west_lag_zero_matches_population_naive():
    x = np.array([0.1, -0.05, 0.2, 0.03, 0.07, -0.01])
    t0, _ = newey_west_t(x, 0)
    n = len(x)
    expected = x.mean() / math.sqrt(x.var(ddof=0) / n)
    assert t0 == pytest.approx(expected, rel=1e-12)


def test_newey_west_degenerate_series_is_none_not_zero():
    assert newey_west_t([0.1, 0.1, 0.1], 2) == (None, None)
    assert newey_west_t([0.1], 0) == (None, None)
    assert naive_t([0.2, 0.2]) is None


def test_constant_score_module_is_undefined_never_ic_zero():
    panel, closes = _fixture()
    panel["raw_score"] = 0.4  # e.g. macro_regime: same score for every symbol
    stats = module_ic_stats(panel, closes, horizon=10, window=60)["alpha"]
    assert stats["status"] == "undefined"
    assert stats["mean_ic"] is None and stats["t_nw"] is None


def test_thin_cross_section_is_undefined():
    panel, closes = _fixture(n_syms=10)
    stats = module_ic_stats(panel, closes, horizon=10, window=60)["alpha"]
    assert stats["status"] == "undefined"
    assert stats["n_days"] == 0


def test_missing_bars_drop_the_pair_never_a_zero_return():
    panel, closes = _fixture(n_syms=20)
    holed = closes.copy()
    # Knock out one symbol's bars for a stretch: those (date, symbol) pairs
    # must be DROPPED. Filling them with an unchanged price (a 0 return)
    # would give a different IC.
    holed.iloc[40:80, 0] = np.nan
    ic_holed, _ = daily_ic_series(panel, holed, 10)
    zero_filled = closes.copy()
    zero_filled.iloc[40:80, 0] = closes.iloc[39, 0]  # flat price = 0 return
    ic_zero, _ = daily_ic_series(panel, zero_filled, 10)
    # Dropping the pair: recompute the IC by hand without S00 on an affected day.
    day = closes.index[45]
    sub = panel[(panel["trading_date"] == day) & (panel["symbol"] != "S00")].set_index("symbol")["raw_score"]
    fwd = (closes.shift(-10) / closes - 1).loc[day, sub.index]
    expected = sub.rank().corr(fwd.rank())
    assert ic_holed.loc[day] == pytest.approx(expected, abs=1e-12)
    assert ic_holed.loc[day] != pytest.approx(ic_zero.loc[day], abs=1e-9)


def test_short_history_is_immature_and_absent_module_unavailable():
    panel, closes = _fixture(n_days=40)
    stats = module_ic_stats(panel, closes, horizon=10, window=60, modules=["alpha", "ghost"])
    assert stats["alpha"]["status"] == "immature"
    assert stats["alpha"]["n_eff"] == pytest.approx(30 / 10)
    assert stats["ghost"]["status"] == "unavailable"
    assert stats["ghost"]["n_eff"] is None


def test_no_matured_day_is_immature_with_zero_days():
    panel, closes = _fixture(n_days=8)
    stats = module_ic_stats(panel, closes, horizon=10, window=60)["alpha"]
    assert stats["status"] == "immature"
    assert stats["n_days"] == 0


def test_tz_aware_and_lowercase_symbol_inputs_align():
    panel, closes = _fixture()
    tz = closes.copy()
    tz.index = tz.index.tz_localize("America/New_York")
    p2 = panel.copy()
    p2["symbol"] = p2["symbol"].str.lower()
    a = module_ic_stats(panel, closes, 10, 60)["alpha"]
    b = module_ic_stats(p2, tz, 10, 60)["alpha"]
    assert a == b


def test_window_counts_defined_days_so_n_eff_can_mature():
    """Review fix: undefined days inside the window used to cap n_eff below 6."""
    panel, closes = _fixture(n_days=200)
    dates = sorted(panel["trading_date"].unique())
    flat = set(dates[::2])  # every other day: a constant cross-section (undefined)
    panel.loc[panel["trading_date"].isin(flat), "raw_score"] = 0.3
    stats = module_ic_stats(panel, closes, horizon=10, window=60)["alpha"]
    assert stats["n_days"] == 60
    assert stats["n_eff"] == pytest.approx(6.0)
    assert stats["status"] == "ok"
    assert stats["n_undefined_days"] > 0


def test_thin_closes_row_is_dropped_before_the_row_based_horizon():
    panel, closes = _fixture()
    base_ic, _ = daily_ic_series(panel, closes, 10)
    # A half-empty extra row (e.g. a holiday a vendor reports for 3 names)
    # must not shift every h-row-forward return around it.
    holiday = pd.Timestamp("2026-03-14")  # a Saturday, between business days in the fixture
    extra = pd.DataFrame([[np.nan] * closes.shape[1]], index=[holiday], columns=closes.columns)
    extra.iloc[0, :3] = 100.0
    with_thin = pd.concat([closes, extra]).sort_index()
    thin_ic, _ = daily_ic_series(panel, with_thin, 10)
    pd.testing.assert_series_equal(base_ic, thin_ic, check_exact=True)
