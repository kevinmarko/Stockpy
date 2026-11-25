"""Statistics for the paper lab's pre-registered reads.

Pure numpy/pandas. Used by ``scripts/lab_backtest.py`` (phase 1) and later by
the lab's 3-month and 12-month reads.

The primary metric of every lab strategy group is d_t, the treatment's net
daily return minus the control's (``docs/experiments/lab_README.md`` rule 6).
Rule 7 fixes the test: the mean of d_t with a **moving-block** bootstrap,
20-day blocks, 10,000 draws, seeded, one-sided.

How the one-sided p is computed. Daily differences are serially correlated
(the two arms share holdings for weeks at a time), so days cannot be
resampled one by one. Instead each draw stitches together random runs of
``block_len`` consecutive days (a block may start anywhere from day 0 to day
``n - block_len``; no wrap-around, which is what "moving block" means, as
opposed to the circular variant in ``validation/paired_bootstrap.py``). The
spread of the resampled means approximates the sampling spread of the mean.
Centering those means on the observed mean gives the null distribution of
"mean = 0", and the one-sided p for "treatment beats control" is the share
of centered draws at least as large as the observed mean:

    p_better = (1 + #{m*_b - m >= m}) / (1 + B)

and for "treatment is worse than control" (the 12-month paper read):

    p_worse = (1 + #{m*_b - m <= m}) / (1 + B)

The ``1 +`` in numerator and denominator keeps p away from exactly 0, the
standard correction for a finite number of draws (Davison and Hinkley 1997).

Honesty rules: fewer than ``MIN_OBS`` finite days returns ``None`` for every
statistic with a reason, never a made-up p.
"""
from __future__ import annotations

import math
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd

__all__ = [
    "MIN_OBS",
    "TRADING_DAYS_PER_YEAR",
    "DEFAULT_BLOCK_LEN",
    "DEFAULT_N_DRAWS",
    "DEFAULT_SEED",
    "moving_block_bootstrap_mean",
    "annualized_sharpe",
    "max_drawdown",
    "return_correlation",
    "detectable_sharpe_gain",
]

#: Fewer finite days than this is not enough to bootstrap honestly.
MIN_OBS: int = 60
TRADING_DAYS_PER_YEAR: float = 252.0
#: Pre-registered in lab_README.md rule 7.
DEFAULT_BLOCK_LEN: int = 20
DEFAULT_N_DRAWS: int = 10_000
#: Fixed seed for every lab read (the registration date), so a read is
#: reproducible bit for bit.
DEFAULT_SEED: int = 20261125
#: Draws are made in chunks so memory stays bounded on 20+ year histories.
_CHUNK: int = 500
_DEGENERATE_STD: float = 1e-12
#: z(0.95) + z(0.80), the constant in lab_README.md's power formula.
_Z_SUM: float = 2.487


def _clean(series: pd.Series) -> pd.Series:
    return pd.Series(series, dtype=float).replace([np.inf, -np.inf], np.nan).dropna()


def _empty(n: int, block_len: int, n_draws: int, seed: int, reason: str) -> Dict[str, Any]:
    return {
        "n": int(n),
        "block_len": int(block_len),
        "n_draws": int(n_draws),
        "seed": int(seed),
        "reason": reason,
        "start": None,
        "end": None,
        "mean_daily": None,
        "mean_annualized": None,
        "p_better": None,
        "p_worse": None,
        "ci90_low_annualized": None,
        "ci90_high_annualized": None,
    }


