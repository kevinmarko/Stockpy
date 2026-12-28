"""Pairs-trading signal generator, on log prices: combines the recursive hedge ratio, its one-step-ahead spread, a half-life-sized rolling z-score and a rolling cointegration check into entry/exit/stop signals (entry |Z|>2, exit on 0-cross or cointegration break, stop |Z|>4). Advisory analytics only — not wired into the per-ticker SignalAggregator."""

import numpy as np
import pandas as pd
from pairs.kalman_hedge import BURN_IN_BARS, KalmanHedgeRatio, usable_price_pair
from pairs.cointegration import COINTEGRATION_WINDOW, expanding_half_life, rolling_adf_pvalue

from validation.thresholds import (
    PAIRS_ENTRY_Z_SCORE,
    PAIRS_STOP_LOSS_Z_SCORE,
    PAIRS_ADF_EXIT_PVALUE
)

# Smallest spread standard deviation (log units, so a millionth of the price) that is a
# measured one. Two proportional series leave a spread of pure rounding noise near 1e-9.
MIN_SPREAD_STD = 1e-6
# Post-burn-in spread bars the first half-life is fitted on.
HALF_LIFE_MIN_BARS = 250
# Bars a pair needs before its first z-score, hence its first possible position.
MIN_HISTORY_BARS = BURN_IN_BARS + max(HALF_LIFE_MIN_BARS, COINTEGRATION_WINDOW)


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
    A bar with an unmeasured z-score or p-value closes any position: with no
    reading there is no exit or stop check, and a later bar must pass the entry
    gate again. A stop-out stays in force across the gap.
    """
    positions = np.zeros(len(z_score), dtype=float)
    current_pos = 0.0
    stopped_out = False

    for t in range(len(z_score)):
        z = z_score[t]
        p = rolling_p[t]
        if np.isnan(z) or np.isnan(p):
            current_pos = 0.0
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
    adf_window: int = COINTEGRATION_WINDOW,
    adf_exit_threshold: float = None,
    half_life_min_bars: int = HALF_LIFE_MIN_BARS
) -> pd.DataFrame:
    """
    Generates trading signals for a pair of cointegrated assets Y and X from their PRICES.
    A recursive filter estimates the intercept (alpha) and hedge ratio (beta) of log Y on
    log X; the spread is each bar's log Y minus the prediction from the bar before.

    Signals:
    - Entry: |Z_t| > entry_threshold
    - Exit: Z_t crosses exit_threshold (0) OR cointegration breaks (rolling ADF p > adf_exit_threshold)
      OR stop loss hit (|Z_t| > stop_loss_threshold)

    History: the first BURN_IN_BARS bars only settle the filter, and the first half-life
    and ADF value each need 250 bars after that. Before bar MIN_HISTORY_BARS (500) every
    statistic is NaN and the position is 0; a shorter history has no signal at all.

    Lookahead-free: the filter is a forward recursion, the z-score and ADF windows are
    trailing, and the half-life that sets the z-score window at bar t is fitted on the
    spread up to bar t.

    Returns:
    - pd.DataFrame on the bars where both prices are usable, containing columns:
      y, x (prices), alpha, beta, spread (log units: 0.01 is about 1%), half_life, z_score,
      rolling_p, position, weight_y, weight_x (leg weights set at that close), daily_returns,
      turnover (both on 1 unit of gross exposure)
    """
    entry_threshold = entry_threshold if entry_threshold is not None else PAIRS_ENTRY_Z_SCORE
    stop_loss_threshold = stop_loss_threshold if stop_loss_threshold is not None else PAIRS_STOP_LOSS_Z_SCORE
    adf_exit_threshold = adf_exit_threshold if adf_exit_threshold is not None else PAIRS_ADF_EXIT_PVALUE

    y, x = usable_price_pair(y_prices, x_prices)
    hedge_df = KalmanHedgeRatio().estimate_hedge_ratio(y, x)
    idx = hedge_df.index
    alpha = hedge_df['alpha']
    beta = hedge_df['beta']

    # Spread: u_t = log y_t - (alpha_{t-1} + beta_{t-1} * (log x_t - log x_0)). Using the
    # state from the bar before keeps today's move out of its own prediction. Burn-in bars
    # are blanked here, so nothing below can use them.
    spread = hedge_df['spread'].copy()
    # Burn-in is counted from X's first move: while X is flat the filter learns nothing about beta.
    x_moved = (x != x.shift(1)).to_numpy()[1:]
    first_move = int(x_moved.argmax()) if x_moved.any() else len(x)
    spread.iloc[:first_move + BURN_IN_BARS] = np.nan

    # Half-life of mean reversion sets the rolling z-score window length and nothing else.
    # It is refitted at every bar on the spread so far, so no bar uses a window length
    # estimated from later bars (docs/known_issues/pairs_warmup_prefix_lookahead_2026_11.md).
    # A spread that does not mean-revert has no half-life, hence no z-score and no position.
    half_life = expanding_half_life(spread, half_life_min_bars)
    zscore_window = 2 * half_life.round().clip(5, 60)  # NaN stays NaN

    # Rolling z-score of the spread, each bar with its own window length.
    # Degenerate-std guard, stricter than the repo's usual 1e-12 (see MIN_SPREAD_STD).
    # Without one, a zero std gives `inf`, which the state machine's NaN check misses.
    z_score = pd.Series(np.nan, index=idx)
    for length in zscore_window.dropna().unique():
        rolling = spread.rolling(window=int(length), min_periods=int(length) // 2)
        spread_std = rolling.std()
        z = (spread - rolling.mean()) / spread_std.where(spread_std >= MIN_SPREAD_STD)
        z_score = z_score.where(zscore_window != length, z)

    # Rolling cointegration check (Engle-Granger critical values)
    rolling_p = rolling_adf_pvalue(spread, window=adf_window)
    
    # State machine for generating positions
    positions = pd.Series(
        _pairs_positions(
            z_score.to_numpy(dtype=float), rolling_p.to_numpy(dtype=float),
            entry_threshold, exit_threshold, stop_loss_threshold, adf_exit_threshold,
        ),
        index=idx,
    )

    # Leg weights set at each close, summing to 1 in absolute value while in a position.
    # A log-log beta is a dollar ratio, so each dollar of Y is hedged with beta dollars of X.
    # Flat bars weigh exactly 0, whether or not beta is known.
    flat = positions == 0.0
    weight_y = (positions / (1.0 + beta.abs())).mask(flat, 0.0)
    weight_x = (-beta * weight_y).mask(flat, 0.0)

    # Daily return on capital from the weights held since the previous close (simple returns):
    # position_{t-1} * (r^y_t - beta_{t-1} * r^x_t) / (1 + |beta_{t-1}|)
    held_y = weight_y.shift(1, fill_value=0.0)
    held_x = weight_x.shift(1, fill_value=0.0)
    growth_y = (y / y.shift(1)).fillna(1.0)  # only the first bar has no previous close
    growth_x = (x / x.shift(1)).fillna(1.0)
    daily_returns = held_y * (growth_y - 1.0) + held_x * (growth_x - 1.0)

    # Turnover: what is traded at the close, over both legs, to move from the weights the
    # day's returns left behind to the new targets. It counts entries, exits and the daily
    # re-hedge as beta and prices move.
    equity_growth = 1.0 + daily_returns
    equity_growth = equity_growth.where(equity_growth > 1e-12)  # capital wiped out: unmeasurable
    turnover = (
        (weight_y - held_y * growth_y / equity_growth).abs()
        + (weight_x - held_x * growth_x / equity_growth).abs()
    )
    
    signals_df = pd.DataFrame(index=idx)
    signals_df['y'] = y
    signals_df['x'] = x
    signals_df['alpha'] = alpha
    signals_df['beta'] = beta
    signals_df['spread'] = spread
    signals_df['half_life'] = half_life
    signals_df['z_score'] = z_score
    signals_df['rolling_p'] = rolling_p
    signals_df['position'] = positions
    signals_df['weight_y'] = weight_y
    signals_df['weight_x'] = weight_x
    signals_df['daily_returns'] = daily_returns
    signals_df['turnover'] = turnover
    
    return signals_df
