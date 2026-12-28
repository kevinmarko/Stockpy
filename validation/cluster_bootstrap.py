"""Session-clustered bootstrap of closed-trade statistics (DIAGNOSTIC ONLY).

Pure numpy helper behind the ``independence`` block of
``scripts/feature_freeze_status.py``. It has **no production caller**: nothing
in sizing, signals or execution reads it, and it never changes a position size.
Production Kelly stays ``sizing/kelly.py::aggregate_kelly_lower_bound``.

Why it exists: trades entered in the same session share one market day, one
regime read and one scoring pass, so their outcomes move together. Treating 33
such trades as 33 independent draws overstates what the sample knows. The
cluster bootstrap resamples whole entry sessions instead of single trades and
reports the mean's interval both ways. The *design effect* (how much clustering
inflates the variance of the mean) and the effective number of independent
trades ``n / design_effect`` are reported separately, see below.

Statistics (all deterministic for a given ``seed``):

* mean trade return with two 95% percentile intervals -- trades resampled iid,
  and whole clusters (sessions) resampled with replacement (the resampled mean
  is total return / total trades over the drawn sessions);
* the fractional-Kelly 5th/50th percentiles under the same two schemes. Each
  resample's ``(p, b)`` follows ``sizing.kelly.bootstrap_kelly_confidence``'s
  conventions exactly (breakeven counts in n but is not a loss sample; wins and
  no loss score Kelly's no-loss limit ``min(cap, fraction * p)``; any other
  undefined payoff ratio scores 0.0) and the size itself comes from
  ``sizing.kelly.fractional_kelly``. With one trade per cluster, the same seed
  and B, the iid Kelly percentiles equal ``bootstrap_kelly_confidence``'s.

* the design effect, analytic: ``1 + (m~ - 1) * ICC`` with ``m~ = sum(m_g^2) / n``
  (exact for the variance of the pooled mean under equal within-session
  correlation, unequal session sizes included) and ``ICC`` the one-way ANOVA
  estimator ``(MSB - MSW) / (MSB + (n0 - 1) * MSW)``, ``n0 = (n - sum(m_g^2)/n) / (G - 1)``.
  Its 95% interval comes from the F distribution of ``MSB / MSW`` with
  ``(G - 1, n - G)`` degrees of freedom (Searle's interval for the ICC, mapped
  through the same formula). It assumes roughly normal returns; in a simulation
  with normal returns (n=33, G=10..20, ICC 0 and 0.3) it covered the true design
  effect 94-97% of the time, while a percentile cluster bootstrap of the same
  estimator covered only 82-88%. The earlier point estimate (ratio of the two
  bootstrap variances) was dropped: for iid returns with n=33 its 5th-95th
  percentile spanned roughly 0.4-1.7 at G=10 (review simulation: effective n
  above n in 57-65% of runs at G=6..15), too noisy to report as a number.
* ``effective_n = n / max(design_effect, 1)``: never above n (a design effect
  below 1 means no detectable clustering, not more information than n trades).

Honesty rules (CONSTRAINT #4): fewer than 2 clusters gives no cluster interval
(``None`` + reason), fewer than ``SMALL_G`` clusters adds a note that the cluster
bootstrap is itself unreliable and gives **no** design effect or effective n
(``None`` + reason "too few sessions to estimate": with a handful of sessions the
estimate is noise), and an undefined statistic is ``None``, never 0.0. Every
result also carries ``effective_n_caveat``: clustering is by entry session only,
so trades whose multi-day holds overlap other sessions' holds share later market
moves this ignores, and the effective n is an upper bound.
"""
from __future__ import annotations

import math
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

__all__ = ["cluster_bootstrap_stats", "design_effect_anova", "DEFAULT_BOOTSTRAPS", "DEFAULT_SEED",
           "SMALL_G", "EFFECTIVE_N_CAVEAT", "DESIGN_EFFECT_METHOD"]

DEFAULT_BOOTSTRAPS: int = 10_000
#: Same seed as sizing.kelly.bootstrap_kelly_confidence, so the iid Kelly
#: percentiles are comparable with the production estimator.
DEFAULT_SEED: int = 42
#: Fewer clusters than this: the cluster bootstrap's own variance estimate is
#: noisy and biased low (few-cluster problem), so the result carries a note, and
#: the design effect / effective n are not estimated at all (None + reason).
SMALL_G: int = 10
#: Always reported: what the session clustering leaves out.
EFFECTIVE_N_CAVEAT: str = (
    "clustering is by entry session only: trades held over several days overlap other "
    "sessions' holds and share their later market moves, which this ignores, so the "
    "effective n is an upper bound")
