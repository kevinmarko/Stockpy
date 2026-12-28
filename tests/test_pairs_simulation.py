import numpy as np
import pandas as pd
from signals.pairs_trading import generate_pairs_signals
from pairs.simulation import run_pairs_backtrader_simulation


def test_pairs_backtrader_simulation():
    """
    Test that the Backtrader pairs trading backtester runs successfully
    and outputs the final portfolio value and a series of returns.
    """
    rng = np.random.default_rng(42)
    n = 900  # 500 bars of history before the first signal
    dates = pd.date_range(start='2020-01-01', periods=n, freq='B')
    
    # 1. Create a synthetic pair with cointegrated logs
    log_x = np.log(100.0) + np.cumsum(rng.normal(0, 0.01, n))
    spread = [0.0]
    for _ in range(n - 1):
        spread.append(0.9 * spread[-1] + rng.normal(0, 0.008))
    
    y_series = pd.Series(np.exp(0.5 + 0.8 * log_x + np.array(spread)), index=dates)
    x_series = pd.Series(np.exp(log_x), index=dates)
    
    # 2. Generate signals
    signals_df = generate_pairs_signals(y_series, x_series)
    assert (signals_df["position"] != 0.0).any()
    
    # 3. Run simulation
    final_val, daily_returns = run_pairs_backtrader_simulation(
        y_series,
        x_series,
        signals_df,
        initial_cash=100000.0,
        y_name="AssetY",
        x_name="AssetX"
    )
    
    # 4. Assertions
    assert isinstance(final_val, float)
    assert final_val > 0.0
    assert isinstance(daily_returns, pd.Series)
    assert len(daily_returns) == n
    assert not daily_returns.isna().any()
    assert (daily_returns != 0.0).any()
