"""
forecasting/forecast_band_aci.py
================================
Adaptive Conformal Inference (ACI; Gibbs & Candès, "Adaptive Conformal
Inference Under Distribution Shift", NeurIPS 2021) for the Monte Carlo
forecast band -- **report-only**.

Today the published band is widened by a split-conformal factor
(``forecast_tracker.compute_band_scale``, applied by
``ForecastTracker.mc_band_calibration_many``): the ``MC_NOMINAL_COVERAGE``
quantile of past standardized errors. Split-conformal assumes the errors are
exchangeable; under drift (a calm stretch followed by a selloff) it covers
the past, not the present. ACI keeps a running miscoverage level
``alpha_t`` and nudges it after every observed outcome:

    alpha_{t+1} = alpha_t + gamma * (alpha - err_t)

so a run of misses lowers ``alpha_t`` (wider band) and a run of hits raises
it. Gibbs & Candès show the long-run miss rate converges to ``alpha`` for
ANY error sequence (|mean(err) - alpha| <= max(alpha_1, 1 - alpha_1) + gamma
over T / (gamma T)), with no exchangeability assumption.

This module computes what that would have done on the ledger and how its
coverage compares with the raw and the published band. It changes NO
published forecast, band, ``band_scale`` or ledger row: it is a pure
function of rows the caller already read (``ForecastTracker.mc_band_rows_frame``),
called only by ``scripts/forecast_skill_report.py --aci``.

Per horizon, pooled across symbols, in forecast-day order:

* **Delayed feedback.** An h-day forecast made on day ``d`` is only scored
  at its due day ``d + BDay(h)``. On forecast day ``t`` the feedback set
  ``M(t)`` is every row whose due day is strictly before ``t`` and that an
  earlier day's update has not consumed. ``alpha_t = clip(alpha_prev +
  gamma * (alpha - mean(err_i, i in M(t))), ALPHA_FLOOR, ALPHA_CAP)``;
  ``alpha_t = alpha_prev`` when ``M(t)`` holds no scored row.
* **The error stream is measured against the ACI band**, as Gibbs & Candès
  define it: ``err_i = 1`` when row ``i``'s outcome fell outside the band
  ACI itself produced on row ``i``'s forecast day (not the raw or published
  band). That is what makes the update self-correcting: a too-narrow ACI
  band misses, ``alpha`` falls, the band widens. A row whose forecast day had
  no ACI band yet (warm-up) contributes no feedback.
* **Scale.** The band ACI produces on day ``t`` is the raw model band
  widened by ``s_t = quantile_{1 - alpha_t}(|e|) / z``, the ``|e|`` being the
  standardized errors (:func:`forecast_tracker.standardized_abs_band_error`,
  which undoes each row's recorded ``band_scale``) of the rows due strictly
  before ``t`` and made within ``window_days`` of it, ``z`` the Gaussian
  quantile of the band's nominal coverage. ``s_t`` is capped at
  ``MC_BAND_CALIBRATION_MAX_SCALE`` like the published factor but, unlike
  it, NOT floored at 1.0: ACI may narrow the band when hits dominate, which
  is the information this comparison exists to show. ``s_t`` is ``None``
  (no ACI band) until ``min_rows`` such rows exist.

Everything on day ``t`` reads only outcomes due before ``t``: no lookahead
(pinned by a perturbation test in ``tests/test_forecast_band_aci.py``).

Outputs per horizon: realized coverage of the raw band (recorded band
divided back to scale 1), the band as published (current split-conformal
factor) and the ACI band, all on the SAME rows (those with an ACI band),
plus ``n``, ``n_eff`` (:func:`forecast_tracker.count_non_overlapping_outcomes`
over their distinct forecast days) and the final ``alpha``. Below
``min_rows`` scored rows every measured value is ``None`` with a reason
(CONSTRAINT #4). Never raises on well-formed input (CONSTRAINT #6).
"""
from __future__ import annotations

