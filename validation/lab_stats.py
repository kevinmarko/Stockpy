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
from typing import Any, Dict, Mapping, Optional, Sequence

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
    "HOLM_ALPHA",
    "holm_thresholds",
    "holm_step_down",
    "beats_lottery",
    "alpha_vs_control_bootstrap",
    "percentile_rank",
]

#: Fewer finite days than this is not enough to bootstrap honestly.
MIN_OBS: int = 60
#: The words a lab gate verdict is read on (lab_README rule 4 with the 2026-11-27
#: relative drawdown leg): ``scripts/lab_backtest.py::lab_gate_verdict`` and L9's
#: gate count both carry it.
LAB_GATE_BASIS: str = ("DSR, Sharpe and max drawdown (below 30%, or within 15 points of SPY's on the "
                       "same days); PBO not measurable")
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
    negative fraction (``-0.25`` is a 25% drawdown). ``None`` if empty.

    The running peak starts at the starting capital 1.0, so a loss on the very
    first day is a drawdown (audit w043, 2026-11-30: ``equity.cummax()`` alone
    read returns ``[-0.60, 0.0]`` as no drawdown). Same rule as
    ``validation/stress_scenarios.compute_max_drawdown`` and
    ``validation/paper_rules_replay._max_drawdown``.
    """
    x = _clean(returns)
    if x.empty:
        return None
    equity = (1.0 + x).cumprod()
    peak = equity.cummax().clip(lower=1.0)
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


# ---------------------------------------------------------------------------
# The lab's multiple-testing guard (lab_README.md, signed off 2026-11-25)
# ---------------------------------------------------------------------------
#
# Two parts, both required for adoption on top of each group's own rule:
#
# (A) Holm across the groups' backtest p-values, with m FIXED at the number
#     of groups that can adopt (8: L1 to L8). A group without a frozen read
#     counts as p = 1. Sort the m p-values from smallest to largest,
#     p(1) <= ... <= p(m); the group at rank i passes only if
#     p(j) <= alpha / (m - j + 1) for every j <= i (step-down: the first
#     failure stops every later rank). With m = 8 and alpha = 0.05 the
#     thresholds are 0.00625, 0.00714, 0.00833, 0.0100, 0.0125, 0.0167,
#     0.0250 and 0.0500. Holm bounds the chance of any false pass at alpha
#     whatever the dependence between groups (Holm 1979).
#
#     Why p = 1 placeholders are safe: a placeholder sorts last, so it never
#     takes a rank from a real read, and replacing it later with a real p can
#     only push other groups to later (looser) ranks or leave them where they
#     were. An earlier pass is never undone by a later read.
#
# (B) Beat the lottery: the group's treatment arm must have a higher
#     annualized mean e_t (net return minus lab/control/equal_weight's) than
#     the 90th percentile of L9's 20 random strategies over the same window.
#     An empirical bar, not a test.
#
# Both fail closed: a value that is missing or not finite never passes.

#: The family-wise error rate the guard holds (lab_README.md).
HOLM_ALPHA: float = 0.05


def _finite_number(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def holm_thresholds(m: int, alpha: float = HOLM_ALPHA) -> list:
    """Holm's per-rank thresholds alpha / (m - i + 1) for ranks i = 1..m."""
    if int(m) < 1:
        raise ValueError("m must be at least 1")
    if not 0.0 < float(alpha) < 1.0:
        raise ValueError("alpha must be in (0, 1)")
    m = int(m)
    return [float(alpha) / (m - i + 1) for i in range(1, m + 1)]