DESIGN_EFFECT_METHOD: str = (
    "1 + (m~ - 1) * ICC, m~ = sum(trades per session^2) / n, ICC one-way ANOVA estimator; "
    "95% interval from the F(G-1, n-G) distribution of MSB/MSW (assumes roughly normal returns); "
    "effective n = n / max(design effect, 1), never above n")
_CHUNK: int = 1_000
_DEGENERATE: float = 1e-12


def _resample_aggregates(agg: np.ndarray, rng: np.random.Generator, n_bootstraps: int) -> np.ndarray:
    """Sum the per-cluster aggregate rows over ``n_bootstraps`` draws of G clusters.

    ``agg`` is (G, k). Returns (n_bootstraps, k). Drawn in chunks; the stream
    equals ``n_bootstraps`` sequential ``rng.choice(G, size=G)`` calls.
    """
    g = agg.shape[0]
    out = np.empty((n_bootstraps, agg.shape[1]), dtype=float)
    done = 0
    while done < n_bootstraps:
        m = min(_CHUNK, n_bootstraps - done)
        idx = rng.integers(0, g, size=(m, g))
        out[done:done + m] = agg[idx].sum(axis=1)
        done += m
    return out


def _kelly_from_sums(sums: np.ndarray, fraction: float, cap: float) -> np.ndarray:
    """Fractional Kelly per resample, from summed [n, n_win, sum_win, n_loss, sum_loss].

    Same conventions as ``sizing.kelly._resample_kelly``: no win -> 0; wins and no
    loss (or a rounding-size one) -> Kelly's no-loss limit; anything else undefined
    -> 0. ``_kelly_block`` calls it only when the whole record holds a loss.
    """
    from sizing.kelly import fractional_kelly

    n, n_win, s_win, n_loss, s_loss = (sums[:, i] for i in range(5))
    p = n_win / n
    with np.errstate(divide="ignore", invalid="ignore"):
        avg_loss = np.abs(s_loss / n_loss)
        avg_win = np.where(n_win > 0, s_win / np.where(n_win > 0, n_win, 1.0), 0.0)
        b = avg_win / avg_loss
    undefined = (n_loss == 0) | ~(avg_loss >= _DEGENERATE) | ~np.isfinite(b)
    out = np.zeros(len(sums), dtype=float)
    no_loss = (n_win > 0) & ((n_loss == 0) | (avg_loss < _DEGENERATE))
    if math.isfinite(fraction) and math.isfinite(cap):
        out[no_loss] = np.maximum(0.0, np.minimum(cap, fraction * p[no_loss]))
    # b < 1e-12 is fractional_kelly's own 0.0 branch; skip the call (it logs a
    # warning per call) and evaluate fractional_kelly once per distinct (p, b).
    live = ~undefined & (b >= _DEGENERATE)
    if live.any():
        pairs = np.column_stack([p[live], b[live]])
        uniq, inv = np.unique(pairs, axis=0, return_inverse=True)
        vals = np.array([fractional_kelly(float(pp), float(bb), fraction=fraction, cap=cap)
                         for pp, bb in uniq], dtype=float)
        vals = np.where(np.isnan(vals), 0.0, vals)
        out[live] = vals[np.asarray(inv).reshape(-1)]
    return out


def _interval(x: np.ndarray, lo: float = 2.5, hi: float = 97.5) -> Dict[str, float]:
    return {"low": float(np.percentile(x, lo)), "high": float(np.percentile(x, hi))}


