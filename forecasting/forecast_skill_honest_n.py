"""
forecasting/forecast_skill_honest_n.py
======================================
Honest-N statistics for the forecast-vs-naive skill report
(``scripts/forecast_skill_report.py``). Pure, read-only helpers: no DB
writes, no settings reads, no network. Never on the trading path.

Why this exists
---------------
``compute_skill_vs_naive`` scores one pair per (symbol, model, US/Eastern
day). Its ``n`` and sign test treat every pair as independent. They are not:

1. **Overlap in time.** Daily origins of an h-day forecast share h-1 of
   their h daily returns, so consecutive pairs of one symbol are almost the
   same outcome. A sign test on daily pairs overstates the evidence by
   roughly a factor of h.
2. **Correlation across symbols.** Every symbol scored on the same origin
   day sees the same market move. On a down-market day most models (which
   tend to forecast up) lose to naive together. N symbols on one day are
   much closer to one observation than to N.

So this module reports, beside the raw ``n``:

* **thinned** pairs: per (model, symbol), the earliest-first greedy subset
  of origin days at least ``h`` business days apart (``day + BDay(h)``, the
  same convention as ``count_non_overlapping_outcomes`` and the tracker's
  due date). Removes (1) but NOT (2): thinned pairs of different symbols on
  the same day stay correlated. Win share and the sign test are recomputed
  on the thinned set: ``win_share = wins / (wins + losses)`` with ties
  (model error == naive error, e.g. ``gated_blend`` falling back to naive)
  reported separately and left out of both the share and the sign test.
* **by-date blocks**: per origin date, the mean over symbols of
  ``d = |ln(model/actual)| - |ln(naive/actual)|`` (negative = model better),
  which removes (2). Over ALL dates (1) is still present: consecutive dates
  share h-1 days of outcome, so a plain sign test or iid t over all dates is
  NOT an independent-sample test. Those two are kept in JSON only under
  explicit names (``sign_test_p_overlapping``, ``t_stat_iid_overlapping``)
  and are never shown as a p-value column. The all-dates inference is the
  **HAR t-test** (``hac_t`` / ``hac_p``, see below). The non-overlapping-dates
  version (dates thinned to ``h`` business days apart, a plain sign test on
  genuinely non-overlapping outcomes) is the conservative headline.
* **independent windows** ~= distinct origin dates / h (``approx``) and the
  greedy count of non-overlapping date windows (``greedy``). The greedy
  count is always >= dates / h (each kept h-day window covers at most h
  distinct dates and the kept windows cover every date) and larger when the
  dates are spread out, so ``approx`` is the conservative of the two.

HAR t-test over all dates (overlap-robust)  [DM-type test (EWC fixed-b)]
-----------------------------------------------------------------------
This is a Diebold-Mariano-type test (a t-test on a loss differential) with a
fixed-b equal-weighted-cosine (EWC) long-run variance and a t reference, so
reports label it "DM-type test (EWC fixed-b)"; the code names stay ``har_*``/``hac_*``.
Under the null the per-date series is (at least) MA(h-1). A seeded null
simulation (overlapping h-sums of iid noise; reject rate at nominal 5%)
showed that the usual kernel estimators over-reject badly at the sample
sizes this report sees:

====================  ========  ========  =========  ==========
estimator              h=10,40   h=10,120  h=21,84    h=21,120
====================  ========  ========  =========  ==========
Bartlett lag h-1, z      27%       17%       28%        22%
Hansen-Hodrick h-1, z    26%       12%       27%        19%
Bartlett lag 2(h-1), z   32%       16%       33%        24%
EWC, B = n // (2h), t_B   7%        5%        6%         6%
====================  ========  ========  =========  ==========

(2,000-3,000 draws per cell, 2026-11-25; the EWC row is this module's
``har_t_test``, slightly liberal at the 4h minimum and near nominal above.)

So the long-run variance uses the equal-weighted cosine (EWC) estimator
(Mueller 2007; Lazarus, Lewis, Stock & Watson 2018):
``Omega = (1/B) sum_{j=1..B} (sqrt(2/n) sum_t cos(pi j (t - 1/2) / n) e_t)^2``
with ``B = n_dates // (2h)`` cosine terms, and the t-stat is referred to a
Student t with ``B`` degrees of freedom (exact under fixed-B asymptotics).
Only frequencies well below 1/h enter, so the MA(h-1) overlap is absorbed.
It needs ``n_dates >= 4h`` (so ``B >= 2``) and ``>= MIN_DATES``; below that
``hac_t``/``hac_p`` are NaN with a reason. The price is power: with B = 2
the 5% critical value is 4.30, which is the honest cost of ~4 independent
windows. Gaps in the date index shorten the dependence in index steps, so
gaps make the test conservative, not liberal.

Direction baseline
------------------
A model's direction hit rate is compared with the constant predictors
"always up" and "always down" on the SAME pairs (pairs where both the
model's predicted move and the realized move are non-zero, exactly the
``direction_n`` pairs of ``compute_skill_vs_naive``), never with a fixed 50%.
When 65% of windows went down, always-down hits 65% and a model must beat
that, not 50%. ``direction_edge = hit_rate - max(always_up, always_down)``.
The realized up-fraction is also given over all scored pairs with a non-zero
move. Direction hits are correlated across symbols on a day too, so the edge
is NaN (with a reason) unless the direction pairs span at least
``MIN_DATES`` greedy NON-OVERLAPPING origin dates (independent windows), not
merely ``MIN_DATES`` distinct (overlapping) dates.

Error ratio
-----------
``error_ratio = median |ln(model/actual)| / median |ln(naive/actual)|`` on the
same pairs (< 1 beats naive). NaN with a reason when naive's median is
below 1e-12 (degenerate-std guard) or the pairs span fewer than
``MIN_DATES`` distinct origin dates (a point estimate with no interval on a
handful of dates must not top a table sorted by it).

Assumptions (documented, conservative)
--------------------------------------
* Business days (``pd.offsets.BDay``) approximate NYSE sessions; holidays
  make a ``BDay(h)`` window slightly shorter than h sessions, so thinning
  is, if anything, slightly too permissive by a day around holidays.
* The HAR test orders dates by DATE INDEX, not calendar sessions: dates
  with no forecasts are skipped, which only shortens the dependence per
  index step (conservative).
* Duplicates: the input frame must already be one row per (symbol, model,
  horizon, US/Eastern day) -- ``ForecastTracker.completed_rows_frame``
  collapses with ``_latest_row_per_day`` (last row by ``forecast_ts`` wins),
  the same dedup every skill reader uses.
* Pair filters match ``compute_skill_vs_naive``: every price finite and
  > 0, naive (price at forecast time) >= ``min_price``.

Minimums
--------
``MIN_DATES = 10`` distinct dates for any by-date statistic (sign test with
< 10 observations cannot reach p < 0.002 and its t-stat is unstable) and for
the error ratio; additionally ``n_dates >= HAC_MIN_DATES_PER_H * h`` (4h) for
the HAR t-test; ``MIN_DATES`` greedy non-overlapping dates for the direction
edge; ``MIN_THINNED_PAIRS = 10`` for the thinned win share / sign test. Below
a minimum the value is NaN and ``*_reason`` says why (CONSTRAINT #4).
"""
from __future__ import annotations

