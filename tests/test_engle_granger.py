import numpy as np
import pandas as pd
import pytest
from pairs.cointegration import COINTEGRATION_WINDOW, find_cointegrated_pairs, compute_half_life

def test_engle_granger_cointegration():
    """
    Test that find_cointegrated_pairs correctly identifies cointegrated series
    and rejects random walk pairs.
    """
    rng = np.random.default_rng(42)
    n = 750
    # Log prices: a random walk X, and Y cointegrated with it through an AR(1)
    # spread of 0.9 (half life ~ 6.5 days)
    log_x = np.log(100.0) + np.cumsum(rng.normal(0, 0.01, n))
    spread = [0.0]
    for _ in range(n - 1):
        spread.append(0.9 * spread[-1] + rng.normal(0, 0.01))
    x = np.exp(log_x)
    y = np.exp(1.0 + 0.5 * log_x + np.array(spread))
    
    # Create another random walk Z that is independent
    z = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    
    df = pd.DataFrame({
        'Y': y,
        'X': x,
        'Z': z
    })
    
    # Run cointegration finder
    pairs = find_cointegrated_pairs(df, p_threshold=0.05)
    
    # The pair (Y, X) should be identified as cointegrated
    pair_names = [(p.ticker1, p.ticker2) for p in pairs]
    assert ('Y', 'X') in pair_names or ('X', 'Y') in pair_names
    
    # The pair (Y, Z) or (X, Z) should NOT be identified
    assert not any('Z' in names for names in pair_names)

def test_short_history_is_not_screened():
    """Fewer common bars than the cointegration window: the pair is not tested at all."""
    rng = np.random.default_rng(1)
    x = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.01, COINTEGRATION_WINDOW - 1)))
    df = pd.DataFrame({'Y': x * np.exp(rng.normal(0, 0.01, len(x))), 'X': x})
    assert find_cointegrated_pairs(df) == []

def test_half_life_calculation():
    """
    Test that compute_half_life returns expected values for mean-reverting series
    and infinity/nan/large values for non-mean-reverting series.
    """
    # 1. Create a mean-reverting series (AR(1) with coeff 0.9 -> lambda = -0.1)
    # Expected half life = -ln(2) / ln(0.9) = 6.57 days
    np.random.seed(42)
    n = 500
    spread = [0.0]
    for _ in range(n):
        spread.append(0.9 * spread[-1] + np.random.normal(0, 0.1))
        
    spread_series = pd.Series(spread)
    hl = compute_half_life(spread_series)
    assert 5.0 <= hl <= 8.0
    
    # 2. Create a non-mean-reverting series (random walk, lambda = 0)
    rw_series = pd.Series(np.cumsum(np.random.normal(0, 1, n)))
    hl_rw = compute_half_life(rw_series)
    assert hl_rw > 100 or np.isinf(hl_rw) or np.isnan(hl_rw)