def holm_step_down(
    pvalues: Mapping[str, Optional[float]],
    groups: Sequence[str],
    *,
    alpha: float = HOLM_ALPHA,
) -> Dict[str, Any]:
    """Guard (A): Holm's step-down over a FIXED set of ``groups``.

    ``pvalues`` maps a group to its frozen backtest read's one-sided p
    (``p_better``). A group in ``groups`` with no entry, or with ``None`` or
    a non-finite value, is unread and counts as p = 1 (it never passes).
    m is ``len(groups)`` whatever the number of reads. A key that is not in
    ``groups``, a duplicate group, or a p outside [0, 1] raises
    ``ValueError``: silently dropping or clamping one would change every
    other group's threshold.

    Ties sort by group name, so the order is deterministic; equal p-values
    always get the same verdict (they pass or fail together).

    Returns ``{"m", "alpha", "thresholds", "groups": {group: {"p", "read",
    "rank", "threshold", "passes"}}, "order"}``.
    """
    names = [str(g) for g in groups]
    if not names:
        raise ValueError("groups must not be empty")
    if len(set(names)) != len(names):
        raise ValueError("groups must not repeat")
    unknown = sorted(str(k) for k in pvalues if str(k) not in set(names))
    if unknown:
        raise ValueError(f"p-values for groups outside the fixed family: {unknown}")
    m = len(names)
    thresholds = holm_thresholds(m, alpha)
    rows: Dict[str, Dict[str, Any]] = {}
    for g in names:
        raw = pvalues.get(g)
        if _finite_number(raw):
            p = float(raw)
            if not 0.0 <= p <= 1.0:
                raise ValueError(f"p-value for {g} is outside [0, 1]: {p}")
            rows[g] = {"p": p, "read": True}
        else:
            rows[g] = {"p": 1.0, "read": False}
    order = sorted(names, key=lambda g: (rows[g]["p"], g))
    still_passing = True
    for i, g in enumerate(order):
        thr = thresholds[i]
        row = rows[g]
        if still_passing and not (row["read"] and row["p"] <= thr):
            still_passing = False
        row.update({"rank": i + 1, "threshold": thr, "passes": bool(still_passing)})
    return {
        "m": m,
        "alpha": float(alpha),
        "thresholds": thresholds,
        "order": order,
        "groups": rows,
    }


def beats_lottery(group_e_t_mean_annualized: Optional[float],
                  lottery_p90: Optional[float]) -> Dict[str, Any]:
    """Guard (B): the group's annualized mean e_t is strictly higher than the
    L9 lottery's 90th percentile over the same window.

    Fails closed: if either number is missing or not finite, ``passes`` is
    ``False`` and ``reason`` says which (never a pass by default)."""
    e_ok = _finite_number(group_e_t_mean_annualized)
    b_ok = _finite_number(lottery_p90)
    if not (e_ok and b_ok):
        missing = []
        if not e_ok:
            missing.append("the group's annualized mean e_t")
        if not b_ok:
            missing.append("the lottery's 90th percentile for this window")
        return {
            "passes": False,
            "measurable": False,
            "e_t_mean_annualized": float(group_e_t_mean_annualized) if e_ok else None,
            "lottery_p90": float(lottery_p90) if b_ok else None,
            "reason": "unavailable: " + " and ".join(missing),
        }
    e, bar = float(group_e_t_mean_annualized), float(lottery_p90)
    return {
        "passes": bool(e > bar),
        "measurable": True,
        "e_t_mean_annualized": e,
        "lottery_p90": bar,
        "reason": None,
    }


# --- Wave-2 scoring amendments (lab_README.md, 2026-12-08, corrected the same day) ---------

