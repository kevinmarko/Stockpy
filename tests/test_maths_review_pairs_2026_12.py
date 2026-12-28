"""Pairs-trading maths review (2026-12): the spread is the pair's own mispricing.

The old filter ran on raw prices with noise settings so loose that alpha and
beta absorbed the spread: on simulated pairs with a 10-day half-life the
computed spread correlated 0.18 with the true one and read a 0.2-day half-life.
These tests simulate pairs whose true spread is known and check what the code
recovers. Everything is seeded and offline.
"""
import numpy as np
import pandas as pd
import pytest
from statsmodels.tsa.adfvalues import mackinnonp
from statsmodels.tsa.stattools import adfuller

from pairs import cointegration
from pairs.cointegration import (
    ADF_LAGS,
    COINTEGRATION_WINDOW,
    compute_half_life,
    expanding_half_life,
    find_cointegrated_pairs,
    rolling_adf_pvalue,
)
from pairs.kalman_hedge import (
    BURN_IN_BARS,
    FORGETTING_FACTOR,
    KalmanHedgeRatio,
    KalmanHedgeRatioTracker,
)
from signals.pairs_trading import HALF_LIFE_MIN_BARS, MIN_HISTORY_BARS, generate_pairs_signals
from validation.multiple_testing import benjamini_hochberg, benjamini_hochberg_adjusted

TRUE_BETA = 1.2
TRUE_HALF_LIFE = 10.0
FIRST_SIGNAL = MIN_HISTORY_BARS - 1


def _cointegrated(seed: int, n: int = 1500):
    """log y = 0.3 + 1.2 log x + u, with u an AR(1) of 10-day half-life."""
    rng = np.random.default_rng(seed)
    log_x = np.log(80.0) + np.cumsum(rng.normal(0, 0.015, n))
    rho = 0.5 ** (1.0 / TRUE_HALF_LIFE)
    shocks = rng.normal(0, 0.01, n)
    u = np.zeros(n)
    for t in range(1, n):
        u[t] = rho * u[t - 1] + shocks[t]
    idx = pd.bdate_range("2015-01-01", periods=n)
    return (
        pd.Series(np.exp(0.3 + TRUE_BETA * log_x + u), index=idx),
        pd.Series(np.exp(log_x), index=idx),
        pd.Series(u, index=idx),
    )


def _independent(seed: int, n: int = 1500):
    rng = np.random.default_rng(10_000 + seed)
    idx = pd.bdate_range("2015-01-01", periods=n)
    walks = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.015, (n, 2)), axis=0))
    return pd.Series(walks[:, 0], index=idx), pd.Series(walks[:, 1], index=idx)


def _entries(position: pd.Series) -> int:
    pos = position.to_numpy()
    prev = np.r_[0.0, pos[:-1]]
    return int(((pos != 0.0) & (pos != prev)).sum())


# ---------------------------------------------------------------------------
# The spread
# ---------------------------------------------------------------------------

def test_true_spread_and_half_life_are_recovered():
    correlations, half_lives, betas = [], [], []
    for seed in range(12):
        y, x, true_spread = _cointegrated(seed)
        sig = generate_pairs_signals(y, x)
        settled = sig.index[MIN_HISTORY_BARS:]
        correlations.append(np.corrcoef(sig.loc[settled, "spread"], true_spread.loc[settled])[0, 1])
        half_lives.append(compute_half_life(sig.loc[settled, "spread"]))
        betas.append(sig["beta"].iloc[-1])
    assert np.median(correlations) > 0.9
    assert min(correlations) > 0.8
    # 1000 bars of a 10-day half-life: the estimate itself is noisy and biased low.
    assert all(4.0 <= hl <= 20.0 for hl in half_lives), half_lives
    assert 6.5 <= np.median(half_lives) <= 13.0
    assert np.median(betas) == pytest.approx(TRUE_BETA, abs=0.1)


def test_spread_is_the_one_step_ahead_innovation():
    y, x, _ = _cointegrated(1, n=600)
    est = KalmanHedgeRatio().estimate_hedge_ratio(y, x)
    regressor = np.log(x) - np.log(x.iloc[0])
    predicted = est["alpha"].shift(1) + est["beta"].shift(1) * regressor
    expected = np.log(y) - predicted
    np.testing.assert_allclose(est["spread"].iloc[5:], expected.iloc[5:], atol=1e-12)


