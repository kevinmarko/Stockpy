"""Pure statistics for the signal-influence report (no production caller).

``influence_table(panel, weights)`` takes the long raw-score panel
(``trading_date, symbol, module, raw_score`` -- what
``data.signal_score_panel_store.SignalScorePanelStore.read_panel`` returns) and
a ``{module: weight}`` mapping and returns one row per module measuring its
*effective* influence on the composite rather than its nominal weight.

The composite used here is ``C = sum_m weight_m * raw_m`` per (session,
symbol), with a module that has no panel row counted as 0 -- the same "+0"
rule the aggregator applies to an unavailable score. The real aggregator
(``signals/aggregator.py``) computes ``clip(50 + C, 0, 100)`` and then also
applies regime / operator gates, the core-input coverage floor (holds the
score at 50) and the weights in force that cycle (regime overrides, dynamic
multipliers). None of that is recorded in the panel, so this composite
ignores it: it is the unclamped, ungated, flat-weight composite. Treat the
shares as a description of where score *variance* comes from, not an exact
replay of any stored score.

Statistics (pooled across sessions unless called on one session):

* ``sd``: pooled within-session cross-sectional sd of ``raw`` (sessions where
  the module has >= 2 symbols; ``sqrt(sum SS / sum df)``).
* ``influence = |weight| * sd``; ``influence_share`` its share of the total.
* ``var_share``: ``sum_s cov_s(w*raw, C) / sum_s var_s(C)`` with session-wise
  demeaning, so the shares sum to 1 (up to float noise) over all modules.
* ``level_shift = weight * mean(raw)`` with missing as 0: a constant shift
  moves how many names clear a buy threshold while ranking nothing.
* ``missing_pct``: share of (session, symbol) pairs in the panel with no row
  for the module (the store keeps only finite scores, so NaN scores are
  indistinguishable from "not computed" and both show up here).

Honesty: a module with zero within-session variance gets share 0 and reason
``constant``; no session with >= 2 symbols (or no composite variance) gives
NaN and reason ``unmeasurable``. Never a fabricated 0.0.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional

import numpy as np
import pandas as pd

DEGENERATE_STD = 1e-12


def _nan() -> float:
    return float("nan")


def _w(value: Any) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return _nan()
    return f if math.isfinite(f) else _nan()


def _pooled_sd(x: pd.Series) -> float:
    """Pooled within-session sd over sessions with >= 2 symbols present."""
    xs = x.dropna()
    if xs.empty:
        return _nan()
    sess = xs.index.get_level_values(0)
    xs = xs[xs.groupby(sess).transform("count") >= 2]
    if xs.empty:
        return _nan()
    sess = xs.index.get_level_values(0)
    g = xs.groupby(sess)
    ss = float(((xs - g.transform("mean")) ** 2).sum())
    dof = int((g.count() - 1).sum())
    return math.sqrt(ss / dof) if dof > 0 else _nan()


def influence_table(panel: pd.DataFrame, weights: Mapping[str, float]) -> List[Dict[str, Any]]:
    """One dict per module (sorted by name). Empty list on an empty panel."""
    if panel is None or len(panel) == 0:
        return []
    df = panel[["trading_date", "symbol", "module", "raw_score"]].copy()
    df["raw_score"] = pd.to_numeric(df["raw_score"], errors="coerce")
    df = df[np.isfinite(df["raw_score"])]
    if df.empty:
        return []
    modules = sorted(set(df["module"]))
    w = {m: _w(weights.get(m)) for m in modules}
    total_abs_w = sum(abs(v) for v in w.values() if not math.isnan(v))

    wide = df.pivot_table(index=["trading_date", "symbol"], columns="module",
                          values="raw_score", aggfunc="first").reindex(columns=modules)
    n_pairs = len(wide)
    sess = wide.index.get_level_values(0)
    wvec = pd.Series({m: (0.0 if math.isnan(w[m]) else w[m]) for m in modules})
    filled = wide.fillna(0.0)
    contrib = filled.mul(wvec, axis=1)
    composite = contrib.sum(axis=1)

    n_in_sess = pd.Series(1, index=wide.index).groupby(sess).transform("sum")
    ok = (n_in_sess >= 2).to_numpy()
    c_dm = (composite - composite.groupby(sess).transform("mean"))[ok]
    contrib_dm = (contrib - contrib.groupby(sess).transform("mean"))[ok]
    denom = float((c_dm ** 2).sum())
    var_measurable = bool(ok.any()) and denom > DEGENERATE_STD

    sd_by_mod = {m: _pooled_sd(wide[m]) for m in modules}
    infl = {m: (abs(w[m]) * sd_by_mod[m]
                if not (math.isnan(w[m]) or math.isnan(sd_by_mod[m])) else _nan())
            for m in modules}
    infl_total = sum(v for v in infl.values() if not math.isnan(v))

    rows: List[Dict[str, Any]] = []
    for m in modules:
        vals = wide[m].dropna()
        n_rows = int(len(vals))
        wm = w[m]
        sd = sd_by_mod[m]
        reason: Optional[str] = "no weight" if math.isnan(wm) else None
        if math.isnan(sd):
            reason = "unmeasurable"
        elif sd < DEGENERATE_STD:
            reason = "constant"
        if math.isnan(sd):
            infl_share = var_share = _nan()
        elif sd < DEGENERATE_STD:
            infl_share = 0.0
            var_share = 0.0 if var_measurable else _nan()
        else:
            infl_share = (infl[m] / infl_total) if infl_total > DEGENERATE_STD else _nan()
            var_share = (float((contrib_dm[m] * c_dm).sum()) / denom) if var_measurable else _nan()
        wnum = 0.0 if math.isnan(wm) else wm
        note = None
        if n_rows and (vals <= 0).all() and (vals < 0).any():
            note = "never positive: pure penalty"
        elif n_rows and (vals == 0).all():
            note = "always exactly 0: inert"
        rows.append({
            "module": m,
            "weight": None if math.isnan(wm) else wm,
            "weight_share": (abs(wnum) / total_abs_w) if total_abs_w > DEGENERATE_STD else _nan(),
            "n_rows": n_rows,
            "n_sessions": int(vals.index.get_level_values(0).nunique()) if n_rows else 0,
            "sd": sd,
            "influence": infl[m],
            "influence_share": infl_share,
            "var_share": var_share,
            "zero_pct": float((vals == 0).mean()) if n_rows else _nan(),
            "missing_pct": float(1.0 - n_rows / n_pairs) if n_pairs else _nan(),
            "pos_pct": float((vals > 0).mean()) if n_rows else _nan(),
            "mean": float(vals.mean()) if n_rows else _nan(),
            "level_shift": wnum * float(filled[m].mean()),
            "reason": reason,
            "note": note,
        })
    return rows
