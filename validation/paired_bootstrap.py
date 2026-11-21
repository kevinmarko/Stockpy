"""Paired circular block bootstrap of a daily return difference.

Pure numpy/pandas helper used by the dynamic-signal-weight replay validation
(``scripts/refresh_validations.py::signal_replay_weighting_family``, plan
``.claude/dynamic_signal_weights_implementation_plan.md`` section 5). The
question it answers is "does book A beat book B?" where both books trade the
SAME dates, so the unit of resampling is the *paired difference* ``a - b`` and
the resampling keeps runs of consecutive days together (circular blocks) so the
serial dependence of daily returns is respected.

Honesty rules (CONSTRAINT #4): fewer than ``MIN_OBS`` finite paired days, or a
degenerate input, returns ``None`` for every statistic -- never a fabricated
interval. The result is deterministic for a given ``seed``.
"""
from __future__ import annotations

import math
from typing import Any, Dict

import numpy as np
import pandas as pd

__all__ = ["paired_block_bootstrap", "MIN_OBS", "TRADING_DAYS_PER_YEAR"]

#: Fewer paired observations than this is not enough to bootstrap honestly.
MIN_OBS: int = 60
TRADING_DAYS_PER_YEAR: float = 252.0
#: Resamples are drawn in chunks so memory stays bounded for long histories.
_CHUNK: int = 250
#: A series with a std below this is "constant" (never ``== 0``).
_DEGENERATE_STD: float = 1e-12


def _sharpe(x: np.ndarray) -> np.ndarray:
    """Annualized Sharpe along the last axis; NaN where the std is degenerate."""
    mu = x.mean(axis=-1)
    sd = x.std(axis=-1, ddof=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        out = mu / sd * math.sqrt(TRADING_DAYS_PER_YEAR)
    return np.where(sd >= _DEGENERATE_STD, out, np.nan)


def _empty(n: int, block_len: int, n_resamples: int, seed: int, alpha: float, reason: str) -> Dict[str, Any]:
    return {
        "n": int(n), "block_len": int(block_len), "n_resamples": int(n_resamples),
        "seed": int(seed), "alpha": float(alpha), "reason": reason,
        "start": None, "end": None,
        "mean_diff_daily": None, "mean_diff_annualized": None,
        "ci_low_daily": None, "ci_high_daily": None,
        "ci_low_annualized": None, "ci_high_annualized": None,
        "excludes_zero": None, "significant_underperformance": None,
        "significant_outperformance": None,
        "sharpe_a": None, "sharpe_b": None, "sharpe_diff": None,
        "sharpe_diff_ci_low": None, "sharpe_diff_ci_high": None,
    }


def paired_block_bootstrap(
    a: pd.Series,
    b: pd.Series,
    *,
    block_len: int = 20,
    n_resamples: int = 2000,
    seed: int = 20261121,
    alpha: float = 0.05,
) -> Dict[str, Any]:
    """Circular block bootstrap of ``mean(a - b)`` (and the Sharpe difference).

    ``a`` and ``b`` are aligned on their common index and only days where BOTH
    are finite are used. Each resample concatenates ``ceil(n / block_len)``
    circular blocks of ``block_len`` consecutive paired days (random start,
    wrapping around the end) and truncates to ``n``; the SAME resampled day
    indices are applied to both series, so the Sharpe difference is paired too.

    Returns a dict with the point estimate and the two-sided ``1 - alpha``
    percentile interval of the mean daily difference (primary), the same in
    annualized units (x252), whether the interval excludes zero, and the paired
    Sharpe difference with its interval. Every statistic is ``None`` (with a
    ``reason``) when fewer than :data:`MIN_OBS` paired days exist.
    """
    block_len = max(1, int(block_len))
    n_resamples = int(n_resamples)
    frame = pd.concat(
        [pd.Series(a, dtype=float).rename("a"), pd.Series(b, dtype=float).rename("b")],
        axis=1, join="inner",
    ).replace([np.inf, -np.inf], np.nan).dropna()
    n = len(frame)
    if n < MIN_OBS:
        return _empty(n, block_len, n_resamples, seed, alpha, f"only {n} paired finite days (< {MIN_OBS})")
    if n_resamples < 1:
        return _empty(n, block_len, n_resamples, seed, alpha, "n_resamples < 1")
    av = frame["a"].to_numpy(dtype=float)
    bv = frame["b"].to_numpy(dtype=float)
    diff = av - bv
    block_len = min(block_len, n)
    n_blocks = int(math.ceil(n / block_len))
    offsets = np.arange(block_len)
    rng = np.random.default_rng(int(seed))

    means = np.empty(n_resamples, dtype=float)
    sharpe_d = np.empty(n_resamples, dtype=float)
    done = 0
    while done < n_resamples:
        m = min(_CHUNK, n_resamples - done)
        starts = rng.integers(0, n, size=(m, n_blocks))
        idx = ((starts[:, :, None] + offsets[None, None, :]) % n).reshape(m, -1)[:, :n]
        means[done:done + m] = diff[idx].mean(axis=1)
        sharpe_d[done:done + m] = _sharpe(av[idx]) - _sharpe(bv[idx])
        done += m

    lo_q, hi_q = 100.0 * alpha / 2.0, 100.0 * (1.0 - alpha / 2.0)
    ci_lo, ci_hi = (float(v) for v in np.percentile(means, [lo_q, hi_q]))
    s_ok = sharpe_d[np.isfinite(sharpe_d)]
    if s_ok.size >= max(10, n_resamples // 2):
        s_lo, s_hi = (float(v) for v in np.percentile(s_ok, [lo_q, hi_q]))
    else:
        s_lo = s_hi = None
    sa = float(_sharpe(av))
    sb = float(_sharpe(bv))
    sa = sa if math.isfinite(sa) else None
    sb = sb if math.isfinite(sb) else None
    mean_diff = float(diff.mean())
    ann = TRADING_DAYS_PER_YEAR
    first, last = frame.index[0], frame.index[-1]
    return {
        "n": int(n), "block_len": int(block_len), "n_resamples": int(n_resamples),
        "seed": int(seed), "alpha": float(alpha), "reason": None,
        "start": str(first.date()) if hasattr(first, "date") else None,
        "end": str(last.date()) if hasattr(last, "date") else None,
        "mean_diff_daily": mean_diff, "mean_diff_annualized": mean_diff * ann,
        "ci_low_daily": ci_lo, "ci_high_daily": ci_hi,
        "ci_low_annualized": ci_lo * ann, "ci_high_annualized": ci_hi * ann,
        "excludes_zero": bool(ci_lo > 0.0 or ci_hi < 0.0),
        "significant_underperformance": bool(ci_hi < 0.0),
        "significant_outperformance": bool(ci_lo > 0.0),
        "sharpe_a": sa, "sharpe_b": sb,
        "sharpe_diff": (sa - sb) if (sa is not None and sb is not None) else None,
        "sharpe_diff_ci_low": s_lo, "sharpe_diff_ci_high": s_hi,
    }
