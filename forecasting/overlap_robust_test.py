"""
forecasting/overlap_robust_test.py
==================================
Overlap-robust t-tests for h-day forecast-loss differences: pure functions,
no DB, settings or network. ``har_t_test`` moved here (2026-12) from
``forecasting/forecast_skill_honest_n.py`` (which still re-exports it and whose
docstring holds the size table) so the naive forecast gate in
``forecasting/forecast_tracker.py`` can use it without an import cycle.
"""
from __future__ import annotations

import functools
import math
from typing import Dict, Optional, Sequence

import numpy as np

MIN_DATES = 10
# The EWC estimator needs n >= 4h so it has B = n // (2h) >= 2 cosine terms
# (t with 2 dof); below that it has too few low frequencies that are free of
# the MA(h-1) overlap.
HAC_MIN_DATES_PER_H = 4
# Trading days over which a loss difference is treated as dependent even when the
# outcomes do not overlap: volatility clusters for months, so at h = 10 the
# h-day overlap alone understates the dependence (a no-skill cell passed 19% of
# the time in simulation; scripts/naive_gate_null_check.py).
VOL_CLUSTER_DAYS = 60
_DEGENERATE = 1e-12
_NAN = float("nan")


@functools.lru_cache(maxsize=32)
def _cosine_basis(n: int, b: int) -> np.ndarray:
    """``cos(pi j (t - 1/2) / n)`` for ``j = 1..b``, ``t = 1..n`` (read-only:
    most symbols share ``n``, so one forecasting cycle reuses a few of these)."""
    t_idx = np.arange(1, n + 1, dtype=float)
    j = np.arange(1, b + 1, dtype=float)[:, None]
    basis = np.cos(np.pi * j * (t_idx[None, :] - 0.5) / n)
    basis.setflags(write=False)
    return basis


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
    proj = math.sqrt(2.0 / n) * (_cosine_basis(n, b) @ e)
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


def lower_loss_p_value(diffs: Sequence[float], horizon_days: int) -> Optional[float]:
    """One-sided p-value for "the model's mean loss is below naive's".

    ``diffs`` is ``loss(model) - loss(naive)`` per forecast day, IN DAY ORDER.
    Diebold-Mariano type test: :func:`har_t_test`'s ``t`` and ``dof``,
    ``p = StudentT(dof).cdf(t)`` (small when the model is better, near 1 when
    it is worse). The dependence length is ``max(horizon_days, VOL_CLUSTER_DAYS)``,
    so at least 240 daily pairs are needed. ``None`` when the test cannot be run (too few days, a
    non-finite value, or no variance, e.g. a model that always equals naive):
    unmeasured, never a made-up p-value. Never raises."""
    try:
        res = har_t_test(diffs, max(int(horizon_days), VOL_CLUSTER_DAYS))
        t, dof = float(res["t"]), res["dof"]
        if dof is None or not math.isfinite(t):
            return None
        from scipy.special import stdtr
        p = float(stdtr(int(dof), t))
    except Exception:  # noqa: BLE001 -- CONSTRAINT #6: an untestable cell is None
        return None
    return p if math.isfinite(p) else None
