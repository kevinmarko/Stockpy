import pytest
import pandas as pd
import numpy as np
try:
    import pandas_ta as ta
except ImportError:
    import pandas_ta_classic as ta
try:
    from tests.lookahead_check import verify_no_lookahead, make_synthetic_ohlcv
except ImportError:
    from lookahead_check import verify_no_lookahead, make_synthetic_ohlcv
from research_engine import AdvancedResearchEngine

# Seed random number generator for reproducibility
np.random.seed(42)

@pytest.fixture
def synthetic_ohlcv_data():
    """Generates synthetic stock price history (100 days)."""
    return make_synthetic_ohlcv(periods=100, seed=42)

@pytest.fixture
def synthetic_spy_data():
    """Generates synthetic SPY index price history (100 days)."""
    dates = pd.date_range(end="2026-06-24", periods=100)
    close = 400.0 + np.cumsum(np.random.normal(0, 2.0, 100))
    return pd.DataFrame({"Close": close}, index=dates)

def test_the_harness_catches_a_real_leak(synthetic_ohlcv_data):
    """A centred window reads two bars ahead. If this passes the harness, no test using it can fail."""
    def centred(df, t):
        return df['Close'].rolling(window=5, center=True).mean().iloc[t]

    assert not verify_no_lookahead(centred, synthetic_ohlcv_data, t=50)

def test_the_harness_rejects_a_check_with_nothing_to_compare(synthetic_ohlcv_data):
    with pytest.raises(AssertionError, match="nothing to compare"):
        verify_no_lookahead(lambda df, t: np.nan, synthetic_ohlcv_data, t=50)

def test_rsi_lookahead(synthetic_ohlcv_data):
    """Verifies that RSI has no lookahead bias."""
    def rsi_at(df, t):
        # pandas_ta requires enough history, so t must be >= 14
        return ta.rsi(df['Close'], length=14).iloc[t]

    # Test at index 50
    assert verify_no_lookahead(rsi_at, synthetic_ohlcv_data, t=50)

def test_macd_lookahead(synthetic_ohlcv_data):
    """Verifies that MACD line and signal have no lookahead bias."""
    def macd_at(column):
        def value(df, t):
            return ta.macd(df['Close'], fast=12, slow=26, signal=9)[column].iloc[t]
        return value

    assert verify_no_lookahead(macd_at('MACD_12_26_9'), synthetic_ohlcv_data, t=50)
    assert verify_no_lookahead(macd_at('MACDs_12_26_9'), synthetic_ohlcv_data, t=50)

def test_atr_lookahead(synthetic_ohlcv_data):
    """Verifies that ATR has no lookahead bias."""
    def atr_at(df, t):
        return ta.atr(df['High'], df['Low'], df['Close'], length=14).iloc[t]

    assert verify_no_lookahead(atr_at, synthetic_ohlcv_data, t=50)

def test_aroon_lookahead(synthetic_ohlcv_data):
    """Verifies that Aroon Oscillator has no lookahead bias."""
    def aroon_osc_at(df, t):
        return ta.aroon(df['High'], df['Low'], length=25)['AROONOSC_25'].iloc[t]

    assert verify_no_lookahead(aroon_osc_at, synthetic_ohlcv_data, t=50)

def test_chandelier_exit_lookahead(synthetic_ohlcv_data):
    """Verifies that Chandelier Exit has no lookahead bias."""
    def chandelier_at(df, t):
        atr = ta.atr(df['High'], df['Low'], df['Close'], length=22)
        rolling_max_high = df['High'].rolling(window=22).max()
        return (rolling_max_high - (3.0 * atr)).iloc[t]

    assert verify_no_lookahead(chandelier_at, synthetic_ohlcv_data, t=50)

def test_rs_momentum_slope_lookahead(synthetic_ohlcv_data, synthetic_spy_data):
    """The slope is one number "as of the asset's last bar", so SPY's later bars must not move it."""
    research_engine = AdvancedResearchEngine(risk_free_rate=0.04)

    def slope_as_of(spy_df, t):
        return research_engine.calculate_relative_strength_momentum_slope(
            synthetic_ohlcv_data['Close'].iloc[:t + 1], spy_df['Close']
        )

    assert verify_no_lookahead(slope_as_of, synthetic_spy_data, t=50)


def test_rolling_beta_lookahead_ticker_perturbation(synthetic_ohlcv_data, synthetic_spy_data):
    """Verifies calculate_rolling_beta has no lookahead bias when the TICKER
    series is perturbed after the cutoff (SPY held fixed via closure)."""
    from processing_engine import calculate_rolling_beta

    def beta_at(df, t):
        return calculate_rolling_beta(df, synthetic_spy_data, window=20).iloc[t]

    assert verify_no_lookahead(beta_at, synthetic_ohlcv_data, t=50)


def test_rolling_beta_lookahead_spy_perturbation(synthetic_ohlcv_data, synthetic_spy_data):
    """Verifies calculate_rolling_beta has no lookahead bias when the SPY
    series itself is perturbed after the cutoff (ticker held fixed via
    closure) -- the mirror case of the ticker-perturbation test above,
    since beta depends on BOTH series and either one could leak the future."""
    from processing_engine import calculate_rolling_beta

    def beta_at_spy_perturbed(spy_df, t):
        return calculate_rolling_beta(synthetic_ohlcv_data, spy_df, window=20).iloc[t]

    assert verify_no_lookahead(beta_at_spy_perturbed, synthetic_spy_data, t=50)
