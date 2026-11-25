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
  on the thinned set.
* **by-date blocks**: per origin date, the mean over symbols of
  ``d = |ln(model/actual)| - |ln(naive/actual)|`` (negative = model better).
  The sign test and t-statistics run over DATES, which removes (2). Over all
  dates (1) is still present, so the iid t-stat is overstated; a Newey-West
  t-stat (Bartlett kernel, lag ``h - 1`` in date-index order) and a
  non-overlapping-dates version (dates thinned to ``h`` business days apart)
  are given too. The non-overlapping-dates test is the conservative headline.
* **independent windows** ~= distinct origin dates / h (``approx``) and the
  greedy count of non-overlapping date windows (``greedy``; smaller when
  dates are clumped).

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
is NaN (with a reason) below ``MIN_DATES`` distinct dates.

Error ratio
-----------
``error_ratio = median |ln(model/actual)| / median |ln(naive/actual)|`` on the
same pairs (< 1 beats naive). NaN when naive's median is below 1e-12
(degenerate-std guard).

Assumptions (documented, conservative)
--------------------------------------
* Business days (``pd.offsets.BDay``) approximate NYSE sessions; holidays
  make a ``BDay(h)`` window slightly shorter than h sessions, so thinning
  is, if anything, slightly too permissive by a day around holidays.
* The Newey-West lag counts DATE-INDEX steps, not calendar sessions: dates
  with no forecasts are skipped, so the effective lag in sessions is >= h-1.
  Under gaps this under-corrects; the non-overlapping-dates test does not
  depend on it.
* Duplicates: the input frame must already be one row per (symbol, model,
  horizon, US/Eastern day) -- ``ForecastTracker.completed_rows_frame``
  collapses with ``_latest_row_per_day`` (last row by ``forecast_ts`` wins),
  the same dedup every skill reader uses.
* Pair filters match ``compute_skill_vs_naive``: every price finite and
  > 0, naive (price at forecast time) >= ``min_price``.

Minimums
--------
``MIN_DATES = 10`` distinct dates for any by-date statistic (sign test with
< 10 observations cannot reach p < 0.002 and its t-stat is unstable);
``MIN_THINNED_PAIRS = 10`` for the thinned win share / sign test. Below a
minimum the value is NaN and ``*_reason`` says why (CONSTRAINT #4).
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
    ``lag`` steps in the given order. NaN when degenerate."""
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
    out["error_ratio"] = med_m / med_n if med_n >= _DEGENERATE else _NAN
    out["error_ratio_reason"] = None if med_n >= _DEGENERATE else "naive median error ~0"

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
    else:
        thin["win_share"] = wins / nt
        p = _binomial_two_sided_p(wins, wins + losses)
        thin["sign_test_p"] = p if p is not None else _NAN
    out["thinned"] = thin

    # --- by-date blocks -------------------------------------------------
    per_date = pm.groupby("day", sort=True)["d"].mean()
    all_dates = _date_block(per_date, h, "all dates")
    all_dates["t_stat_newey_west"] = _NAN
    all_dates["newey_west_lag"] = h - 1
    if all_dates["reason"] is None:
        all_dates["t_stat_newey_west"] = _t_newey_west(list(per_date.to_numpy()), h - 1)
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
    if dn:
        hit = float((sf[dmask] == sa[dmask]).mean())
        up = float((sa[dmask] > 0).mean())
        direction.update({
            "hit_rate": hit, "always_up_hit_rate": up, "always_down_hit_rate": 1.0 - up,
        })
        if direction["n_dates"] >= MIN_DATES:
            direction["edge_vs_best_constant"] = hit - max(up, 1.0 - up)
            direction["reason"] = None
        else:
            direction["edge_vs_best_constant"] = _NAN
            direction["reason"] = f"only {direction['n_dates']} distinct dates (< {MIN_DATES})"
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