import math
import statistics
from typing import Dict, Iterable, List, Optional, Sequence

import numpy as np
import pandas as pd

from forecasting.forecast_tracker import (
    MODEL_GATED_BLEND,
    MODEL_NAIVE,
    _binomial_two_sided_p,
    _restrict_to_common_days,
    compute_skill_vs_naive,
    count_non_overlapping_outcomes,
)

MIN_DATES = 10
MIN_THINNED_PAIRS = 10
# HAR t-test needs n_dates >= 4h so the EWC estimator has B = n // (2h) >= 2
# cosine terms (t with 2 dof); below that it has too few low frequencies
# that are free of the MA(h-1) overlap. See the module docstring table.
HAC_MIN_DATES_PER_H = 4
_DEGENERATE = 1e-12
_NAN = float("nan")
# Relative tolerance for "gated_blend published exactly the naive price".
_EQUAL_RTOL = 1e-9


def greedy_non_overlapping_days(days: Iterable, horizon_days: int) -> List[pd.Timestamp]:
    """The earliest-first greedy subset of ``days`` whose ``horizon_days``
    windows do not overlap: a day is kept when it is on or after the last
    kept day + ``BDay(h)``. Same rule as ``count_non_overlapping_outcomes``
    (``len`` of the result equals it), but returns the kept days. Duplicates
    and unparsable values are dropped; ``h < 1`` is treated as 1."""
    idx = pd.DatetimeIndex(pd.to_datetime(pd.Series(list(days), dtype=object), errors="coerce")).dropna()
    if len(idx) == 0:
        return []
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    idx = idx.normalize().unique().sort_values()
    h = max(1, int(horizon_days))
    due = idx + pd.offsets.BDay(h)
    kept: List[pd.Timestamp] = []
    i, n = 0, len(idx)
    while i < n:
        kept.append(idx[i])
        i = int(idx.searchsorted(due[i], side="left"))
    return kept