def moving_block_bootstrap_mean(
    d: pd.Series,
    *,
    block_len: int = DEFAULT_BLOCK_LEN,
    n_draws: int = DEFAULT_N_DRAWS,
    seed: int = DEFAULT_SEED,
) -> Dict[str, Any]:
    """One-sided moving-block bootstrap test of ``mean(d) > 0`` (and ``< 0``).

    ``d`` is a daily series of return differences (treatment minus control).
    Non-finite days are dropped. Returns the observed mean (daily and x252),
    both one-sided p-values (see the module docstring), and a two-sided 90%
    percentile interval of the annualized mean, which equals the pair of
    one-sided 95% bounds.
    """
    block_len = max(1, int(block_len))
    n_draws = int(n_draws)
    x = _clean(d)
    n = len(x)
    if n < MIN_OBS:
        return _empty(n, block_len, n_draws, seed, f"only {n} finite days (< {MIN_OBS})")
    if n_draws < 1:
        return _empty(n, block_len, n_draws, seed, "n_draws < 1")
    block_len = min(block_len, n)
    values = x.to_numpy(dtype=float)
    observed = float(values.mean())
    n_blocks = int(math.ceil(n / block_len))
    offsets = np.arange(block_len)
    rng = np.random.default_rng(int(seed))
    means = np.empty(n_draws, dtype=float)
    done = 0
    while done < n_draws:
        m = min(_CHUNK, n_draws - done)
        # Moving blocks: a start can be any day that leaves a full block.
        starts = rng.integers(0, n - block_len + 1, size=(m, n_blocks))
        idx = (starts[:, :, None] + offsets[None, None, :]).reshape(m, -1)[:, :n]
        means[done:done + m] = values[idx].mean(axis=1)
        done += m
    centered = means - observed
    p_better = (1.0 + float(np.sum(centered >= observed))) / (1.0 + n_draws)
    p_worse = (1.0 + float(np.sum(centered <= observed))) / (1.0 + n_draws)
    lo, hi = (float(v) * TRADING_DAYS_PER_YEAR for v in np.percentile(means, [5.0, 95.0]))
    first, last = x.index[0], x.index[-1]
    return {
        "n": int(n),
        "block_len": int(block_len),
        "n_draws": int(n_draws),
        "seed": int(seed),
        "reason": None,
        "start": str(pd.Timestamp(first).date()) if isinstance(first, (pd.Timestamp, np.datetime64)) else str(first),
        "end": str(pd.Timestamp(last).date()) if isinstance(last, (pd.Timestamp, np.datetime64)) else str(last),
        "mean_daily": observed,
        "mean_annualized": observed * TRADING_DAYS_PER_YEAR,
        "p_better": p_better,
        "p_worse": p_worse,
        "ci90_low_annualized": lo,
        "ci90_high_annualized": hi,
    }


def annualized_sharpe(returns: pd.Series) -> Optional[float]:
    """Mean over standard deviation of daily returns, times sqrt(252).

    Excess over cash is not subtracted: every lab comparison is between two
    arms over the same days, so the cash rate cancels in the difference.
    ``None`` when fewer than ``MIN_OBS`` days or the series is constant.
    """
    x = _clean(returns)
    if len(x) < MIN_OBS:
        return None
    sd = float(x.std(ddof=1))
    if not math.isfinite(sd) or sd < _DEGENERATE_STD:
        return None
    return float(x.mean()) / sd * math.sqrt(TRADING_DAYS_PER_YEAR)


def max_drawdown(returns: pd.Series) -> Optional[float]:
    """Largest peak-to-trough fall of the compounded equity curve, as a
    negative fraction (``-0.25`` is a 25% drawdown). ``None`` if empty."""
    x = _clean(returns)
    if x.empty:
        return None
    equity = (1.0 + x).cumprod()
    peak = equity.cummax()
    return float((equity / peak - 1.0).min())


def return_correlation(a: pd.Series, b: pd.Series) -> Optional[float]:
    """Pearson correlation of two daily return series on their common finite
    days (the rho in lab_README.md's power formula). ``None`` if too short."""
    frame = pd.concat([_clean(a).rename("a"), _clean(b).rename("b")], axis=1, join="inner").dropna()
    if len(frame) < MIN_OBS:
        return None
    if frame["a"].std() < _DEGENERATE_STD or frame["b"].std() < _DEGENERATE_STD:
        return None
    return float(frame["a"].corr(frame["b"]))


def detectable_sharpe_gain(years: float, rho: float) -> Optional[float]:
    """The Sharpe gain a test of this length detects with 80% power at
    one-sided alpha 0.05 (lab_README.md): 2.487 x sqrt(2(1 - rho)) / sqrt(years).

    Lets a backtest report state, next to its result, how small an effect it
    could have seen given the rho it actually measured.
    """
    if years is None or rho is None or years <= 0 or not (-1.0 <= rho < 1.0):
        return None
    return _Z_SUM * math.sqrt(2.0 * (1.0 - rho)) / math.sqrt(years)