import math
import statistics
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd

from forecasting.forecast_tracker import (
    MC_BAND_CALIBRATION_MAX_SCALE,
    MC_BAND_CALIBRATION_MIN_ROWS,
    MC_BAND_CALIBRATION_WINDOW_DAYS,
    MC_NOMINAL_COVERAGE,
    count_non_overlapping_outcomes,
    standardized_abs_band_error,
)

#: Gibbs & Candès step size. 0.005 moves alpha by at most 0.5 pp per update:
#: slow enough that ~200 feedback batches are needed to cross the whole
#: [floor, cap] range, fast enough to react within a quarter of daily data.
ACI_DEFAULT_GAMMA = 0.005
#: Target miscoverage: the 90% band (1 - MC_NOMINAL_COVERAGE).
ACI_DEFAULT_ALPHA = 0.10
#: alpha_t is clipped to [ALPHA_FLOOR, ALPHA_CAP]. The floor keeps the
#: (1 - alpha_t) quantile finite-sample meaningful (alpha_t <= 0 would ask
#: for an infinite band); the cap stops a hit streak from collapsing the band
#: below a median interval.
ACI_ALPHA_FLOOR = 0.001
ACI_ALPHA_CAP = 0.5

_PATH_COLUMNS = ["day", "alpha", "scale", "n_pool", "n_feedback"]


def _band_z(nominal_coverage: float) -> Optional[float]:
    try:
        z = statistics.NormalDist().inv_cdf(0.5 + float(nominal_coverage) / 2.0)
    except (ValueError, TypeError, statistics.StatisticsError):
        return None
    return z if math.isfinite(z) and z > 0 else None


def _prepare(rows: Any, horizon_days: int, z: float) -> pd.DataFrame:
    """Usable rows as ``fday, due, e, k_rec`` (sorted by forecast day, stable).
    ``rows`` is a DataFrame (or anything ``pd.DataFrame`` accepts) with
    ``forecast_day, actual, lower, upper`` and optional ``band_scale`` /
    ``due_day``. A row with an unparsable day or an unusable band is dropped."""
    df = rows if isinstance(rows, pd.DataFrame) else pd.DataFrame(list(rows or []))
    empty = pd.DataFrame({"fday": pd.Series(dtype="datetime64[ns]"),
                          "due": pd.Series(dtype="datetime64[ns]"),
                          "e": pd.Series(dtype=float), "k_rec": pd.Series(dtype=float)})
    if df is None or len(df) == 0 or not {"forecast_day", "actual", "lower", "upper"} <= set(df.columns):
        return empty
    scales = df["band_scale"] if "band_scale" in df.columns else pd.Series([None] * len(df), index=df.index)
    fday = pd.to_datetime(df["forecast_day"], errors="coerce")
    if getattr(fday.dt, "tz", None) is not None:
        fday = fday.dt.tz_localize(None)
    fday = fday.dt.normalize()
    if "due_day" in df.columns:
        due = pd.to_datetime(df["due_day"], errors="coerce")
        if getattr(due.dt, "tz", None) is not None:
            due = due.dt.tz_localize(None)
        due = due.dt.normalize()
    else:
        due = fday + pd.offsets.BDay(max(1, int(horizon_days)))
    e_vals, k_vals = [], []
    for a, lo, hi, k in zip(df["actual"], df["lower"], df["upper"], scales):
        k_clean = None if k is None or (isinstance(k, float) and math.isnan(k)) else k
        e_vals.append(standardized_abs_band_error((a, lo, hi, k_clean), z))
        try:
            k_vals.append(1.0 if k_clean is None else float(k_clean))
        except (TypeError, ValueError):
            k_vals.append(float("nan"))
    out = pd.DataFrame({"fday": fday.to_numpy(), "due": due.to_numpy(),
                        "e": pd.array(e_vals, dtype="Float64").to_numpy(dtype=float, na_value=np.nan),
                        "k_rec": np.asarray(k_vals, dtype=float)})
    ok = out["fday"].notna() & out["due"].notna() & np.isfinite(out["e"]) & np.isfinite(out["k_rec"])
    out = out[ok & (out["due"] > out["fday"])]
    return out.sort_values("fday", kind="mergesort").reset_index(drop=True)


