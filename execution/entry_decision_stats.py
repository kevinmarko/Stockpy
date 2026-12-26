"""Pure math for the entry-decision log studies (no I/O, no network).

Shared by ``scripts/fill_entry_decision_outcomes.py``,
``scripts/entry_decision_report.py`` and ``scripts/entry_rule_snapshot_replay.py``.

* ``REGISTERED_STUDIES`` -- the pre-registered studies and the reasons / rule
  columns they protect (no peeking: see ``scripts/entry_decision_report.py``).
* ``spy_sessions`` / ``forward_window_returns`` -- close-to-close forward
  returns with horizons counted in SPY SESSIONS, never in rows of a symbol's
  own (possibly gappy) series. A return resolves only when the symbol has a
  finite close on exactly the base session and exactly the target session.
* ``collapse_decisions`` -- one row per (trading_date, symbol).
* ``thin_non_overlapping`` / ``compare_groups`` -- non-overlapping windows per
  symbol, then a difference in means with two-way clustered SEs
  (``mean_diff_two_way``).
* ``terciles`` -- tie-consistent tercile labels over finite values.

Missing values are NaN / None, never 0 (CONSTRAINT #4).
"""
from __future__ import annotations

import math
from typing import Any, Dict, Iterable, Optional, Sequence

import numpy as np
import pandas as pd

HORIZONS = (5, 10, 20)
NO_BARS_GRACE_SESSIONS = 5

# Pre-registered studies. A study's reason / rule column is "protected": no
# difference, SE or p-value is printed for it anywhere until its gate is met.
REGISTERED_STUDIES: Dict[str, Dict[str, Any]] = {
    "s1": {
        "reason": "runup_20d_above_max",
        "rule_column": "rule_runup",
        "horizon": 10,
        "min_dates": 40,
        "min_rows": 100,
        "max_no_bars_share": 0.10,
        "doc": "docs/experiments/s1_runup_cap.md",
        # Its study file's note of that day: no read will ever be made.
        "retired_on": "2026-11-27",
        "retired_reason": ("the run-up cap has been off since 2026-11-25, so nothing is withheld by it any more; "
                           "study S3's arm C tests putting it back"),
    },
}
# Skip reasons that take priority over other skips when collapsing a day.
PROTECTED_REASONS = tuple(cfg["reason"] for cfg in REGISTERED_STUDIES.values())
PROTECTED_RULE_COLUMNS = tuple(cfg["rule_column"] for cfg in REGISTERED_STUDIES.values())

_ET = "America/New_York"