def test_filter_is_discounted_least_squares():
    """Against a separate solution: weighted least squares, weight 0.998**age."""
    y, x, _ = _cointegrated(2, n=700)
    est = KalmanHedgeRatio().estimate_hedge_ratio(y, x)
    regressor = np.log(x / x.iloc[0]).to_numpy()
    for t in (249, 450, 699):
        root_weight = np.sqrt(FORGETTING_FACTOR ** np.arange(t, -1, -1.0))
        design = np.column_stack([np.ones(t + 1), regressor[: t + 1]])
        coef, *_ = np.linalg.lstsq(
            design * root_weight[:, None], np.log(y.to_numpy()[: t + 1]) * root_weight, rcond=None
        )
        np.testing.assert_allclose(est[["alpha", "beta"]].iloc[t], coef, atol=1e-5)


def test_batch_equals_online_tracker():
    y, x, _ = _cointegrated(3, n=400)
    x.iloc[100] = np.nan  # a missing quote carries no information in either class
    batch = KalmanHedgeRatio().estimate_hedge_ratio(y, x)
    tracker = KalmanHedgeRatioTracker()
    online = pd.DataFrame(
        [(*tracker.update(a, b), tracker.spread) for a, b in zip(y, x)],
        index=y.index, columns=["alpha", "beta", "spread"],
    )
    assert y.index[100] not in batch.index
    assert np.isnan(online["spread"].iloc[100])
    pd.testing.assert_frame_equal(batch, online.loc[batch.index], check_exact=True)


def test_covariance_stays_symmetric_and_positive_over_a_long_history():
    y, x, _ = _cointegrated(4, n=6000)
    tracker = KalmanHedgeRatioTracker()
    for a, b in zip(y, x):
        tracker.update(a, b)
    cov = tracker.state_covariance
    assert cov[0, 1] == cov[1, 0]
    assert (np.linalg.eigvalsh(cov) > 0).all()


@pytest.mark.parametrize("scale_y,scale_x", [(1000.0, 1.0), (1.0, 0.01), (0.05, 40.0)])
def test_price_units_do_not_matter(scale_y, scale_x):
    """A split or a currency change multiplies a price: nothing tradeable may move."""
    y, x, _ = _cointegrated(5, n=900)
    base = generate_pairs_signals(y, x)
    scaled = generate_pairs_signals(y * scale_y, x * scale_x)
    cols = ["beta", "spread", "half_life", "z_score", "rolling_p", "position", "daily_returns", "turnover"]
    np.testing.assert_allclose(scaled[cols], base[cols], rtol=1e-6, atol=1e-8)


def test_unidentified_hedge_ratio_is_nan():
    idx = pd.bdate_range("2020-01-01", periods=600)
    y, _, _ = _cointegrated(6, n=600)
    flat_x = pd.Series(50.0, index=idx)
    y.index = idx
    sig = generate_pairs_signals(y, flat_x)
    assert sig[["beta", "spread", "z_score"]].isna().all().all()
    assert (sig["position"] == 0.0).all()


# ---------------------------------------------------------------------------
# Rolling cointegration check
# ---------------------------------------------------------------------------

def test_rolling_adf_matches_statsmodels_with_engle_granger_critical_values():
    rng = np.random.default_rng(0)
    series = pd.Series(np.cumsum(rng.normal(0, 0.01, 330)))
    got = rolling_adf_pvalue(series)
    assert got.iloc[: COINTEGRATION_WINDOW - 1].isna().all()
    for t in (COINTEGRATION_WINDOW - 1, 280, 329):
        window = series.iloc[t - COINTEGRATION_WINDOW + 1: t + 1]
        stat = adfuller(window, maxlag=ADF_LAGS, autolag=None, regression="c")[0]
        assert got.iloc[t] == pytest.approx(float(mackinnonp(stat, regression="c", N=2)), abs=1e-8)