def build_pairs_frame(df: Optional[pd.DataFrame], min_price: float = 1.0) -> pd.DataFrame:
    """Join every non-naive row of ``df`` (one horizon, collapsed per day)
    to the naive row of the same (symbol, day). Columns: ``model_name,
    symbol, day, f, a, p0, a0, em, en, d`` with ``em``/``en`` the model's /
    naive's ``|ln(price/actual)|`` and ``d = em - en``. Rows failing the
    ``compute_skill_vs_naive`` filters are dropped. Empty frame on no data."""
    cols = ["model_name", "symbol", "day", "f", "a", "p0", "a0", "em", "en", "d"]
    if df is None or df.empty:
        return pd.DataFrame(columns=cols)
    naive = df[df["model_name"] == MODEL_NAIVE][["symbol", "day", "forecast_price", "actual_price"]]
    naive = naive.rename(columns={"forecast_price": "p0", "actual_price": "a0"})
    models = df[df["model_name"] != MODEL_NAIVE][["model_name", "symbol", "day", "forecast_price", "actual_price"]]
    models = models.rename(columns={"forecast_price": "f", "actual_price": "a"})
    m = models.merge(naive, on=["symbol", "day"], how="inner")
    if m.empty:
        return pd.DataFrame(columns=cols)
    for c in ("f", "a", "p0", "a0"):
        m[c] = pd.to_numeric(m[c], errors="coerce")
    vals = m[["f", "a", "p0", "a0"]].to_numpy(dtype=float)
    ok = np.isfinite(vals).all(axis=1) & (vals > 0).all(axis=1) & (m["p0"].to_numpy() >= float(min_price))
    m = m[ok].copy()
    if m.empty:
        return pd.DataFrame(columns=cols)
    m["em"] = np.abs(np.log(m["f"] / m["a"]))
    m["en"] = np.abs(np.log(m["p0"] / m["a0"]))
    m["d"] = m["em"] - m["en"]
    m["day"] = m["day"].astype(str)
    return m[cols].reset_index(drop=True)


def _thin_pairs(pm: pd.DataFrame, horizon_days: int) -> pd.DataFrame:
    """Per symbol, keep only the greedy non-overlapping origin days."""
    keep_parts = []
    for _sym, grp in pm.groupby("symbol", sort=True):
        kept = {d.strftime("%Y-%m-%d") for d in greedy_non_overlapping_days(grp["day"], horizon_days)}
        keep_parts.append(grp[grp["day"].isin(kept)])
    return pd.concat(keep_parts) if keep_parts else pm.iloc[0:0]


def _t_iid(x: Sequence[float]) -> float:
    n = len(x)
    if n < 2:
        return _NAN
    sd = statistics.stdev(x)
    if not math.isfinite(sd) or sd < _DEGENERATE:
        return _NAN
    return statistics.fmean(x) / (sd / math.sqrt(n))


def _t_newey_west(x: Sequence[float], lag: int) -> float:
    """t-stat of the mean with a Bartlett-kernel Newey-West variance,
    ``lag`` steps in the given order. NaN when degenerate.

    Kept for reference only: it over-rejects badly on overlapping h-day
    outcomes at these sample sizes (module docstring table) and is NOT used
    for any reported p-value. Use :func:`har_t_test`."""
    n = len(x)
    if n < 2:
        return _NAN
    mu = statistics.fmean(x)
    e = [v - mu for v in x]
    lag = max(0, min(int(lag), n - 1))
    var = sum(v * v for v in e) / n
    for k in range(1, lag + 1):
        gk = sum(e[t] * e[t - k] for t in range(k, n)) / n
        var += 2.0 * (1.0 - k / (lag + 1.0)) * gk
    if not math.isfinite(var) or var < _DEGENERATE:
        return _NAN
    return mu / math.sqrt(var / n)


