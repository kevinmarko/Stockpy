"""Pairs-trading signal generator: combines the cointegration test, half-life filter, Kalman dynamic hedge ratio, and rolling spread z-score into entry/exit/stop signals (entry |Z|>2, exit on 0-cross or cointegration break, stop |Z|>4). Advisory analytics only — not wired into the per-ticker SignalAggregator."""

import numpy as np
import pandas as pd
from pairs.kalman_hedge import KalmanHedgeRatio
from pairs.cointegration import compute_half_life, rolling_adf_pvalue

from validation.thresholds import (
    PAIRS_ENTRY_Z_SCORE,
    PAIRS_STOP_LOSS_Z_SCORE,
    PAIRS_ADF_EXIT_PVALUE
)


def _pairs_positions(
    z_score: np.ndarray,
    rolling_p: np.ndarray,
    entry_threshold: float,
    exit_threshold: float,
    stop_loss_threshold: float,
    adf_exit_threshold: float,
) -> np.ndarray:
    """Position (+1 long Y / -1 short Y / 0 flat) per bar from the z-score and
    rolling ADF p-value series.

    Entry is gated by the same conditions that force an exit (audit f0323):
    a fresh position needs the cointegration intact (``p <= adf_exit_threshold``)
    and the spread inside the stop (``|z| < stop_loss_threshold``). Without the
    gate, a bar with ``p > adf_exit_threshold`` or ``|z| > stop`` and
    ``|z| > entry`` would enter and exit on the very next bar, flipping every
    bar. After a stop-loss exit the pair stays flat until ``|z|`` has returned
    inside the entry band (``|z| < entry_threshold``), so the spread falling
    from beyond the stop to just inside it does not re-enter immediately.
    A bar with an unmeasured z-score or p-value reports 0 and leaves the
    carried position state untouched (unchanged from the original machine).
    """
    positions = np.zeros(len(z_score), dtype=float)
    current_pos = 0.0
    stopped_out = False

    for t in range(len(z_score)):
        z = z_score[t]
        p = rolling_p[t]
        if np.isnan(z) or np.isnan(p):
            positions[t] = 0.0
            continue

        if current_pos == 0.0:
            if stopped_out:
                if abs(z) < entry_threshold:
                    stopped_out = False
            elif p <= adf_exit_threshold and abs(z) < stop_loss_threshold:
                if z > entry_threshold:
                    current_pos = -1.0  # Short Y, Long X
                elif z < -entry_threshold:
                    current_pos = 1.0   # Long Y, Short X
        else:
            should_exit = False
            if current_pos == 1.0:
                if z >= exit_threshold or p > adf_exit_threshold or z < -stop_loss_threshold:
                    should_exit = True
                if z < -stop_loss_threshold:
                    stopped_out = True
            elif current_pos == -1.0:
                if z <= -exit_threshold or p > adf_exit_threshold or z > stop_loss_threshold:
                    should_exit = True
                if z > stop_loss_threshold:
                    stopped_out = True

            if should_exit:
                current_pos = 0.0

        positions[t] = current_pos
    return positions


