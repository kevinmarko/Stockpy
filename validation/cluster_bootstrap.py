"""Session-clustered bootstrap of closed-trade statistics (DIAGNOSTIC ONLY).

Pure numpy helper behind the ``independence`` block of
``scripts/feature_freeze_status.py``. It has **no production caller**: nothing
in sizing, signals or execution reads it, and it never changes a position size.
Production Kelly stays ``sizing/kelly.py::aggregate_kelly_lower_bound``.

Why it exists: trades entered in the same session share one market day, one
regime read and one scoring pass, so their outcomes move together. Treating 33
such trades as 33 independent draws overstates what the sample knows. The
cluster bootstrap resamples whole entry sessions instead of single trades; the
ratio of the two bootstrap variances of the mean is the *design effect*, and
``n / design_effect`` is the effective number of independent trades.

Statistics (all deterministic for a given ``seed``):

* mean trade return with two 95% percentile intervals -- trades resampled iid,
  and whole clusters (sessions) resampled with replacement (the resampled mean
  is total return / total trades over the drawn sessions);
* the fractional-Kelly 5th/50th percentiles under the same two schemes. Each
  resample's ``(p, b)`` follows ``sizing.kelly.bootstrap_kelly_confidence``'s
  conventions exactly (breakeven counts in n but is not a loss sample; an
  undefined payoff ratio scores 0.0) and the size itself comes from
  ``sizing.kelly.fractional_kelly``. With one trade per cluster, the same seed
  and B, the iid Kelly percentiles equal ``bootstrap_kelly_confidence``'s.

Honesty rules (CONSTRAINT #4): fewer than 2 clusters gives no cluster interval
(``None`` + reason), fewer than ``SMALL_G`` clusters adds a note that the cluster
bootstrap is itself unreliable, and an undefined statistic is ``None``, never 0.0.
"""
from __future__ import annotations

import math
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

__all__ = ["cluster_bootstrap_stats", "DEFAULT_BOOTSTRAPS", "DEFAULT_SEED", "SMALL_G"]

DEFAULT_BOOTSTRAPS: int = 10_000
#: Same seed as sizing.kelly.bootstrap_kelly_confidence, so the iid Kelly
#: percentiles are comparable with the production estimator.
DEFAULT_SEED: int = 42
#: Fewer clusters than this: the cluster bootstrap's own variance estimate is
#: noisy and biased low (few-cluster problem), so the result carries a note.
SMALL_G: int = 10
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

    Same (p, b) conventions as ``bootstrap_kelly_confidence``; NaN -> 0.0 like it.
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
        "effective_n": None,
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
    if out["var_iid"] is not None and out["var_cluster"] is not None:
        if out["var_iid"] >= _DEGENERATE:
            deff = out["var_cluster"] / out["var_iid"]
            out["design_effect"] = deff
            out["effective_n"] = (n / deff) if deff >= _DEGENERATE else None
            if out["effective_n"] is None:
                reasons["design_effect"] = "cluster variance degenerate"
        else:
            reasons["design_effect"] = "iid bootstrap variance degenerate (constant returns)"
    elif "design_effect" not in reasons:
        reasons["design_effect"] = reasons.get("cluster") or reasons.get("iid") or "unavailable"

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