def test_rolling_adf_is_nan_when_unmeasurable():
    constant = pd.Series(np.full(300, 0.25))
    assert rolling_adf_pvalue(constant).isna().all()
    gap = pd.Series(np.random.default_rng(1).normal(0, 1, 600))
    gap.iloc[300] = np.nan
    p = rolling_adf_pvalue(gap)
    assert p.iloc[300: 300 + COINTEGRATION_WINDOW].isna().all()
    assert p.iloc[299] == p.iloc[299] and p.iloc[300 + COINTEGRATION_WINDOW] < 0.01


def test_adf_check_size_and_power():
    """The live gate is p <= 0.10. On unrelated walks it must pass about that often."""
    def pass_rate(pairs):
        rates = []
        for y, x in pairs:
            p = generate_pairs_signals(y, x)["rolling_p"].iloc[FIRST_SIGNAL:]
            assert p.notna().all()
            rates.append(float((p <= 0.10).mean()))
        return float(np.mean(rates))

    size = pass_rate(_independent(s) for s in range(40))
    power = pass_rate(_cointegrated(s)[:2] for s in range(20))
    assert size <= 0.15
    assert power >= 0.5
    assert power > 4 * size


def test_few_entries_on_independent_random_walks():
    null = np.mean([_entries(generate_pairs_signals(*_independent(s))["position"]) for s in range(20)])
    real = np.mean([_entries(generate_pairs_signals(*_cointegrated(s)[:2])["position"]) for s in range(20)])
    assert null <= 4.0  # was 44 in the same 1500 bars
    assert real > 2 * null


# ---------------------------------------------------------------------------
# History, half-life and causality
# ---------------------------------------------------------------------------

def test_minimum_history_is_burn_in_plus_the_longest_window():
    assert BURN_IN_BARS == 250
    assert MIN_HISTORY_BARS == BURN_IN_BARS + max(HALF_LIFE_MIN_BARS, COINTEGRATION_WINDOW)


@pytest.mark.parametrize("n", [0, 1, 40, BURN_IN_BARS, MIN_HISTORY_BARS - 1])
def test_short_history_has_no_signal(n):
    y, x, _ = _cointegrated(7, n=max(n, 1))
    sig = generate_pairs_signals(y.iloc[:n], x.iloc[:n])
    assert len(sig) == n
    assert sig[["half_life", "z_score", "rolling_p"]].isna().all().all()
    assert (sig["position"] == 0.0).all()
    assert (sig["daily_returns"] == 0.0).all()
    assert (sig["turnover"] == 0.0).all()


def test_nothing_is_reported_before_its_history_exists():
    y, x, _ = _cointegrated(8, n=MIN_HISTORY_BARS + 50)
    sig = generate_pairs_signals(y, x)
    assert sig["spread"].iloc[:BURN_IN_BARS].isna().all()
    assert sig["spread"].iloc[BURN_IN_BARS:].notna().all()
    for col in ("half_life", "z_score", "rolling_p"):
        assert sig[col].iloc[:FIRST_SIGNAL].isna().all(), col
        assert np.isfinite(sig[col].iloc[FIRST_SIGNAL]), col


def test_expanding_half_life_equals_the_direct_fit():
    y, x, _ = _cointegrated(9, n=900)
    spread = generate_pairs_signals(y, x)["spread"]
    expanding = expanding_half_life(spread, HALF_LIFE_MIN_BARS)
    for t in (FIRST_SIGNAL, 700, 899):
        assert expanding.iloc[t] == pytest.approx(compute_half_life(spread.iloc[: t + 1]), rel=1e-7)


def test_no_mean_reversion_means_no_half_life_and_no_position(monkeypatch):
    """An unmeasured half-life used to become 20 days. Now there is no z-score."""
    from signals import pairs_trading

    monkeypatch.setattr(
        pairs_trading, "expanding_half_life", lambda s, m: pd.Series(np.nan, index=s.index)
    )
    y, x, _ = _cointegrated(10, n=800)
    sig = generate_pairs_signals(y, x)
    assert sig["z_score"].isna().all()
    assert (sig["position"] == 0.0).all()


