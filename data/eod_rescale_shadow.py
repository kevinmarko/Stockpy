"""Shadow measurement: could a dividend rescale be reproduced locally?

Plan: ``.claude/eod_bar_store_dividend_rescale_implementation_plan.md`` (phase 1).

When an ex-dividend date passes, FMP rescales every earlier bar of a symbol's
``dividend-adjusted`` history by one factor. The bar store sees every overlap bar
differ and, by rule 2, refetches the whole history (about 290 KB a symbol). This
module predicts that refetched history from what is already on disk, **before**
the refetch, and after the real refetch records how close each prediction came.
It changes nothing: no stored row, no coverage record, no FMP request. The
refetch runs exactly as before; this only measures.

Working model (measured read-only on the operator's store, 2026-12-18): FMP's
adjusted prices are rounded to the cent, and ``adjusted / as-traded`` is one
constant between corporate actions. So ``adjusted_t = round(raw_t * F_t, 2)``,
and a new dividend multiplies ``F_t`` by one ``r`` for every bar before its
ex-date. Two estimators test it:

* ``E1`` rescales the stored (rounded) adjusted prices: ``round(old * r, 2)``.
* ``E2`` rebuilds from the stored as-traded bars (``non-split-adjusted``):
  per segment of constant ``F`` (split at jumps beyond the cent-rounding bound),
  the factor is the midpoint of the interval every bar of the segment allows,
  then ``round(raw * F_seg * r, 2)``.

``r`` is estimated from the overlap bars that changed (E1: the median ratio;
E2: the interval the changed bars allow for the last segment's new factor).
``E2_oracle_r`` is a diagnostic only: E2 with ``r`` fitted on the real refetch,
which a live run would not have. It separates "the model is wrong" from "the
model holds but ``r`` cannot be estimated from a few rounded overlap bars"
(the plan's E3, the dividend amount, would then be the way to get ``r``).

Every helper here fails soft: :func:`measure` returns ``[]`` on anything it
cannot measure honestly (CONSTRAINT #4: no made-up number) and the store's hook
catches any exception (CONSTRAINT #6: the refetch is never affected).
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

PRICE_COLUMNS = ("Open", "High", "Low", "Close")
#: Half a cent: FMP's adjusted prices carry two decimals.
HALF_CENT = 0.005
#: Two prices are "the same cent" within this (float noise only).
CENT_EQ_TOL = 1e-6
#: Estimators measured, in order.
ESTIMATORS = ("E1", "E2", "E2_oracle_r")
#: Diagnostics: they read the real refetch, so they could never run live.
ORACLE_ESTIMATORS = frozenset({"E2_oracle_r"})

DDL = """
    CREATE TABLE IF NOT EXISTS eod_rescale_shadow (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_utc           TEXT NOT NULL,
        job              TEXT,
        variant          TEXT NOT NULL,
        symbol           TEXT NOT NULL,
        pattern          TEXT NOT NULL,
        estimator        TEXT NOT NULL,
        status           TEXT NOT NULL,
        n_bars           INTEGER NOT NULL,
        n_exact_close    INTEGER NOT NULL,
        n_exact_ohlc     INTEGER NOT NULL,
        n_missing        INTEGER NOT NULL,
        max_abs_cents    REAL,
        r_estimate       REAL,
        first_diff_date  TEXT,
        overlap_exact    INTEGER NOT NULL,
        detail           TEXT
    )