# ---------------------------------------------------------------------------
# Session calendar and forward returns
# ---------------------------------------------------------------------------
def clean_closes(closes: Optional[pd.Series]) -> pd.Series:
    """Closes on a normalized (ET date) index, last duplicate kept, sorted,
    with NaN / non-finite / non-positive closes DROPPED (they are not bars)."""
    if closes is None or len(closes) == 0:
        return pd.Series(dtype=float)
    s = pd.to_numeric(pd.Series(closes), errors="coerce").astype(float)
    idx = pd.to_datetime(s.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_convert(_ET).tz_localize(None)
    s.index = idx.normalize()
    s = s[~s.index.duplicated(keep="last")].sort_index()
    return s[np.isfinite(s.values) & (s.values > 0)]


def spy_sessions(spy_closes: Optional[pd.Series]) -> pd.DatetimeIndex:
    """The session calendar: dates on which SPY has a finite, positive close."""
    return pd.DatetimeIndex(clean_closes(spy_closes).index)


def nyse_sessions(start: Any, end: Any) -> Optional[pd.DatetimeIndex]:
    """NYSE regular sessions in ``[start, end]``: weekdays minus ``holidays.NYSE``
    (which lists the special closures too). None when the calendar is unavailable,
    so a caller can fall back honestly instead of guessing."""
    try:
        import holidays

        lo, hi = pd.Timestamp(start).normalize(), pd.Timestamp(end).normalize()
        if hi < lo:
            return pd.DatetimeIndex([])
        hol = [pd.Timestamp(x) for x in holidays.NYSE(years=range(lo.year, hi.year + 1)).keys()]
        return pd.DatetimeIndex(pd.bdate_range(lo, hi, freq="C", holidays=hol))
    except Exception:  # noqa: BLE001 - no calendar: the caller decides the fallback
        return None


def _as_sessions(sessions: Any) -> pd.DatetimeIndex:
    if sessions is None:
        return pd.DatetimeIndex([])
    idx = pd.DatetimeIndex(pd.to_datetime(sessions))
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_convert(_ET).tz_localize(None)
    return pd.DatetimeIndex(idx.normalize().unique()).sort_values()


def forward_window_returns(
    closes: Optional[pd.Series],
    decision_date: Any,
    horizons: Sequence[int] = HORIZONS,
    *,
    today: Any,
    sessions: Any,
) -> Dict[int, Dict[str, Any]]:
    """Per horizon: ``{"ret": float|None, "target_date": Timestamp|None, "resolved": bool}``.

    ``sessions`` is the session calendar (the NYSE calendar from the fill job,
    or ``spy_sessions``). The base
    session is ``decision_date`` and must be one of ``sessions``; the target
    of horizon h is the h-th session after it. A horizon resolves only when
    (a) the target session is strictly before ``today`` and (b) ``closes`` has
    a finite, positive close on exactly the base date and exactly the target
    date. A gap in the symbol's own series is never skipped over (no
    row-counting), and a NaN close is not a bar. Otherwise None, never 0.
    """
    out: Dict[int, Dict[str, Any]] = {h: {"ret": None, "target_date": None, "resolved": False} for h in horizons}
    sess = _as_sessions(sessions)
    if len(sess) == 0:
        return out
    day = pd.Timestamp(decision_date).normalize()
    if day not in sess:
        return out
    pos = int(sess.get_loc(day))
    today_ts = pd.Timestamp(today).normalize()
    c = clean_closes(closes)
    base = c.get(day) if len(c) else None
    for h in horizons:
        if pos + int(h) >= len(sess):
            continue
        target = sess[pos + int(h)]
        out[h]["target_date"] = target
        if target >= today_ts or base is None:
            continue
        tv = c.get(target)
        if tv is None:
            continue
        val = float(tv) / float(base) - 1.0
        if math.isfinite(val):
            out[h]["ret"] = val
            out[h]["resolved"] = True
    return out


def sessions_between(sessions: Any, after: Any, before: Any) -> int:
    """Sessions strictly after ``after`` and strictly before ``before``."""
    sess = _as_sessions(sessions)
    a, b = pd.Timestamp(after).normalize(), pd.Timestamp(before).normalize()
    return int(((sess > a) & (sess < b)).sum())


def session_positions(dates: Iterable[Any], sessions: Any = None) -> np.ndarray:
    """Position of each date in the session index (float, NaN when unparseable).

    A date that is not itself a session maps to the next session's position.
    Without a session index (``sessions`` None/empty), falls back to an NYSE
    business-day calendar (weekdays minus ``holidays.NYSE``) -- an
    approximation that is documented wherever it is used.
    """
    d = pd.to_datetime(pd.Series(list(dates)), errors="coerce")
    sess = _as_sessions(sessions)
    if len(sess) == 0:
        lo, hi = d.min(), d.max()
        if pd.isna(lo):
            return np.full(len(d), np.nan)
        try:
            import holidays

            hol = [pd.Timestamp(x) for x in holidays.NYSE(years=range(lo.year - 1, hi.year + 2)).keys()]
        except Exception:  # noqa: BLE001 - weekdays only when the calendar is unavailable
            hol = []
        sess = pd.bdate_range(lo - pd.Timedelta(days=7), hi + pd.Timedelta(days=7), freq="C", holidays=hol)
    pos = sess.searchsorted(d.dt.normalize().values)
    out = pos.astype(float)
    out[d.isna().values] = np.nan
    return out


# ---------------------------------------------------------------------------
# Collapse, thinning, terciles
# ---------------------------------------------------------------------------
def collapse_decisions(df: pd.DataFrame) -> pd.DataFrame:
    """One row per (trading_date, symbol).

    Priority: the taken row wins; else a skip whose reason is a registered
    study's reason (``PROTECTED_REASONS``, in registry order); else the first
    skip of the day (lowest id).
    """
    if df is None or df.empty:
        return df.copy() if df is not None else pd.DataFrame()
    d = df.copy()
    prio = pd.Series(len(PROTECTED_REASONS) + 1, index=d.index)
    for i, reason in enumerate(PROTECTED_REASONS):
        prio = prio.where(~((d["outcome"] != "taken") & (d["reason"] == reason)), i + 1)
    prio = prio.where(d["outcome"] != "taken", 0)
    d["_prio"] = prio.astype(int)
    d["_ord"] = np.arange(len(d)) if "id" not in d.columns else pd.to_numeric(d["id"], errors="coerce").fillna(np.inf).values
    d = d.sort_values(["trading_date", "symbol", "_prio", "_ord"])
    d = d.drop_duplicates(["trading_date", "symbol"], keep="first")
    return d.drop(columns=["_prio", "_ord"]).sort_index().reset_index(drop=True)


def excess_returns(df: pd.DataFrame, horizon: int) -> pd.Series:
    """stock - SPY at ``horizon``; NaN when either side is missing."""
    f = pd.to_numeric(df.get(f"fwd_ret_{horizon}d"), errors="coerce")
    s = pd.to_numeric(df.get(f"spy_ret_{horizon}d"), errors="coerce")
    return (f - s).where(np.isfinite(f) & np.isfinite(s))


def thin_non_overlapping(positions: Sequence[float], symbols: Sequence[Any], horizon: int) -> np.ndarray:
    """Boolean keep-mask: per symbol, keep its first row (by session position),
    then its next row only once it is >= ``horizon`` sessions after the last
    kept one, so no two kept windows of one symbol overlap. Rows with an
    unknown position are dropped."""
    pos = np.asarray(positions, dtype=float)
    sym = np.asarray(symbols, dtype=object)
    keep = np.zeros(len(pos), dtype=bool)
    order = np.lexsort((np.arange(len(pos)), np.where(np.isfinite(pos), pos, np.inf)))
    last: Dict[Any, float] = {}
    for i in order:
        if not np.isfinite(pos[i]):
            continue
        prev = last.get(sym[i])
        if prev is None or pos[i] - prev >= horizon:
            keep[i] = True
            last[sym[i]] = pos[i]
    return keep


def terciles(values: Iterable[float]) -> pd.Series:
    """0/1/2 tercile labels over finite values; NaN elsewhere.

    Ranks use ``method="average"``, so tied values always share a tercile.
    With heavy ties fewer than 3 labels may appear (callers report the number
    of strata formed). Fewer than 3 finite values: all NaN.
    """
    s = pd.Series(list(values) if not isinstance(values, pd.Series) else values, dtype=float)
    s = s.where(np.isfinite(s))
    out = pd.Series(np.nan, index=s.index)
    fin = s.dropna()
    if len(fin) < 3:
        return out
    ranks = fin.rank(method="average")
    out.loc[fin.index] = np.ceil(ranks / len(fin) * 3).clip(1, 3) - 1
    return out


# ---------------------------------------------------------------------------
# Two-way clustered difference in means
# ---------------------------------------------------------------------------
def _cluster_meat(X: np.ndarray, u: np.ndarray, codes: np.ndarray) -> np.ndarray:
    k = X.shape[1]
    meat = np.zeros((k, k))
    for g in np.unique(codes):
        s = (X[codes == g] * u[codes == g, None]).sum(axis=0)
        meat += np.outer(s, s)
    return meat


def mean_diff_two_way(
    y: Sequence[float],
    treated: Sequence[bool],
    time_ids: Sequence[Any],
    symbol_ids: Sequence[Any],
) -> Dict[str, Any]:
    """Mean(y | treated) - Mean(y | not treated) with two-way clustered SE.

    OLS ``y = a + b*treated``. Cameron-Gelbach-Miller two-way variance
    ``V = c_t V_time + c_s V_symbol - c_i V_intersection`` where each
    component carries its own CR1 small-sample factor ``c = G/(G-1)`` (G = the
    number of clusters in that dimension). Falls back to the larger
    CR1-corrected one-way V when the two-way estimate is not positive.
    ``time_ids`` are meant to be session blocks (see ``compare_groups``).
    The p-value is two-sided from a t distribution with
    ``min(G_time, G_symbol) - 1`` degrees of freedom (None when that is < 1).
    NaN y rows are dropped. Everything unmeasurable is None.
    """
    yy = np.asarray(y, dtype=float)
    tt = np.asarray(treated, dtype=bool)
    dd = np.asarray(time_ids, dtype=object)
    ss = np.asarray(symbol_ids, dtype=object)
    ok = np.isfinite(yy)
    yy, tt, dd, ss = yy[ok], tt[ok], dd[ok], ss[ok]
    res: Dict[str, Any] = {
        "n_treated": int(tt.sum()), "n_control": int((~tt).sum()),
        "mean_treated": None, "mean_control": None, "diff": None, "se": None,
        "t": None, "p": None, "df": None, "se_method": None,
        "n_time_clusters": int(len(set(dd.tolist()))), "n_symbols": int(len(set(ss.tolist()))),
    }
    if tt.sum() < 1 or (~tt).sum() < 1:
        return res
    res["mean_treated"] = float(yy[tt].mean())
    res["mean_control"] = float(yy[~tt].mean())
    X = np.column_stack([np.ones(len(yy)), tt.astype(float)])
    xtx_inv = np.linalg.inv(X.T @ X)
    beta = xtx_inv @ (X.T @ yy)
    u = yy - X @ beta
    res["diff"] = float(beta[1])
    d_codes = pd.factorize(dd)[0]
    s_codes = pd.factorize(ss)[0]
    i_codes = pd.factorize(pd.Series(list(zip(dd.tolist(), ss.tolist()))))[0]
    v: Dict[str, float] = {}
    for name, codes in (("time", d_codes), ("symbol", s_codes), ("inter", i_codes)):
        g = len(np.unique(codes))
        if g < 2:
            v[name] = float("nan")
            continue
        raw = float((xtx_inv @ _cluster_meat(X, u, codes) @ xtx_inv)[1, 1])
        v[name] = raw * g / (g - 1)
    v2 = v["time"] + v["symbol"] - v["inter"]
    if np.isfinite(v2) and v2 >= 1e-24:
        var, method = v2, "two_way_cr1"
    else:
        cands = [x for x in (v["time"], v["symbol"]) if np.isfinite(x)]
        one = max(cands) if cands else float("nan")
        if not (np.isfinite(one) and one >= 1e-24):
            return res
        var, method = one, "one_way_cr1_fallback"
    se = math.sqrt(var)
    res["se"], res["se_method"] = se, method
    res["t"] = float(res["diff"] / se)
    dof = min(len(np.unique(d_codes)), len(np.unique(s_codes))) - 1
    if dof >= 1:
        from scipy import stats as _st

        res["df"] = int(dof)
        res["p"] = float(2 * _st.t.sf(abs(res["t"]), dof))
    return res


def compare_groups(
    df: pd.DataFrame,
    treated: pd.Series,
    control: pd.Series,
    horizon: int,
    *,
    sessions: Any = None,
    y: Optional[pd.Series] = None,
) -> Dict[str, Any]:
    """Thinned, two-way clustered treated-minus-control comparison at ``horizon``.

    1. Rows of ``treated | control`` with a finite outcome (``y``, default the
       excess return at ``horizon``).
    2. Per symbol, thin to non-overlapping windows (``thin_non_overlapping``,
       session positions from ``sessions``; NYSE business days if None).
    3. Cluster by symbol and by time block = ``position // horizon`` (the
       ``horizon``-session block of the decision date).
    Adds ``n_raw_*`` (before thinning) and ``n_thinned_*`` plus the thinned
    distinct-date counts, and ``kept_index`` (the kept row labels).
    """
    sub = df[treated | control]
    yv = (excess_returns(sub, horizon) if y is None else pd.to_numeric(y.loc[sub.index], errors="coerce"))
    fin = yv.notna() & np.isfinite(yv)
    sub, yv = sub[fin], yv[fin]
    t = treated.loc[sub.index].astype(bool)
    pos = session_positions(sub["trading_date"].values, sessions)
    keep = thin_non_overlapping(pos, sub["symbol"].astype(str).values, int(horizon))
    kept = sub[keep]
    tk = t[keep]
    blocks = np.floor(pos[keep] / int(horizon)).astype(int)
    res = mean_diff_two_way(yv[keep].values, tk.values, blocks, kept["symbol"].astype(str).values)
    res.update({
        "n_raw_treated": int(t.sum()), "n_raw_control": int((~t).sum()),
        "n_thinned_treated": int(tk.sum()), "n_thinned_control": int((~tk).sum()),
        "thinned_dates_treated": int(kept.loc[tk.values, "trading_date"].nunique()),
        "thinned_dates_control": int(kept.loc[~tk.values, "trading_date"].nunique()),
        "kept_index": list(kept.index),
        "treated_summary": _summ(yv[keep][tk.values]),
        "control_summary": _summ(yv[keep][~tk.values]),
    })
    return res


def _summ(x: pd.Series) -> Dict[str, Optional[float]]:
    x = pd.Series(x).dropna()
    return {"mean": float(x.mean()) if len(x) else None, "median": float(x.median()) if len(x) else None}