def _run(prep: pd.DataFrame, z: float, alpha: float, gamma: float, window_days: Optional[int],
         min_rows: int, max_scale: float) -> "tuple[pd.DataFrame, np.ndarray]":
    """The ACI recursion. Returns ``(path, row_scale)``: one path row per
    distinct forecast day (``alpha`` and ``scale`` in force that day, pool
    and feedback sizes) and each prepared row's ACI scale (NaN = no band)."""
    n = len(prep)
    row_scale = np.full(n, np.nan)
    if n == 0:
        return pd.DataFrame(columns=_PATH_COLUMNS), row_scale
    fday = prep["fday"].to_numpy(dtype="datetime64[ns]")
    due = prep["due"].to_numpy(dtype="datetime64[ns]")
    e = prep["e"].to_numpy(dtype=float)
    by_due = np.argsort(due, kind="mergesort")
    due_sorted = due[by_due]
    e_by_due = e[by_due]
    fday_by_due = fday[by_due]
    days, day_start = np.unique(fday, return_index=True)
    day_end = np.append(day_start[1:], n)
    window = None if window_days is None else np.timedelta64(int(window_days), "D")
    alpha_t = float(alpha)
    consumed = 0  # rows of due_sorted already fed back
    path = []
    for t, i0, i1 in zip(days, day_start, day_end):
        k = int(np.searchsorted(due_sorted, t, side="left"))  # rows due strictly before t
        fb_scales = row_scale[by_due[consumed:k]]
        fb_e = e_by_due[consumed:k]
        scored = np.isfinite(fb_scales)
        n_fb = int(scored.sum())
        if n_fb:
            err = (fb_e[scored] > z * fb_scales[scored]).astype(float)
            alpha_t = min(ACI_ALPHA_CAP, max(ACI_ALPHA_FLOOR, alpha_t + gamma * (alpha - float(err.mean()))))
        consumed = k
        pool = e_by_due[:k]
        if window is not None:
            pool = pool[fday_by_due[:k] >= t - window]
        scale = np.nan
        if len(pool) >= int(min_rows):
            q = float(np.quantile(pool, 1.0 - alpha_t))  # linear, as compute_band_scale
            s = q / z
            if math.isfinite(s):
                scale = min(float(max_scale), s)
        row_scale[i0:i1] = scale
        path.append((pd.Timestamp(t), alpha_t, scale, int(len(pool)), n_fb))
    return pd.DataFrame(path, columns=_PATH_COLUMNS), row_scale


def aci_path(rows: Any, horizon_days: int, *, alpha: float = ACI_DEFAULT_ALPHA,
             gamma: float = ACI_DEFAULT_GAMMA,
             window_days: Optional[int] = MC_BAND_CALIBRATION_WINDOW_DAYS,
             min_rows: int = MC_BAND_CALIBRATION_MIN_ROWS,
             max_scale: float = MC_BAND_CALIBRATION_MAX_SCALE,
             band_nominal_coverage: float = MC_NOMINAL_COVERAGE) -> pd.DataFrame:
    """Per forecast day: ``day, alpha, scale, n_pool, n_feedback`` (``scale``
    NaN while fewer than ``min_rows`` outcomes had matured). Empty frame on
    no usable rows or invalid parameters. ``window_days=None`` pools every
    matured row. Never raises on well-formed input."""
    try:
        z = _band_z(band_nominal_coverage)
        if z is None or not (0.0 < float(alpha) < 1.0) or not float(gamma) >= 0.0:
            return pd.DataFrame(columns=_PATH_COLUMNS)
        prep = _prepare(rows, horizon_days, z)
        path, _ = _run(prep, z, float(alpha), float(gamma), window_days, min_rows, max_scale)
        return path
    except Exception:
        return pd.DataFrame(columns=_PATH_COLUMNS)