def alpha_vs_control_bootstrap(
    treatment: pd.Series,
    control: pd.Series,
    *,
    block_len: int = DEFAULT_BLOCK_LEN,
    n_draws: int = DEFAULT_N_DRAWS,
    seed: int = DEFAULT_SEED,
) -> Dict[str, Any]:
    """One-sided moving-block bootstrap test of ``alpha > 0`` against a control.

    The primary metric of a risk-changing treatment (amendment (a), 2026-12-08):
    alpha is the intercept of an OLS fit of the treatment's net daily return on
    the control's, over their common finite days, annualized by 252. The test is
    rule 7's: 20-day moving blocks of the **paired** days, one-sided. Each
    resample refits beta and alpha together (the correction of 2026-12-08); beta
    is never held at its full-sample value, so the spread of alpha includes the
    uncertainty in beta. As in :func:`moving_block_bootstrap_mean` the resampled
    alphas are centered on the observed alpha and

        p_better = (1 + #{a*_b - a >= a}) / (1 + B)

    over the resamples whose control had a usable variance (``n_draws_used``).

    Honesty rules: fewer than ``MIN_OBS`` common finite days, or a control whose
    variance is degenerate, returns ``None`` statistics with a reason. The
    point estimate equals ``lab_price_books.beta_alpha`` on the same days.
    """
    block_len = max(1, int(block_len))
    n_draws = int(n_draws)
    frame = pd.concat([pd.Series(treatment, dtype=float).rename("t"),
                       pd.Series(control, dtype=float).rename("c")], axis=1, join="inner")
    frame = frame.replace([np.inf, -np.inf], np.nan).dropna()
    n = len(frame)
    out = _empty(n, block_len, n_draws, seed, "")
    out.update({"reason": None, "beta": None, "alpha_daily": None, "alpha_annualized": None,
                "n_draws_used": 0, "metric": "alpha_vs_control"})
    out.pop("mean_daily"), out.pop("mean_annualized")  # this metric's keys are alpha_*
    if n < MIN_OBS:
        out["reason"] = f"only {n} finite days (< {MIN_OBS})"
        return out
    if n_draws < 1:
        out["reason"] = "n_draws < 1"
        return out
    tv = frame["t"].to_numpy(dtype=float)
    cv = frame["c"].to_numpy(dtype=float)
    var_c = float(np.var(cv, ddof=0))
    if not math.isfinite(var_c) or var_c < _DEGENERATE_STD ** 2:
        out["reason"] = "the control's daily return has no variance, so beta is not defined"
        return out
    beta = float(np.mean((tv - tv.mean()) * (cv - cv.mean())) / var_c)
    alpha = float(tv.mean() - beta * cv.mean())
    block_len = min(block_len, n)
    n_blocks = int(math.ceil(n / block_len))
    offsets = np.arange(block_len)
    rng = np.random.default_rng(int(seed))
    alphas = np.empty(n_draws, dtype=float)
    done = 0
    while done < n_draws:
        m = min(_CHUNK, n_draws - done)
        starts = rng.integers(0, n - block_len + 1, size=(m, n_blocks))
        idx = (starts[:, :, None] + offsets[None, None, :]).reshape(m, -1)[:, :n]
        t, c = tv[idx], cv[idx]
        tm, cm = t.mean(axis=1), c.mean(axis=1)
        vc = ((c - cm[:, None]) ** 2).mean(axis=1)
        cov = ((t - tm[:, None]) * (c - cm[:, None])).mean(axis=1)
        with np.errstate(divide="ignore", invalid="ignore"):
            b = np.where(vc >= _DEGENERATE_STD ** 2, cov / vc, np.nan)
        alphas[done:done + m] = tm - b * cm
        done += m
    alphas = alphas[np.isfinite(alphas)]
    used = len(alphas)
    if used < 1:
        out["reason"] = "every resample's control had no variance"
        return out
    centered = alphas - alpha
    out.update({
        "beta": beta,
        "alpha_daily": alpha,
        "alpha_annualized": alpha * TRADING_DAYS_PER_YEAR,
        "n_draws_used": int(used),
        "p_better": (1.0 + float(np.sum(centered >= alpha))) / (1.0 + used),
        "p_worse": (1.0 + float(np.sum(centered <= alpha))) / (1.0 + used),
        "start": str(pd.Timestamp(frame.index[0]).date()) if isinstance(frame.index[0], (pd.Timestamp, np.datetime64)) else str(frame.index[0]),
        "end": str(pd.Timestamp(frame.index[-1]).date()) if isinstance(frame.index[-1], (pd.Timestamp, np.datetime64)) else str(frame.index[-1]),
    })
    lo, hi = (float(v) * TRADING_DAYS_PER_YEAR for v in np.percentile(alphas, [5.0, 95.0]))
    out["ci90_low_annualized"], out["ci90_high_annualized"] = lo, hi
    return out


def percentile_rank(value: Optional[float], sample: Sequence[Any]) -> Optional[float]:
    """Where ``value`` sits among ``sample``: the share of finite sample values
    strictly below it plus half the share equal to it, in [0, 1] (the mid-rank,
    so a value tied with every draw is 0.5, never 0 or 1). ``None`` when the
    value or the finite sample is missing. Non-finite sample values are left
    out, never counted."""
    if not _finite_number(value):
        return None
    good = [float(v) for v in sample if _finite_number(v)]
    if not good:
        return None
    v = float(value)
    below = sum(1 for x in good if x < v)
    equal = sum(1 for x in good if x == v)
    return (below + 0.5 * equal) / len(good)