"""


@dataclass
class ShadowResult:
    estimator: str
    #: ``measured`` or ``not_measurable:<reason>`` (then every count is 0 and
    #: the numbers are ``None``).
    status: str
    n_bars: int = 0
    n_exact_close: int = 0
    n_exact_ohlc: int = 0
    n_missing: int = 0
    max_abs_cents: Optional[float] = None
    r_estimate: Optional[float] = None
    first_diff_date: Optional[str] = None
    overlap_exact: bool = False
    detail: Optional[str] = None


def round_cents(x: Any) -> Any:
    """Decimal half-up rounding to the cent (Python's ``round`` is half-to-even;
    FMP's rule is unknown, so the shadow measures half-up and reports what it
    finds). The ``1e-7`` cent nudge makes a decimal half (1.005, stored as
    1.00499999...) round up as it would on paper."""
    return np.floor(np.asarray(x, dtype="float64") * 100.0 + 0.5 + 1e-7) / 100.0


def _day(ts: Any) -> str:
    return pd.Timestamp(ts).strftime("%Y-%m-%d")


def changed_dates(old: pd.DataFrame, fetched: pd.DataFrame) -> pd.DatetimeIndex:
    """Dates stored before and returned again whose Close differs by a cent or more."""
    common = old.index.intersection(fetched.index)
    if len(common) == 0:
        return pd.DatetimeIndex([])
    a = old.loc[common, "Close"].astype("float64")
    b = fetched.loc[common, "Close"].astype("float64")
    diff = (a - b).abs() > CENT_EQ_TOL
    return pd.DatetimeIndex(common[diff.to_numpy()])


def _ratio_e1(old: pd.DataFrame, fetched: pd.DataFrame, changed: pd.DatetimeIndex) -> Optional[float]:
    a = old.loc[changed, "Close"].astype("float64").to_numpy()
    b = fetched.loc[changed, "Close"].astype("float64").to_numpy()
    ok = np.isfinite(a) & np.isfinite(b) & (np.abs(a) >= 1e-12)
    if not ok.any():
        return None
    r = float(np.median(b[ok] / a[ok]))
    return r if math.isfinite(r) and r > 0 else None


def predict_e1(old: pd.DataFrame, fetched: pd.DataFrame, changed: pd.DatetimeIndex
               ) -> Tuple[Optional[pd.DataFrame], Optional[float], Optional[str]]:
    """Every stored bar on or before the newest changed date, times ``r``, to the cent.
    Later stored bars are kept as they are."""
    r = _ratio_e1(old, fetched, changed)
    if r is None:
        return None, None, "no_finite_ratio"
    cut = changed.max()
    pred = old.copy()
    before = pred.index <= cut
    for c in PRICE_COLUMNS:
        if c in pred.columns:
            pred.loc[before, c] = round_cents(pred.loc[before, c].to_numpy(dtype="float64") * r)
    return pred, r, None


def _factor_segments(adj: pd.Series, raw: pd.Series) -> List[Tuple[int, int, float, float]]:
    """Split ``adj / raw`` into runs of one constant factor.

    Each bar allows ``F`` in ``[(adj - h) / raw, (adj + h) / raw]`` (``h`` half a
    cent). A run keeps a bar while the intersection of the allowed intervals stays
    non-empty; a new run starts at the first bar that empties it (a dividend or a
    split). Returns ``(start, stop, lo, hi)`` index ranges with each run's interval.
    """
    a = adj.to_numpy(dtype="float64")
    w = raw.to_numpy(dtype="float64")
    out: List[Tuple[int, int, float, float]] = []
    start, lo, hi = 0, -math.inf, math.inf
    for i in range(len(a)):  # one symbol's history, a few thousand bars, local data only
        b_lo, b_hi = (a[i] - HALF_CENT) / w[i], (a[i] + HALF_CENT) / w[i]
        n_lo, n_hi = max(lo, b_lo), min(hi, b_hi)
        if n_lo <= n_hi:
            lo, hi = n_lo, n_hi
            continue
        out.append((start, i, lo, hi))
        start, lo, hi = i, b_lo, b_hi
    if len(a):
        out.append((start, len(a), lo, hi))
    return out


def predict_e2(old: pd.DataFrame, raw: pd.DataFrame, fetched: pd.DataFrame, changed: pd.DatetimeIndex,
               new_ref: Optional[pd.DataFrame] = None
               ) -> Tuple[Optional[pd.DataFrame], Optional[float], Optional[str]]:
    """Rebuild from the as-traded bars: ``round(raw * F_seg * r, 2)`` before the cut.

    ``r`` comes from the interval the last segment's re-served bars allow for its
    new factor: the changed overlap bars (``new_ref=None``, what a live run would
    have), or every bar of that segment in ``new_ref`` (the ``E2_oracle_r``
    diagnostic: the real refetch, so it can never be used live; it tells whether
    the model holds once ``r`` is known)."""
    cut = changed.max()
    hist = old.index[old.index <= cut]
    both = hist.intersection(raw.index)
    if len(both) != len(hist):
        return None, None, "raw_missing_dates"
    adj_c = old.loc[both, "Close"].astype("float64")
    raw_c = raw.loc[both, "Close"].astype("float64")
    if not (np.isfinite(adj_c).all() and np.isfinite(raw_c).all() and (raw_c > 0).all()):
        return None, None, "raw_not_finite"
    segs = _factor_segments(adj_c, raw_c)
    if not segs:
        return None, None, "no_segments"
    s0, s1, lo, hi = segs[-1]
    f_old = (lo + hi) / 2.0
    if new_ref is None:
        ref, ch = fetched, changed.intersection(both[s0:s1])
        if len(ch) == 0:
            return None, None, "changed_bars_outside_last_segment"
    else:
        ref, ch = new_ref, both[s0:s1].intersection(new_ref.index)
        if len(ch) == 0:
            return None, None, "last_segment_not_in_refetch"
    new_c = ref.loc[ch, "Close"].astype("float64").to_numpy()
    rw = raw.loc[ch, "Close"].astype("float64").to_numpy()
    n_lo = float(np.max((new_c - HALF_CENT) / rw))
    n_hi = float(np.min((new_c + HALF_CENT) / rw))
    if not (n_lo <= n_hi) or f_old <= 0:
        return None, None, "new_factor_interval_empty"
    r = ((n_lo + n_hi) / 2.0) / f_old
    pred = old.copy()
    for (a0, a1, slo, shi) in segs:
        f = (slo + shi) / 2.0 * r
        idx = both[a0:a1]
        for c in PRICE_COLUMNS:
            if c in pred.columns and c in raw.columns:
                pred.loc[idx, c] = round_cents(raw.loc[idx, c].to_numpy(dtype="float64") * f)
    return pred, float(r), None


def _score(estimator: str, pred: pd.DataFrame, new: pd.DataFrame, fetched: pd.DataFrame,
           changed: pd.DatetimeIndex, r: float) -> ShadowResult:
    """Compare a prediction with the real refetched history over the stored dates."""
    dates = pred.index
    present = dates.intersection(new.index)
    n_missing = int(len(dates) - len(present))
    if len(present) == 0:
        return ShadowResult(estimator, "not_measurable:no_common_dates", n_missing=n_missing, r_estimate=r)
    p = pred.loc[present]
    q = new.loc[present]

    def same(col: str) -> np.ndarray:
        x = p[col].to_numpy(dtype="float64")
        y = q[col].to_numpy(dtype="float64")
        return (np.abs(x - y) <= CENT_EQ_TOL) | (np.isnan(x) & np.isnan(y))

    close_ok = same("Close")
    ohlc_ok = close_ok.copy()
    for c in ("Open", "High", "Low"):
        if c in p.columns and c in q.columns:
            ohlc_ok &= same(c)
    diffs = np.abs(p["Close"].to_numpy(dtype="float64") - q["Close"].to_numpy(dtype="float64"))
    finite = diffs[np.isfinite(diffs)]
    max_cents = float(np.max(finite) * 100.0) if finite.size else None
    first_bad = present[~ohlc_ok]
    ov = changed.intersection(present)
    ov_ok = bool(len(ov)) and bool(np.all(np.abs(
        p.loc[ov, "Close"].to_numpy(dtype="float64") - fetched.loc[ov, "Close"].to_numpy(dtype="float64"))
        <= CENT_EQ_TOL))
    return ShadowResult(
        estimator, "measured", n_bars=int(len(present)), n_exact_close=int(close_ok.sum()),
        n_exact_ohlc=int(ohlc_ok.sum()), n_missing=n_missing,
        max_abs_cents=None if max_cents is None else round(max_cents, 4), r_estimate=r,
        first_diff_date=_day(first_bad[0]) if len(first_bad) else None, overlap_exact=ov_ok)


def predict(old: pd.DataFrame, raw: Optional[pd.DataFrame], fetched: pd.DataFrame
            ) -> Dict[str, Tuple[Optional[pd.DataFrame], Optional[float], Optional[str]]]:
    """Each estimator's predicted history (or ``None`` and a reason). Pure: no I/O."""
    changed = changed_dates(old, fetched)
    if len(changed) == 0:
        return {e: (None, None, "no_changed_overlap_bars") for e in ESTIMATORS}
    out: Dict[str, Tuple[Optional[pd.DataFrame], Optional[float], Optional[str]]] = {
        "E1": predict_e1(old, fetched, changed)}
    if raw is None or raw.empty:
        out["E2"] = (None, None, "no_raw_history")
    else:
        out["E2"] = predict_e2(old, raw, fetched, changed)
    return out


