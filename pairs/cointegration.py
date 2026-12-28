"""Pairs-trading cointegration utilities, all on log prices: Engle-Granger pair screening corrected for the number of pairs tested, AR(1) mean-reversion half-life estimation, and rolling ADF p-value checks used to detect cointegration breaks."""

import logging

import numpy as np
import pandas as pd
import statsmodels.api as sm
from statsmodels.tsa.adfvalues import mackinnonp
from statsmodels.tsa.stattools import coint
from dataclasses import dataclass

from pairs.kalman_hedge import usable_price_pair
from validation.multiple_testing import benjamini_hochberg, benjamini_hochberg_adjusted

logger = logging.getLogger(__name__)

# Bars in the rolling cointegration check, and the shortest history a pair is screened on.
COINTEGRATION_WINDOW = 250
# Lagged differences in the rolling ADF regression. Fixed, because choosing it by AIC at
# every bar costs a dozen regressions per bar and buys nothing here: the spread is close to
# an AR(1), and in simulation one lag passes unrelated pairs as often as AIC does (also with
# bid-ask-like noise in the prices) and finds real pairs at a similar rate.
ADF_LAGS = 1

@dataclass
class Pair:
    ticker1: str
    ticker2: str
    p_value: float  # Engle-Granger, already corrected for testing both directions
    half_life: float
    adjusted_p_value: float = float("nan")  # Benjamini-Hochberg over every pair tested

def compute_half_life(spread_series: pd.Series) -> float:
    """
    Calculate the half-life of mean reversion using an AR(1) model on the spread:
    u_t - u_{t-1} = lambda * u_{t-1} + epsilon_t
    where half-life HL = -ln(2) / ln(1 + lambda)
    """
    if len(spread_series) < 10:
        return np.nan
        
    spread_lag = spread_series.shift(1).dropna()
    spread_diff = spread_series.diff().dropna()
    
    # Align indices
    common_idx = spread_lag.index.intersection(spread_diff.index)
    if len(common_idx) < 10:
        return np.nan
        
    x = spread_lag.loc[common_idx].values
    y = spread_diff.loc[common_idx].values
    if np.std(x) < 1e-12:  # a constant spread has no mean reversion to measure
        return np.nan
    
    try:
        # Run OLS with a constant
        x_const = sm.add_constant(x)
        # Note: If x is collinear, add_constant might return single column or params length might be 1.
        # So check the number of parameters returned.
        model = sm.OLS(y, x_const).fit()
        if len(model.params) < 2:
            return np.nan
        lambda_val = model.params[1]
    except Exception:
        return np.nan
        
    # Check for mean reversion
    if lambda_val >= 0 or (1 + lambda_val) <= 0:
        return np.nan
        
    hl = -np.log(2) / np.log(1 + lambda_val)
    return hl

def expanding_half_life(spread_series: pd.Series, min_bars: int) -> pd.Series:
    """
    compute_half_life of every prefix of the spread: the value at bar t uses bars up to t
    only. NaN until the prefix holds `min_bars` measured spread values, and wherever the
    prefix does not mean-revert.
    """
    level = spread_series.shift(1)
    change = spread_series.diff()
    measured = (level.notna() & change.notna()).to_numpy()
    x = np.where(measured, level.to_numpy(dtype=float), 0.0)
    y = np.where(measured, change.to_numpy(dtype=float), 0.0)
    n = np.cumsum(measured).astype(float)
    sum_x, sum_y = np.cumsum(x), np.cumsum(y)
    with np.errstate(divide="ignore", invalid="ignore"):
        var_x = np.cumsum(x * x) / n - (sum_x / n) ** 2
        cov_xy = np.cumsum(x * y) / n - (sum_x / n) * (sum_y / n)
        slope = np.where(np.sqrt(np.maximum(var_x, 0.0)) >= 1e-12, cov_xy / var_x, np.nan)
        # Same rule as compute_half_life: mean reversion needs -1 < slope < 0.
        half_life = np.where((slope < 0) & (slope > -1), -np.log(2) / np.log1p(slope), np.nan)
    enough = spread_series.notna().cumsum().to_numpy() >= min_bars
    return pd.Series(np.where(enough, half_life, np.nan), index=spread_series.index)

def _engle_granger_pvalue(log_y: np.ndarray, log_x: np.ndarray) -> float:
    """Engle-Granger p-value (null: no cointegration) of log_y regressed on log_x; NaN if it cannot be computed."""
    try:
        _, p_val, _ = coint(log_y, log_x, trend='c')
    except Exception as exc:
        logger.debug("Engle-Granger test failed: %s", exc)
        return np.nan
    return float(p_val)