def _blank(h: int, alpha: float, gamma: float, reason: str, **counts: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "horizon_days": int(h), "target_alpha": float(alpha), "gamma": float(gamma),
        "n_rows": 0, "n": 0, "n_eff": 0,
        "coverage_raw": None, "coverage_published": None, "coverage_aci": None,
        "final_alpha": None, "final_aci_scale": None,
        "mean_aci_scale": None, "mean_published_scale": None, "reason": reason,
    }
    out.update(counts)
    return out


def aci_band_report(rows: Any, horizon_days: int, *, alpha: float = ACI_DEFAULT_ALPHA,
                    gamma: float = ACI_DEFAULT_GAMMA,
                    window_days: Optional[int] = MC_BAND_CALIBRATION_WINDOW_DAYS,
                    min_rows: int = MC_BAND_CALIBRATION_MIN_ROWS,
                    max_scale: float = MC_BAND_CALIBRATION_MAX_SCALE,
                    band_nominal_coverage: float = MC_NOMINAL_COVERAGE) -> Dict[str, Any]:
    """Coverage of the raw, published and ACI bands for one horizon.

    ``rows``: matured ``monte_carlo`` rows (any symbols) with
    ``forecast_day, actual, lower, upper`` and optional ``band_scale``
    (recorded factor, ``None`` -> 1.0) and ``due_day`` (default
    ``forecast_day + BDay(h)``). Coverage is over the rows that had an ACI
    band (``n``); ``n_rows`` counts every usable row. ``final_alpha`` /
    ``final_aci_scale`` are the values on the last forecast day.

    Fewer than ``min_rows`` scored rows -> every measured field ``None`` and
    ``reason`` says why. Never raises."""
    h = int(horizon_days)
    try:
        z = _band_z(band_nominal_coverage)
        if z is None or not (0.0 < float(alpha) < 1.0) or not float(gamma) >= 0.0:
            return _blank(h, alpha, gamma, "invalid_parameters")
        prep = _prepare(rows, h, z)
        n_rows = len(prep)
        if n_rows < int(min_rows):
            return _blank(h, alpha, gamma, f"insufficient_rows (n_rows={n_rows}, min={int(min_rows)})",
                          n_rows=n_rows)
        path, row_scale = _run(prep, z, float(alpha), float(gamma), window_days, min_rows, max_scale)
        scored = np.isfinite(row_scale)
        n = int(scored.sum())
        if n < int(min_rows):
            return _blank(h, alpha, gamma,
                          f"insufficient_aci_rows (n={n}, min={int(min_rows)}; the ACI band needs "
                          f"{int(min_rows)} matured outcomes before its first day)", n_rows=n_rows, n=n)
        e = prep["e"].to_numpy(dtype=float)[scored]
        k_rec = prep["k_rec"].to_numpy(dtype=float)[scored]
        s = row_scale[scored]
        days = prep["fday"][scored]
        last = path.iloc[-1]
        return {
            "horizon_days": h, "target_alpha": float(alpha), "gamma": float(gamma),
            "n_rows": n_rows, "n": n,
            "n_eff": int(count_non_overlapping_outcomes(days, h)),
            "coverage_raw": float(np.mean(e <= z)),
            "coverage_published": float(np.mean(e <= z * k_rec)),
            "coverage_aci": float(np.mean(e <= z * s)),
            "final_alpha": float(last["alpha"]),
            "final_aci_scale": float(last["scale"]) if math.isfinite(float(last["scale"])) else None,
            "mean_aci_scale": float(np.mean(s)),
            "mean_published_scale": float(np.mean(k_rec)),
            "reason": None,
        }
    except Exception as exc:  # CONSTRAINT #6: an honest blank, never a crash
        return _blank(h, alpha, gamma, f"error: {type(exc).__name__}")