def design_effect_anova(x: np.ndarray, labels: Sequence[Any], *, level: float = 0.95) -> Dict[str, Any]:
    """Analytic design effect of the pooled mean, its F-based interval and the effective n.

    ``x`` are the trade returns, ``labels`` their cluster labels (same length,
    already cleaned). Never raises; an undefined value is ``None`` with
    ``reason`` set. Does **not** apply the ``SMALL_G`` gate (the caller does).
    """
    out: Dict[str, Any] = {"icc": None, "icc_ci": None, "design_effect": None,
                           "design_effect_ci": None, "effective_n": None,
                           "effective_n_ci": None, "mean_cluster_size_weighted": None,
                           "reason": None}
    x = np.asarray(x, dtype=float)
    n = len(x)
    if n < 2 or len(labels) != n:
        out["reason"] = f"n={n} < 2 trades"
        return out
    codes: Dict[Any, int] = {}
    inv = np.array([codes.setdefault(lab, len(codes)) for lab in labels], dtype=int)
    m = np.bincount(inv).astype(float)
    g = len(m)
    if g < 2:
        out["reason"] = f"{g} cluster(s): needs at least 2"
        return out
    s1 = np.bincount(inv, weights=x)
    s2 = np.bincount(inv, weights=x * x)
    m_tilde = float((m * m).sum() / n)
    out["mean_cluster_size_weighted"] = m_tilde

    def _eff_n(deff: float) -> float:
        return float(n / max(deff, 1.0))

    if g == n:  # every cluster a single trade: m~ = 1, so the design effect is exactly 1
        out.update(design_effect=1.0, design_effect_ci={"low": 1.0, "high": 1.0},
                   effective_n=float(n), effective_n_ci={"low": float(n), "high": float(n)})
        out["reason"] = "every session has one trade: design effect is 1 by construction (ICC not identifiable)"
        return out
    ssw = float((s2 - s1 * s1 / m).sum())
    ssb = float((s1 * s1 / m).sum() - s1.sum() ** 2 / n)
    msb = max(ssb, 0.0) / (g - 1)
    msw = max(ssw, 0.0) / (n - g)
    if not (msw >= _DEGENERATE):
        out["reason"] = "within-session variance degenerate (trades in each session have equal returns)"
        return out
    n0 = (n - m_tilde) / (g - 1)
    icc = (msb - msw) / (msb + (n0 - 1.0) * msw)
    deff = 1.0 + (m_tilde - 1.0) * icc
    out.update(icc=float(icc), design_effect=float(deff), effective_n=_eff_n(deff))
    try:
        from scipy import stats

        f_obs = msb / msw
        alpha = 1.0 - level
        f_lo = f_obs / float(stats.f.ppf(1.0 - alpha / 2.0, g - 1, n - g))
        f_hi = f_obs / float(stats.f.ppf(alpha / 2.0, g - 1, n - g))
        icc_lo = (f_lo - 1.0) / (f_lo + n0 - 1.0)
        icc_hi = (f_hi - 1.0) / (f_hi + n0 - 1.0)
        d_lo, d_hi = 1.0 + (m_tilde - 1.0) * icc_lo, 1.0 + (m_tilde - 1.0) * icc_hi
        if all(math.isfinite(v) for v in (icc_lo, icc_hi, d_lo, d_hi)):
            out["icc_ci"] = {"low": float(icc_lo), "high": float(icc_hi)}
            out["design_effect_ci"] = {"low": float(d_lo), "high": float(d_hi)}
            out["effective_n_ci"] = {"low": _eff_n(d_hi), "high": _eff_n(d_lo)}
    except Exception as exc:  # noqa: BLE001 -- interval is optional; point stays
        out["reason"] = f"design-effect interval unavailable ({type(exc).__name__}: {exc})"
    return out