def har_t_test(x: Sequence[float], horizon_days: int) -> Dict[str, object]:
    """DM-type test (EWC fixed-b): overlap-robust t-test of ``mean(x) == 0`` for a series whose
    consecutive values share ``h - 1`` days of outcome (MA(h-1) under the
    null): equal-weighted cosine (EWC) long-run variance with
    ``B = n // (2h)`` terms, t referred to Student t with ``B`` dof.

    Returns ``{"t", "p", "dof", "method", "reason"}``; ``t``/``p`` are NaN
    with a reason when ``n < max(MIN_DATES, 4h)`` or the variance is
    degenerate. Never raises."""
    h = max(1, int(horizon_days))
    vals = np.asarray([float(v) for v in x], dtype=float)
    n = int(vals.size)
    out: Dict[str, object] = {"t": _NAN, "p": _NAN, "dof": None,
                              "method": "EWC (equal-weighted cosine), t_B", "reason": None}
    need = max(MIN_DATES, HAC_MIN_DATES_PER_H * h)
    if n < need or not np.isfinite(vals).all():
        out["reason"] = (f"only {n} dates (< {need} = max({MIN_DATES}, {HAC_MIN_DATES_PER_H}h)); "
                         "too few for an overlap-robust test")
        return out
    b = n // (2 * h)
    e = vals - vals.mean()
    t_idx = np.arange(1, n + 1, dtype=float)
    j = np.arange(1, b + 1, dtype=float)[:, None]
    proj = math.sqrt(2.0 / n) * (np.cos(np.pi * j * (t_idx[None, :] - 0.5) / n) @ e)
    omega = float(np.mean(proj ** 2))
    if not math.isfinite(omega) or omega < _DEGENERATE:
        out["reason"] = "degenerate long-run variance (~0)"
        return out
    t = float(vals.mean() / math.sqrt(omega / n))
    out["t"], out["dof"] = t, int(b)
    try:
        from scipy.stats import t as student_t
        out["p"] = float(2.0 * student_t.sf(abs(t), b))
    except Exception as exc:  # pragma: no cover - scipy is a hard dependency
        out["reason"] = f"p-value unavailable: {type(exc).__name__}"
    return out


def _date_block(series: pd.Series, horizon_days: int, label: str) -> Dict[str, object]:
    """Sign test / t-stats over a per-date mean-difference series."""
    vals = [float(v) for v in series.to_numpy()]
    n = len(vals)
    better = sum(1 for v in vals if v < 0)
    worse = sum(1 for v in vals if v > 0)
    out: Dict[str, object] = {
        "n_dates": n, "model_better_dates": better, "model_worse_dates": worse,
        "mean_diff": _NAN, "sign_test_p": _NAN, "t_stat": _NAN, "reason": None,
    }
    if n < MIN_DATES:
        out["reason"] = f"{label}: only {n} dates (< {MIN_DATES})"
        return out
    out["mean_diff"] = statistics.fmean(vals)
    p = _binomial_two_sided_p(better, better + worse)
    out["sign_test_p"] = p if p is not None else _NAN
    out["t_stat"] = _t_iid(vals)
    return out