def generate_pairs_signals(
    y_prices: pd.Series,
    x_prices: pd.Series,
    entry_threshold: float = None,
    exit_threshold: float = 0.0,
    stop_loss_threshold: float = None,
    adf_window: int = 60,
    adf_exit_threshold: float = None,
    half_life_lookback: int = 63
) -> pd.DataFrame:
    entry_threshold = entry_threshold if entry_threshold is not None else PAIRS_ENTRY_Z_SCORE
    stop_loss_threshold = stop_loss_threshold if stop_loss_threshold is not None else PAIRS_STOP_LOSS_Z_SCORE
    adf_exit_threshold = adf_exit_threshold if adf_exit_threshold is not None else PAIRS_ADF_EXIT_PVALUE
    """
    Generates trading signals for a pair of cointegrated assets Y and X.
    Uses a Kalman Filter to dynamically estimate the hedge ratio (beta) and intercept (alpha).

    Signals:
    - Entry: |Z_t| > entry_threshold
    - Exit: Z_t crosses exit_threshold (0) OR cointegration breaks (rolling ADF p > adf_exit_threshold)
      OR stop loss hit (|Z_t| > stop_loss_threshold)

    Lookahead-free: the Kalman hedge ratio uses the forward filter (kf.filter),
    the rolling z-score / ADF windows are trailing, and the half-life that sets
    the z-score window length is estimated from a causal in-sample warmup prefix
    (``half_life_lookback`` bars) rather than the full series — see below.

    Returns:
    - pd.DataFrame containing columns:
      y, x, alpha, beta, spread, z_score, rolling_p, position, daily_returns, turnover
    """
    entry_threshold = entry_threshold if entry_threshold is not None else PAIRS_ENTRY_Z_SCORE
    stop_loss_threshold = stop_loss_threshold if stop_loss_threshold is not None else PAIRS_STOP_LOSS_Z_SCORE
    adf_exit_threshold = adf_exit_threshold if adf_exit_threshold is not None else PAIRS_ADF_EXIT_PVALUE

    kh = KalmanHedgeRatio()
    hedge_df = kh.estimate_hedge_ratio(y_prices, x_prices)
    
    idx = hedge_df.index
    y = y_prices.loc[idx]
    x = x_prices.loc[idx]
    alpha = hedge_df['alpha']
    beta = hedge_df['beta']
    
    # Spread: u_t = y_t - (alpha_t + beta_t * x_t)
    spread = y - (alpha + beta * x)
    
    # Half-life of mean reversion sets the rolling z-score window length. Estimate
    # it from a CAUSAL in-sample warmup prefix (the first `half_life_lookback`
    # bars) rather than the full spread series: a full-sample estimate leaks
    # post-bar information into the window length applied at every earlier bar
    # (an in-sample parameter lookahead). Half-life is a slowly-varying structural
    # property of the pair, so a fixed prefix estimate is a sound lookahead-free
    # proxy; for the tradeable region (t >= warmup) the window depends only on
    # data strictly before it. Short segments (len < lookback) fall back to the
    # whole segment, which carries no "future" beyond itself.
    warmup = min(len(spread), max(10, half_life_lookback))
    hl = compute_half_life(spread.iloc[:warmup])
    if np.isinf(hl) or np.isnan(hl) or hl <= 0:
        hl = 20.0  # Default fallback

    hl_int = int(max(5, min(60, np.round(hl))))
    zscore_window = int(2 * hl_int)
    
    # Rolling z-score of spread
    spread_mean = spread.rolling(window=zscore_window, min_periods=zscore_window // 2).mean()
    spread_std = spread.rolling(window=zscore_window, min_periods=zscore_window // 2).std()
    # Degenerate-std guard (this repo's `< 1e-12` convention -- mirrors
    # signals/multifactor.py::_zscore_winsorize): an exact-zero std against a
    # nonzero numerator would otherwise produce `inf`, which `pd.isna()` does
    # NOT catch, silently defeating the state machine's only NaN guard below.
    z_score = pd.Series(
        np.where(spread_std >= 1e-12, (spread - spread_mean) / spread_std, np.nan),
        index=spread.index,
    )
    # The window length above was fitted on bars [0, warmup), so a z-score at
    # any bar before warmup - 1 would use bars after it (lookahead inside the
    # prefix: docs/known_issues/pairs_warmup_prefix_lookahead_2026_11.md).
    # Those bars get no z-score, hence no position.
    z_score.iloc[: max(0, warmup - 1)] = np.nan
    
    # Rolling adf p-value
    rolling_p = rolling_adf_pvalue(spread, window=adf_window)
    
    # State machine for generating positions
    positions = pd.Series(
        _pairs_positions(
            z_score.to_numpy(dtype=float), rolling_p.to_numpy(dtype=float),
            entry_threshold, exit_threshold, stop_loss_threshold, adf_exit_threshold,
        ),
        index=idx,
    )

    # Calculate daily returns
    # Daily return on capital:
    # Capital = y_{t-1} + |beta_{t-1}| * x_{t-1}
    # Return = position_{t-1} * ((y_t - y_{t-1}) - beta_{t-1} * (x_t - x_{t-1})) / Capital
    y_diff = y.diff()
    x_diff = x.diff()
    
    y_lag = y.shift(1)
    x_lag = x.shift(1)
    beta_lag = beta.shift(1)
    pos_lag = positions.shift(1)
    
    capital = y_lag + beta_lag.abs() * x_lag
    raw_return = pos_lag * (y_diff - beta_lag * x_diff) / capital
    daily_returns = raw_return.fillna(0.0)
    
    # Calculate turnover
    # Change in position represents trading activity
    # If position changes, turnover is the total size traded divided by capital
    # Trade size of Y is 1 unit of Y, trade size of X is beta units of X.
    pos_diff = positions.diff().abs()
    trade_size = pos_diff * (y + beta.abs() * x)
    turnover = (trade_size / capital).fillna(0.0)
    
    signals_df = pd.DataFrame(index=idx)
    signals_df['y'] = y
    signals_df['x'] = x
    signals_df['alpha'] = alpha
    signals_df['beta'] = beta
    signals_df['spread'] = spread
    signals_df['z_score'] = z_score
    signals_df['rolling_p'] = rolling_p
    signals_df['position'] = positions
    signals_df['daily_returns'] = daily_returns
    signals_df['turnover'] = turnover
    
    return signals_df