@pytest.mark.parametrize("cutoff", [120, 300, 520, 700, 1000])
def test_changing_the_future_leaves_the_past_bit_identical(cutoff):
    y, x, _ = _cointegrated(11, n=1200)
    base = generate_pairs_signals(y, x)
    rng = np.random.default_rng(99)
    futures = {
        "drift": (np.exp(np.cumsum(rng.normal(0.002, 0.03, 1200 - cutoff - 1))), 1.0),
        "jump": (5.0, 0.2),
        "missing": (np.nan, 1.0),
    }
    for name, (move_y, move_x) in futures.items():
        y2, x2 = y.copy(), x.copy()
        y2.iloc[cutoff + 1:] *= move_y
        x2.iloc[cutoff + 1:] *= move_x
        changed = generate_pairs_signals(y2, x2)
        pd.testing.assert_frame_equal(
            base.iloc[: cutoff + 1], changed.iloc[: cutoff + 1], check_exact=True, obj=name, check_freq=False
        )


# ---------------------------------------------------------------------------
# P&L and turnover
# ---------------------------------------------------------------------------

def test_returns_and_turnover_equal_a_two_leg_dollar_simulation():
    """Hold real share counts, mark them, trade back to target at every close."""
    traded = 0
    for seed in range(4):
        y, x, _ = _cointegrated(20 + seed)
        sig = generate_pairs_signals(y, x)
        equity, shares_y, shares_x = 1_000_000.0, 0.0, 0.0
        returns, turnover = [], []
        prev_y = prev_x = np.nan
        for row in sig.itertuples():
            pnl = 0.0
            if np.isfinite(prev_y):
                pnl = shares_y * (row.y - prev_y) + shares_x * (row.x - prev_x)
            returns.append(pnl / equity)
            equity += pnl
            dollars_y = dollars_x = 0.0
            if row.position != 0.0:
                dollars_y = equity * row.position / (1.0 + abs(row.beta))
                dollars_x = -row.beta * dollars_y
                assert abs(dollars_y) + abs(dollars_x) == pytest.approx(equity)
            traded_dollars = abs(dollars_y - shares_y * row.y) + abs(dollars_x - shares_x * row.x)
            turnover.append(traded_dollars / equity)
            shares_y, shares_x = dollars_y / row.y, dollars_x / row.x
            prev_y, prev_x = row.y, row.x
        np.testing.assert_allclose(sig["daily_returns"], returns, atol=1e-12)
        np.testing.assert_allclose(sig["turnover"], turnover, atol=1e-12)
        traded += _entries(sig["position"])

        held = (sig["position"] != 0.0) & (sig["position"] == sig["position"].shift(1))
        assert (sig.loc[held, "turnover"] > 0.0).all()  # re-hedging while held costs something
    assert traded > 10


# ---------------------------------------------------------------------------
# Screening
# ---------------------------------------------------------------------------

def test_adjusted_pvalues_agree_with_the_bh_decision():
    rng = np.random.default_rng(3)
    p = np.r_[rng.uniform(0, 1, 30), rng.uniform(0, 0.004, 5), np.nan]
    adjusted = benjamini_hochberg_adjusted(p)
    assert [bool(a <= 0.05) for a in adjusted] == benjamini_hochberg(p, alpha=0.05)
    assert np.isnan(adjusted[-1])
    assert benjamini_hochberg_adjusted([0.01, 0.04, 0.03]) == pytest.approx([0.03, 0.04, 0.04])
    assert benjamini_hochberg_adjusted([]) == []


def test_null_universe_screens_nearly_empty():
    """10 unrelated names are 45 pairs: at 5% per test about two or more used to pass."""
    found = 0
    for seed in range(6):
        rng = np.random.default_rng(500 + seed)
        prices = pd.DataFrame(
            100.0 * np.exp(np.cumsum(rng.normal(0, 0.015, (500, 10)), axis=0)),
            columns=[f"N{i}" for i in range(10)],
        )
        found += len(find_cointegrated_pairs(prices))
    assert found <= 2


