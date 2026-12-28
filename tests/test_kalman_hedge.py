import numpy as np
import pandas as pd
import pytest
from pairs.kalman_hedge import KalmanHedgeRatio, KalmanHedgeRatioTracker

def _stationary_prices(n, alpha, beta, noise, seed=42):
    """Prices with log y = alpha + beta * log x + noise and log x stationary around 0."""
    rng = np.random.default_rng(seed)
    log_x = rng.normal(0, 0.05, n)
    log_y = alpha + beta * log_x + rng.normal(0, noise, n)
    return pd.Series(np.exp(log_y)), pd.Series(np.exp(log_x))


def test_kalman_hedge_stationary_recovery():
    """
    The filter recovers the log-log slope and the intercept at the first bar's X
    (log X is measured from its first value).
    """
    y, x = _stationary_prices(300, alpha=1.0, beta=1.5, noise=0.005)
    hedge_df = KalmanHedgeRatio().estimate_hedge_ratio(y, x)

    assert len(hedge_df) == 300
    assert list(hedge_df.columns) == ['alpha', 'beta', 'spread']
    assert hedge_df['beta'].iloc[-20:].mean() == pytest.approx(1.5, abs=0.05)
    assert hedge_df['alpha'].iloc[-20:].mean() == pytest.approx(1.0 + 1.5 * np.log(x.iloc[0]), abs=0.01)


def test_kalman_tracker_step_by_step():
    """The online tracker converges to a negative slope as well."""
    y, x = _stationary_prices(50, alpha=0.5, beta=-0.8, noise=0.002)
    tracker = KalmanHedgeRatioTracker()
    betas = [tracker.update(y_t, x_t)[1] for y_t, x_t in zip(y, x)]
    assert betas[-1] == pytest.approx(-0.8, abs=0.1)


def test_unusable_prices_are_dropped_not_filled():
    y, x = _stationary_prices(60, alpha=1.0, beta=1.0, noise=0.005)
    y.iloc[10], x.iloc[20], x.iloc[30] = np.nan, 0.0, -5.0
    hedge_df = KalmanHedgeRatio().estimate_hedge_ratio(y, x)
    assert len(hedge_df) == 57
    assert not {10, 20, 30} & set(hedge_df.index)