def find_cointegrated_pairs(price_df: pd.DataFrame, p_threshold: float = 0.05, max_pairs: int = 20) -> list[Pair]:
    """
    Runs the Engle-Granger cointegration test on log prices for all ticker combinations.

    The result depends on which leg is regressed on the other, so both directions are
    tested and the pair's p-value is min(1, 2 * the smaller one). `p_threshold` is then a
    false-discovery rate: Benjamini-Hochberg over every pair actually tested (a pair with
    under COINTEGRATION_WINDOW common bars, or whose test fails, is not). Only after that
    are survivors filtered to a half-life between 5 and 60 days and cut to `max_pairs`.

    `ticker1` is the regressed leg (Y) of the stronger direction, `ticker2` its hedge (X).
    """
    tested = []
    tickers = price_df.columns
    n = len(tickers)
    
    for i in range(n):
        for j in range(i + 1, n):
            t1, t2 = tickers[i], tickers[j]
            price1, price2 = usable_price_pair(price_df[t1], price_df[t2])
            if len(price1) < COINTEGRATION_WINDOW:
                continue
            log1, log2 = np.log(price1.to_numpy()), np.log(price2.to_numpy())
            p_12 = _engle_granger_pvalue(log1, log2)
            p_21 = _engle_granger_pvalue(log2, log1)
            if not (np.isfinite(p_12) and np.isfinite(p_21)):
                continue
            p_val = min(1.0, 2.0 * min(p_12, p_21))
            if p_12 <= p_21:
                tested.append((t1, t2, p_val, log1, log2))
            else:
                tested.append((t2, t1, p_val, log2, log1))

    p_values = [row[2] for row in tested]
    significant = benjamini_hochberg(p_values, alpha=p_threshold)
    adjusted = benjamini_hochberg_adjusted(p_values)

    pairs = []
    for (t1, t2, p_val, log_y, log_x), keep, p_adj in zip(tested, significant, adjusted):
        if not keep:
            continue
        # OLS to get spread residuals
        try:
            spread = sm.OLS(log_y, sm.add_constant(log_x)).fit().resid
            hl = compute_half_life(pd.Series(spread))
        except Exception as exc:
            logger.debug("Half-life failed for %s/%s: %s", t1, t2, exc)
            continue
        if 5 <= hl <= 60:
            pairs.append(Pair(ticker1=t1, ticker2=t2, p_value=p_val, half_life=hl, adjusted_p_value=p_adj))

    # Sort by p-value ascending
    pairs.sort(key=lambda p: p.p_value)
    return pairs[:max_pairs]

def rolling_adf_pvalue(spread_series: pd.Series, window: int = COINTEGRATION_WINDOW, lags: int = ADF_LAGS) -> pd.Series:
    """
    Computes the ADF unit-root p-value of the spread over a rolling window.

    The spread is the residual of an estimated regression, so the statistic is read
    against the Engle-Granger distribution for two series (MacKinnon, constant, N=2), not
    the plain ADF one, which would call unrelated pairs cointegrated far too often.
    The statistic is statsmodels' adfuller(window, maxlag=lags, autolag=None), solved for
    all windows at once. NaN while a window is short, holds a NaN, or is constant.
    """
    values = spread_series.to_numpy(dtype=float)
    pvalues = np.full(len(values), np.nan)
    rows = window - 1 - lags          # regression rows per window
    dof = rows - (2 + lags)           # constant, level and the lagged differences
    if len(values) < window or dof < 1:
        return pd.Series(pvalues, index=spread_series.index)

    change = np.diff(values)
    # Columns, one row per bar: the change, the level before it, then the lagged changes.
    columns = [change[lags:], values[lags:-1]]
    columns += [change[lags - k: len(change) - k] for k in range(1, lags + 1)]
    windows = np.lib.stride_tricks.sliding_window_view(np.column_stack(columns), rows, axis=0)
    full = np.lib.stride_tricks.sliding_window_view(values, window)
    with np.errstate(invalid="ignore"):
        solvable = np.isfinite(full).all(axis=1) & (full.std(axis=1) >= 1e-12)

    for start in range(0, len(windows), 1000):  # bounded memory on long histories
        picked = start + np.flatnonzero(solvable[start: start + 1000])
        if picked.size == 0:
            continue
        # Subtracting the window mean from every column is the regression's constant.
        block = windows[picked] - windows[picked].mean(axis=2, keepdims=True)
        scale = np.sqrt((block ** 2).sum(axis=2, keepdims=True))
        measurable = (scale[:, :, 0] >= 1e-12).all(axis=1)
        picked, block, scale = picked[measurable], block[measurable], scale[measurable]
        if picked.size == 0:
            continue
        block = block / scale         # unit columns: the t-statistic does not change
        y, x = block[:, 0, :], block[:, 1:, :]
        inverse = np.linalg.pinv(x @ x.transpose(0, 2, 1), hermitian=True)
        coef = np.einsum("bij,bjr,br->bi", inverse, x, y)
        resid = y - np.einsum("bi,bir->br", coef, x)
        std_err = np.sqrt((resid ** 2).sum(axis=1) / dof * inverse[:, 0, 0])
        for position, b, se in zip(picked, coef[:, 0], std_err):
            if se >= 1e-12:
                pvalues[position + window - 1] = float(mackinnonp(b / se, regression="c", N=2))
    return pd.Series(pvalues, index=spread_series.index)