def score(predictions: Dict[str, Tuple[Optional[pd.DataFrame], Optional[float], Optional[str]]],
          old: pd.DataFrame, new: pd.DataFrame, fetched: pd.DataFrame,
          raw: Optional[pd.DataFrame] = None) -> List[ShadowResult]:
    """One :class:`ShadowResult` per estimator against the refetched history
    (``E2_oracle_r`` is built here, from ``new``, and needs ``raw``)."""
    changed = changed_dates(old, fetched)
    predictions = dict(predictions)
    if "E2_oracle_r" not in predictions:
        if len(changed) == 0:
            predictions["E2_oracle_r"] = (None, None, "no_changed_overlap_bars")
        elif raw is None or raw.empty:
            predictions["E2_oracle_r"] = (None, None, "no_raw_history")
        else:
            predictions["E2_oracle_r"] = predict_e2(old, raw, fetched, changed, new_ref=new)
    res = []
    for e in ESTIMATORS:
        pred, r, why = predictions.get(e, (None, None, "not_run"))
        if pred is None or r is None:
            res.append(ShadowResult(e, f"not_measurable:{why}"))
        else:
            res.append(_score(e, pred, new, fetched, changed, r))
    return res


def write_rows(conn: sqlite3.Connection, ts_utc: str, job: Optional[str], variant: str, symbol: str,
               pattern: str, results: Sequence[ShadowResult]) -> None:
    """Insert one row per estimator (the caller owns the transaction)."""
    conn.execute(DDL)
    conn.executemany(
        "INSERT INTO eod_rescale_shadow (ts_utc, job, variant, symbol, pattern, estimator, status, n_bars, "
        "n_exact_close, n_exact_ohlc, n_missing, max_abs_cents, r_estimate, first_diff_date, overlap_exact, "
        "detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(ts_utc, job, variant, symbol, pattern, r.estimator, r.status, r.n_bars, r.n_exact_close,
          r.n_exact_ohlc, r.n_missing, r.max_abs_cents, r.r_estimate, r.first_diff_date,
          1 if r.overlap_exact else 0, r.detail) for r in results])