def honest_model_stats(pm: pd.DataFrame, horizon_days: int) -> Dict[str, object]:
    """Honest-N statistics for ONE model's pairs (a slice of
    :func:`build_pairs_frame`). See the module docstring for definitions."""
    h = max(1, int(horizon_days))
    n = int(len(pm))
    dates = sorted(set(pm["day"]))
    out: Dict[str, object] = {
        "n": n,
        "n_symbols": int(pm["symbol"].nunique()),
        "n_dates": len(dates),
        "independent_windows_approx": len(dates) / h,
        "independent_windows_greedy": count_non_overlapping_outcomes(dates, h),
    }
    # --- relative error ratio -------------------------------------------
    med_m = float(pm["em"].median())
    med_n = float(pm["en"].median())
    out["median_abs_log_error"] = med_m
    out["naive_median_abs_log_error"] = med_n
    out["error_ratio"] = _NAN
    if len(dates) < MIN_DATES:
        out["error_ratio_reason"] = f"only {len(dates)} distinct dates (< {MIN_DATES})"
    elif not med_n >= _DEGENERATE:
        out["error_ratio_reason"] = "naive median error ~0"
    else:
        out["error_ratio"] = med_m / med_n
        out["error_ratio_reason"] = None

    # --- thinned (non-overlapping per symbol) -----------------------------
    th = _thin_pairs(pm, h)
    wins = int((th["d"] < 0).sum())
    losses = int((th["d"] > 0).sum())
    nt = int(len(th))
    thin: Dict[str, object] = {
        "n": nt, "n_dates": int(th["day"].nunique()) if nt else 0,
        "wins": wins, "losses": losses, "ties": nt - wins - losses,
        "win_share": _NAN, "sign_test_p": _NAN, "reason": None,
    }
    if nt < MIN_THINNED_PAIRS:
        thin["reason"] = f"only {nt} non-overlapping pairs (< {MIN_THINNED_PAIRS})"
    elif wins + losses == 0:
        thin["reason"] = f"all {nt} non-overlapping pairs are ties (model error == naive error)"
    else:
        # Ties (model == naive, e.g. gated_blend fallback) are neither a win
        # nor a loss: excluded here and from the sign test, shown as "ties".
        thin["win_share"] = wins / (wins + losses)
        p = _binomial_two_sided_p(wins, wins + losses)
        thin["sign_test_p"] = p if p is not None else _NAN
    out["thinned"] = thin

    # --- by-date blocks -------------------------------------------------
    per_date = pm.groupby("day", sort=True)["d"].mean()
    all_dates = _date_block(per_date, h, "all dates")
    # Over ALL dates consecutive values overlap (h-1 shared days), so the
    # plain sign test / iid t are not independent-sample tests: renamed so
    # nothing reads them as one. The HAR test is the all-dates inference.
    all_dates["sign_test_p_overlapping"] = all_dates.pop("sign_test_p")
    all_dates["t_stat_iid_overlapping"] = all_dates.pop("t_stat")
    har = har_t_test(list(per_date.to_numpy()), h)
    all_dates["hac_t"] = har["t"]
    all_dates["hac_p"] = har["p"]
    all_dates["hac_dof"] = har["dof"]
    all_dates["hac_method"] = har["method"]
    all_dates["hac_reason"] = har["reason"]
    out["by_date"] = all_dates
    kept = {d.strftime("%Y-%m-%d") for d in greedy_non_overlapping_days(per_date.index, h)}
    out["by_date_non_overlapping"] = _date_block(
        per_date[per_date.index.isin(kept)], h, "non-overlapping dates",
    )

    # --- direction baseline ---------------------------------------------
    sf = (pm["f"] > pm["p0"]).astype(int) - (pm["f"] < pm["p0"]).astype(int)
    sa = (pm["a"] > pm["p0"]).astype(int) - (pm["a"] < pm["p0"]).astype(int)
    moved = sa != 0
    direction: Dict[str, object] = {
        "realized_n": int(moved.sum()),
        "realized_up_fraction": float((sa[moved] > 0).mean()) if moved.any() else _NAN,
    }
    dmask = (sf != 0) & moved
    dn = int(dmask.sum())
    direction["n"] = dn
    direction["n_dates"] = int(pm.loc[dmask, "day"].nunique()) if dn else 0
    direction["n_dates_non_overlapping"] = (
        count_non_overlapping_outcomes(sorted(set(pm.loc[dmask, "day"])), h) if dn else 0
    )
    if dn:
        hit = float((sf[dmask] == sa[dmask]).mean())
        up = float((sa[dmask] > 0).mean())
        direction.update({
            "hit_rate": hit, "always_up_hit_rate": up, "always_down_hit_rate": 1.0 - up,
        })
        # Gate on independent windows: overlapping daily origins of an h-day
        # forecast are near-copies of one direction outcome.
        if direction["n_dates_non_overlapping"] >= MIN_DATES:
            direction["edge_vs_best_constant"] = hit - max(up, 1.0 - up)
            direction["reason"] = None
        else:
            direction["edge_vs_best_constant"] = _NAN
            direction["reason"] = (
                f"only {direction['n_dates_non_overlapping']} non-overlapping dates "
                f"({direction['n_dates']} distinct) (< {MIN_DATES})"
            )
    else:
        direction.update({
            "hit_rate": _NAN, "always_up_hit_rate": _NAN, "always_down_hit_rate": _NAN,
            "edge_vs_best_constant": _NAN, "reason": "no pairs with a non-zero predicted and realized move",
        })
    out["direction"] = direction
    return out