def test_screen_corrects_for_both_directions_and_pairs_actually_tested(monkeypatch):
    n = 300
    rng = np.random.default_rng(0)
    prices = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.01, (n, 4)), axis=0)), columns=list("ABCD"))
    prices.loc[prices.index[: n - 100], "D"] = np.nan  # too short: its three pairs are not tested
    level = {"A": 0.0, "B": 1000.0, "C": 2000.0}
    raw = {("A", "B"): 0.5, ("B", "A"): 0.007, ("A", "C"): 0.6, ("C", "A"): 0.3, ("B", "C"): 0.9, ("C", "B"): 0.8}
    logs = np.log(prices)

    def name(series):
        return next(c for c in level if np.allclose(series, logs[c].to_numpy()))

    monkeypatch.setattr(cointegration, "coint", lambda a, b, trend: (0.0, raw[(name(a), name(b))], None))
    monkeypatch.setattr(cointegration, "compute_half_life", lambda s: 12.0)
    pairs = find_cointegrated_pairs(prices, p_threshold=0.05)
    assert len(pairs) == 1
    # B on A had the smaller p, so B is the regressed leg (ticker1).
    assert (pairs[0].ticker1, pairs[0].ticker2) == ("B", "A")
    assert pairs[0].p_value == pytest.approx(0.014)         # doubled for the two directions
    assert pairs[0].adjusted_p_value == pytest.approx(0.042)  # times 3 pairs tested, not 6
    assert find_cointegrated_pairs(prices, p_threshold=0.04) == []


def test_half_life_filter_runs_after_the_correction(monkeypatch):
    """A pair dropped for its half-life was still tested, so it still counts in m."""
    rng = np.random.default_rng(0)
    prices = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.01, (300, 3)), axis=0)), columns=list("ABC"))
    monkeypatch.setattr(cointegration, "coint", lambda a, b, trend: (0.0, 0.01, None))
    lives = iter([2.0, np.nan, 12.0])
    monkeypatch.setattr(cointegration, "compute_half_life", lambda s: next(lives))
    pairs = find_cointegrated_pairs(prices)
    assert len(pairs) == 1
    assert pairs[0].adjusted_p_value == pytest.approx(0.02)


def test_real_pair_survives_among_unrelated_names():
    y, x, _ = _cointegrated(30, n=1000)
    others = np.random.default_rng(30).normal(0, 0.015, (1000, 5))
    prices = pd.DataFrame(100.0 * np.exp(np.cumsum(others, axis=0)), index=y.index, columns=list("ABCDE"))
    prices["Y"], prices["X"] = y, x
    pairs = find_cointegrated_pairs(prices)
    assert {pairs[0].ticker1, pairs[0].ticker2} == {"X", "Y"}
    assert pairs[0].p_value <= pairs[0].adjusted_p_value <= 0.05


def test_proportional_prices_never_trade():
    _, x, _ = _cointegrated(3, n=900)
    sig = generate_pairs_signals(2.0 * x, x)
    assert sig["z_score"].isna().all()
    assert (sig["position"] == 0.0).all() and (sig["turnover"] == 0.0).all()


def test_burn_in_starts_when_x_first_moves():
    y, x, _ = _cointegrated(4, n=900)
    x.iloc[:300] = x.iloc[0]
    sig = generate_pairs_signals(y, x)
    # Bar 300 is X's first move away from its flat start, so bar 299 plays the part of bar 0.
    assert sig["spread"].first_valid_index() == sig.index[299 + BURN_IN_BARS]
    # A flat X never identifies a hedge ratio.
    assert generate_pairs_signals(y, x * 0 + 50.0)["spread"].isna().all()


def test_unrelated_pairs_are_not_called_tradeable(monkeypatch):
    import pairs_ondemand

    readings = []
    for seed in range(12):
        y, x = _independent(seed, n=pairs_ondemand.ANALYZE_LOOKBACK_DAYS)
        monkeypatch.setattr(pairs_ondemand, "_fetch_close", lambda _p, s, y=y, x=x: y if s == "AAA" else x)
        readings.append(pairs_ondemand.analyze_pair("AAA", "BBB", object()))
    in_range = [r for r in readings if r["half_life"] and 5 <= r["half_life"] <= 60]
    assert len(in_range) >= 4, "the half-life alone does not tell them apart"
    assert sum(r["half_life_tradeable"] for r in readings) <= 2