def cluster_bootstrap_stats(
    returns: Sequence[float],
    clusters: Sequence[Any],
    *,
    n_bootstraps: int = DEFAULT_BOOTSTRAPS,
    seed: int = DEFAULT_SEED,
    fraction: float = 0.5,
    cap: float = 0.20,
) -> Dict[str, Any]:
    """iid vs cluster bootstrap of the mean trade return and the Kelly lower bound.

    ``returns[i]`` is trade i's return, ``clusters[i]`` its cluster label (entry
    session). Rows with a non-finite return or a ``None`` label are dropped and
    counted in ``n_dropped``. Never raises on bad data: an unusable sample gives
    ``None`` statistics with reasons.
    """
    n_bootstraps = int(n_bootstraps)
    pairs = []
    dropped = 0
    for r, c in zip(returns, clusters):
        try:
            rf = float(r)
        except (TypeError, ValueError):
            rf = float("nan")
        if c is None or not math.isfinite(rf):
            dropped += 1
            continue
        pairs.append((rf, c))
    x = np.array([p[0] for p in pairs], dtype=float)
    labels = [p[1] for p in pairs]
    n = len(x)
    per_cluster = Counter(labels)
    g = len(per_cluster)
    sizes = sorted(per_cluster.values(), reverse=True)
    notes: List[str] = []
    out: Dict[str, Any] = {
        "n_trades": n,
        "n_dropped": dropped,
        "n_clusters": g,
        "trades_per_cluster": {str(k): v for k, v in sorted(per_cluster.items(), key=lambda kv: str(kv[0]))},
        "max_cluster_share": (sizes[0] / n) if n else None,
        "top3_cluster_share": (sum(sizes[:3]) / n) if n else None,
        "n_bootstraps": n_bootstraps,
        "seed": seed,
        "mean_return": float(x.mean()) if n else None,
        "mean_ci_iid": None,
        "mean_ci_cluster": None,
        "var_iid": None,
        "var_cluster": None,
        "design_effect": None,
        "design_effect_ci": None,
        "icc": None,
        "icc_ci": None,
        "mean_cluster_size_weighted": None,
        "effective_n": None,
        "effective_n_ci": None,
        "design_effect_method": DESIGN_EFFECT_METHOD,
        "effective_n_caveat": EFFECTIVE_N_CAVEAT,
        "reasons": {},
        "notes": notes,
    }
    reasons: Dict[str, str] = out["reasons"]
    if n_bootstraps < 2:
        reasons["bootstrap"] = f"n_bootstraps={n_bootstraps} < 2"
        out["kelly"] = {"point": None, "iid": None, "cluster": None, "reason": reasons["bootstrap"]}
        return out
    if n < 2:
        reasons["iid"] = f"n={n} < 2 trades with a measurable return"
    if g < 2:
        reasons["cluster"] = f"{g} cluster(s): a cluster bootstrap needs at least 2"
    elif g < SMALL_G:
        notes.append(
            f"only {g} clusters (< {SMALL_G}): the cluster bootstrap itself is unreliable "
            "(few-cluster problem; its interval tends to be too narrow), read it as a floor "
            "on the uncertainty, not a measurement")

    # Per-trade and per-cluster aggregate rows: [n, n_win, sum_win, n_loss, sum_loss, sum_ret]
    win, loss = x > 0, x < 0
    trade_agg = np.column_stack([np.ones(n), win, np.where(win, x, 0.0),
                                 loss, np.where(loss, x, 0.0), x]).astype(float)
    order = {lab: i for i, lab in enumerate(per_cluster)}
    cluster_agg = np.zeros((g, 6), dtype=float)
    if n:
        np.add.at(cluster_agg, np.array([order[lab] for lab in labels]), trade_agg)

    sums_iid = (_resample_aggregates(trade_agg, np.random.default_rng(seed), n_bootstraps)
                if n >= 2 else None)
    sums_cl = (_resample_aggregates(cluster_agg, np.random.default_rng(seed), n_bootstraps)
               if g >= 2 else None)

    if sums_iid is not None:
        m = sums_iid[:, 5] / sums_iid[:, 0]
        out["mean_ci_iid"] = _interval(m)
        out["var_iid"] = float(np.var(m, ddof=1))
    if sums_cl is not None:
        m = sums_cl[:, 5] / sums_cl[:, 0]
        out["mean_ci_cluster"] = _interval(m)
        out["var_cluster"] = float(np.var(m, ddof=1))
    if n < 2 or g < 2:
        reasons["design_effect"] = reasons.get("cluster") or reasons.get("iid") or "unavailable"
    elif g < SMALL_G:
        reasons["design_effect"] = (
            f"too few sessions to estimate ({g} < {SMALL_G}): with this few clusters the "
            "design effect and effective n are noise; the session-resampled interval of the "
            "mean still applies")
    else:
        de = design_effect_anova(x, labels)
        for key in ("icc", "icc_ci", "design_effect", "design_effect_ci",
                    "effective_n", "effective_n_ci", "mean_cluster_size_weighted"):
            out[key] = de[key]
        if de["reason"]:
            reasons["design_effect"] = de["reason"]
        if out["design_effect"] is not None and out["design_effect"] < 1.0:
            notes.append(
                f"design effect {out['design_effect']:.2f} < 1: no detectable session clustering; "
                "effective n is capped at n")

    out["kelly"] = _kelly_block(x, sums_iid, sums_cl, fraction, cap, reasons)
    return out


def _kelly_block(x: np.ndarray, sums_iid: Optional[np.ndarray], sums_cl: Optional[np.ndarray],
                 fraction: float, cap: float, reasons: Dict[str, str]) -> Dict[str, Any]:
    from sizing.kelly import MIN_TRADES_REQUIRED, fractional_kelly

    block: Dict[str, Any] = {"fraction": fraction, "cap": cap, "point": None,
                             "iid": None, "cluster": None, "reason": None, "notes": []}
    n = len(x)
    losses = x[x < 0]
    # Same gate as aggregate_kelly_lower_bound: no strictly losing trade (or a
    # zero average loss) means the payoff ratio is undefined -> no estimate.
    if n == 0 or losses.size == 0 or abs(float(losses.mean())) < _DEGENERATE:
        block["reason"] = "payoff ratio undefined (no losing trade in the sample)" if n else "no trades"
        return block
    wins = x[x > 0]
    p = wins.size / n
    b = (float(wins.mean()) if wins.size else 0.0) / abs(float(losses.mean()))
    k = fractional_kelly(p, b, fraction=fraction, cap=cap) if b >= _DEGENERATE else 0.0
    block["point"] = None if math.isnan(k) else k
    if n < MIN_TRADES_REQUIRED:
        block["notes"].append(
            f"n={n} < {MIN_TRADES_REQUIRED}: production Kelly would return no estimate on this sample")
    for key, sums in (("iid", sums_iid), ("cluster", sums_cl)):
        if sums is None:
            continue
        kv = _kelly_from_sums(sums[:, :5], fraction, cap)
        block[key] = {"k5": float(np.percentile(kv, 5)), "k50": float(np.percentile(kv, 50))}
    if block["cluster"] is None and "cluster" in reasons:
        block["reason"] = reasons["cluster"]
    return block