def report(conn: sqlite3.Connection, since: Optional[str] = None) -> Dict[str, Any]:
    """The phase-2 summary, read-only. An event "reproduces exactly" when every
    stored bar matched to the cent on all four prices and none went missing.
    ``unsafe_misses`` counts events whose overlap matched but whose history did
    not: the ones a phase-3 overlap gate would NOT have caught."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='eod_rescale_shadow'"
                    ).fetchone() is None:
        return {"events": 0, "by_estimator": {}, "note": "no shadow rows yet"}
    rows = conn.execute(
        "SELECT symbol, ts_utc, pattern, estimator, status, n_bars, n_exact_ohlc, n_missing, overlap_exact, "
        "max_abs_cents FROM eod_rescale_shadow WHERE ? IS NULL OR ts_utc >= ?", (since, since)).fetchall()
    events = {(r[0], r[1]) for r in rows}
    by: Dict[str, Dict[str, Any]] = {}
    for sym, ts, pattern, est, status, n, n_ohlc, n_miss, ov, mx in rows:
        d = by.setdefault(est, {"events": 0, "measured": 0, "exact": 0, "unsafe_misses": 0,
                                "caught_misses": 0, "not_measurable": {}, "by_pattern": {}})
        d["events"] += 1
        pat = d["by_pattern"].setdefault(pattern, {"events": 0, "exact": 0})
        pat["events"] += 1
        if status != "measured":
            reason = status.split(":", 1)[-1]
            d["not_measurable"][reason] = d["not_measurable"].get(reason, 0) + 1
            continue
        d["measured"] += 1
        exact = n > 0 and n_ohlc == n and n_miss == 0
        if exact:
            d["exact"] += 1
            pat["exact"] += 1
        elif ov:
            d["unsafe_misses"] += 1
        else:
            d["caught_misses"] += 1
    for d in by.values():
        d["exact_share_of_events"] = (d["exact"] / d["events"]) if d["events"] else None
        # The dividend-rescale signature is ``every_bar``; the other patterns are
        # late revisions or mid-history corrections that full refetch keeps
        # handling. The phase-2 rule reads this share (batch review 30 br006).
        eb = d["by_pattern"].get("every_bar")
        d["every_bar_exact_share"] = (eb["exact"] / eb["events"]) if eb and eb["events"] else None
    return {"events": len(events), "since": since, "by_estimator": by}


def report_text(rep: Dict[str, Any]) -> str:
    if not rep.get("events"):
        return rep.get("note") or "no shadow rows yet"
    lines = [f"dividend-rescale shadow: {rep['events']} refetch events"
             + (f" since {rep['since']}" if rep.get("since") else "")]
    for est, d in sorted(rep["by_estimator"].items()):
        share = d["exact_share_of_events"]
        eb = d.get("every_bar_exact_share")
        lines.append(f"  {est}: every_bar (dividend rescale) exact {'n/a' if eb is None else f'{eb:.1%}'}; "
                     f"all events exact {d['exact']}/{d['events']} "
                     f"({'n/a' if share is None else f'{share:.1%}'}); misses the overlap caught "
                     f"{d['caught_misses']}, misses it would NOT catch {d['unsafe_misses']}; "
                     f"not measurable {json.dumps(d['not_measurable'], sort_keys=True)}")
        for pat, p in sorted(d["by_pattern"].items()):
            lines.append(f"      pattern {pat}: exact {p['exact']}/{p['events']}")
    return "\n".join(lines)


def as_dicts(results: Sequence[ShadowResult]) -> List[Dict[str, Any]]:
    return [asdict(r) for r in results]