def gated_fallback_stats(df: Optional[pd.DataFrame]) -> Dict[str, object]:
    """How often the gated blend WAS naive, on completed rows: the
    ``gate_fallback`` flag share (over rows where it is recorded) and the
    share whose published price equals naive's for the same (symbol, day)
    within a relative 1e-9."""
    out: Dict[str, object] = {
        "n": 0, "flag_n": 0, "fallback_flag_share": _NAN,
        "equal_naive_n": 0, "equal_to_naive_share": _NAN, "reason": None,
    }
    if df is None or df.empty:
        out["reason"] = "no completed rows"
        return out
    g = df[df["model_name"] == MODEL_GATED_BLEND]
    out["n"] = int(len(g))
    if g.empty:
        out["reason"] = "no completed gated_blend rows in window"
        return out
    if "gate_fallback" in g.columns:
        flags = pd.to_numeric(g["gate_fallback"], errors="coerce").dropna()
        out["flag_n"] = int(len(flags))
        if len(flags):
            out["fallback_flag_share"] = float((flags == 1).mean())
    naive = df[df["model_name"] == MODEL_NAIVE][["symbol", "day", "forecast_price"]].rename(
        columns={"forecast_price": "p0"})
    j = g.merge(naive, on=["symbol", "day"], how="inner")
    j = j[pd.to_numeric(j["p0"], errors="coerce") > 0]
    out["equal_naive_n"] = int(len(j))
    if len(j):
        rel = (pd.to_numeric(j["forecast_price"], errors="coerce") / j["p0"] - 1.0).abs()
        out["equal_to_naive_share"] = float((rel <= _EQUAL_RTOL).mean())
    return out


def honest_n_report(
    df: Optional[pd.DataFrame],
    horizon_days: int,
    matched_models: Optional[Sequence[str]] = None,
    min_price: float = 1.0,
) -> Dict[str, object]:
    """Honest-N block for one horizon.

    ``df`` is ``ForecastTracker.completed_rows_frame(...)["frame"]``.
    ``matched_models`` is the compared set of the matched table
    (``matched_skill_vs_naive(...)["models_compared"]``); the ``matched``
    statistics are computed only on the (symbol, day) pairs where all of them
    and naive matured, the ``own`` statistics on each model's own pairs.
    ``thinned_table`` is ``compute_skill_vs_naive`` on the per-symbol
    non-overlapping MATCHED pairs (for ``--non-overlapping``).
    Never raises on a well-formed frame; empty blocks carry a ``reason``.
    """
    h = int(horizon_days)
    res: Dict[str, object] = {
        "horizon_days": h, "min_dates": MIN_DATES, "min_thinned_pairs": MIN_THINNED_PAIRS,
        "hac_min_dates": max(MIN_DATES, HAC_MIN_DATES_PER_H * h),
        "own": {}, "matched": {}, "thinned_table": {},
        "gated_blend_fallback": gated_fallback_stats(df), "reason": None,
    }
    if df is None or df.empty:
        res["reason"] = "no completed forecasts in window"
        return res
    own = build_pairs_frame(df, min_price=min_price)
    res["own"] = {str(m): honest_model_stats(g, h) for m, g in own.groupby("model_name", sort=True)}
    if matched_models:
        done = _restrict_to_common_days(df, set(matched_models) | {MODEL_NAIVE})
        mp = build_pairs_frame(done, min_price=min_price)
        res["matched"] = {str(m): honest_model_stats(g, h) for m, g in mp.groupby("model_name", sort=True)}
        if not mp.empty:
            parts = [_thin_pairs(g, h) for _m, g in mp.groupby("model_name", sort=True)]
            th = pd.concat(parts)
            res["thinned_table"] = compute_skill_vs_naive(
                list(zip(th["model_name"], th["f"], th["a"], th["p0"], th["a0"], th["day"], strict=True)),
                min_price=min_price, horizon_days=h,
            )
    if not res["own"]:
        res["reason"] = "no scorable model/naive pairs"
    return res
