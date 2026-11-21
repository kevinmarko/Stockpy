"""Point-in-time replay of the dynamic signal-weight scheme (Workstream C).

Plan: ``.claude/dynamic_signal_weights_implementation_plan.md`` section 5.

Pure functions (no I/O, no network, no settings) used by
``scripts/refresh_validations.py::signal_replay_weighting_family``:

* :func:`combine_scores` -- recombine a persisted per-module RAW score panel
  into the aggregator's 0-100 score under ANY weight vector (a static dict or
  a per-date frame), so the expensive per-(date, ticker) ``aggregate()`` replay
  runs once. ``score = 50 + sum(raw x weight)``, clipped to [0, 100], exactly
  the aggregator's arithmetic; a missing/non-finite module score contributes 0
  (the aggregator's non-finite guard), and the aggregator's two overrides (the
  core-input coverage floor and the per-(ticker, date) dead-letter) are carried
  as an explicit override frame.
* :func:`build_dynamic_schedule` -- the point-in-time IC-driven multiplier
  schedule. For each replay date ``d`` the evidence is what
  ``signals.dynamic_weights.module_ic_stats(panel, closes, as_of=d)`` returns
  (panel rows and closes after ``d`` are never read; the daily ICs are computed
  once with the engine's own arithmetic, not once per date), then the engine's own
  ``compute_weight_multipliers``, then the engine's EMA (``EMA_ALPHA``, seeded
  with the first proposal exactly as the engine seeds with no prior state).
  Nothing here reimplements the IC or the multiplier math.
* :func:`top_half_book` -- the same equal-weight top-half, SPY-SMA200-gated
  book as ``_build_signal_replay_adapter``, with the per-day turnover it
  trades so a measured cost can be charged.

Gate prior in the replay: the engine's gate prior (a module's deployability
verdict) cannot be reconstructed point-in-time -- it is the verdict of a
validation run on data that includes the future. The replay therefore feeds the
engine a NEUTRAL gate (``verdict="deployable"``, factor 1.0, no proxy) so the
multiplier is driven by live IC alone; the engine's ``unknown`` verdict would
instead apply a constant 0.75 down-weight to every module and confound the
test. This validates the IC-only schedule, not the gate prior.
"""
from __future__ import annotations

import logging
from typing import Dict, Iterable, List, Mapping, Optional, Union

import numpy as np
import pandas as pd

from signals.dynamic_weights import (
    EMA_ALPHA,
    MAX_MULTIPLIER,
    MIN_CROSS_SECTION,
    _base_ic_record,
    _fill_ic_record,
    _forward_returns,
    _normalize_closes,
    _rank_ic_rows,
    _usable_closes,
    compute_weight_multipliers,
)

logger = logging.getLogger(__name__)

__all__ = [
    "NEUTRAL_GATE",
    "combine_scores",
    "build_dynamic_schedule",
    "top_half_book",
    "apply_schedule_to_weights",
]

#: The replay's neutral gate evidence (factor 1.0): see the module docstring.
NEUTRAL_GATE: Dict[str, object] = {"verdict": "deployable", "proxy": False}

#: Matured-day slack kept in each per-date panel slice, beyond ``window + horizon``.
_SLICE_SLACK = 5

Weights = Union[Mapping[str, float], pd.DataFrame]


def _weight_at(weights: Weights, module: str, index: pd.Index) -> Union[float, pd.Series]:
    if isinstance(weights, pd.DataFrame):
        if module not in weights.columns:
            return 0.0
        return weights[module].reindex(index).astype(float).fillna(0.0).to_numpy()[:, None]
    w = weights.get(module, 0.0)
    try:
        w = float(w)
    except (TypeError, ValueError):
        return 0.0
    return w if np.isfinite(w) else 0.0


def combine_scores(
    module_raw: Mapping[str, pd.DataFrame],
    weights: Weights,
    *,
    valid: Optional[pd.DataFrame] = None,
    override: Optional[pd.DataFrame] = None,
) -> pd.DataFrame:
    """The aggregator's ``final_score`` (dates x tickers) under ``weights``.

    ``module_raw[m]`` is a wide frame (replay dates x tickers) of module ``m``'s
    raw ``SignalOutput.score``, NaN where the module was inactive in the regime,
    disabled, non-finite, or the close was missing. ``weights`` is a
    ``{module: weight}`` dict (static) or a frame (dates x modules). ``valid``
    (bool frame) marks where the ticker had a close that day -- NaN is returned
    elsewhere (the replay's NaN-close rows). ``override`` holds the aggregator's
    forced scores (coverage floor value, dead-letter 50.0) where not NaN.
    """
    if not module_raw:
        raise ValueError("combine_scores: empty module panel")
    first = next(iter(module_raw.values()))
    index, columns = first.index, first.columns
    total = np.zeros(first.shape, dtype=float)
    for module, frame in module_raw.items():
        w = _weight_at(weights, module, index)
        if isinstance(w, float) and w == 0.0:
            continue
        raw = frame.reindex(index=index, columns=columns).to_numpy(dtype=float)
        total += np.where(np.isfinite(raw), raw, 0.0) * w
    score = np.clip(50.0 + total, 0.0, 100.0)
    out = pd.DataFrame(score, index=index, columns=columns)
    if override is not None:
        ov = override.reindex(index=index, columns=columns)
        out = out.where(ov.isna(), ov)
    if valid is not None:
        out = out.where(valid.reindex(index=index, columns=columns).fillna(False).astype(bool))
    return out


def _long_slice(module_raw: Mapping[str, pd.DataFrame], lo: int, hi: int) -> pd.DataFrame:
    # No longer used by build_dynamic_schedule (precomputed ICs since
    # 2026-11-21); kept because tests/test_signal_replay_weighting_family.py's
    # _reference_schedule (the equivalence reference) slices the panel with it.
    parts: List[pd.DataFrame] = []
    for module, frame in module_raw.items():
        sub = frame.iloc[lo:hi]
        arr = sub.to_numpy(dtype=float)
        rows, cols = np.nonzero(np.isfinite(arr))
        if rows.size == 0:
            continue
        parts.append(pd.DataFrame({
            "trading_date": sub.index[rows],
            "symbol": sub.columns[cols].astype(str),
            "module": module,
            "raw_score": arr[rows, cols],
        }))
    if not parts:
        return pd.DataFrame(columns=["trading_date", "symbol", "module", "raw_score"])
    return pd.concat(parts, ignore_index=True)


def _precompute_daily_ic(
    module_raw: Mapping[str, pd.DataFrame],
    usable: pd.DataFrame,
    horizon: int,
    min_cross_section: int,
) -> Dict[str, Dict[str, np.ndarray]]:
    """Every module's daily rank IC, computed ONCE over the full history.

    A panel day's IC depends only on that day's scores and its forward return
    to the ``horizon``-th later usable close, so it is the same for every later
    ``as_of``; only WHICH days have matured by ``as_of`` changes. Per module:
    ``rp`` (replay positions of the days with a finite score that are also
    usable-close days), ``upos`` (their usable-close row), ``ic``. Plus
    ``has_rows``: replay positions with any finite score (``unavailable``).
    Arithmetic is ``signals.dynamic_weights._rank_ic_rows``, the live path's.
    """
    fwd = _forward_returns(usable, horizon)
    u_index = usable.index
    out: Dict[str, Dict[str, np.ndarray]] = {}
    for module, frame in module_raw.items():
        S = frame.copy()
        S.index = pd.DatetimeIndex(pd.to_datetime(S.index)).normalize()
        S.columns = [str(c).upper() for c in S.columns]
        S = S.astype(float)
        S = S.where(np.isfinite(S))
        has = S.notna().any(axis=1).to_numpy()
        rp_all = np.flatnonzero(has)
        upos_all = u_index.get_indexer(S.index[rp_all])
        keep = upos_all >= 0
        rp, upos = rp_all[keep], upos_all[keep]
        if rp.size:
            Sd = S.iloc[rp]
            Fd = fwd.reindex(index=Sd.index, columns=Sd.columns)
            ic = _rank_ic_rows(Sd, Fd, min_cross_section).to_numpy(dtype=float)
        else:
            ic = np.empty(0, dtype=float)
        out[module] = {"rp": rp, "upos": upos, "ic": ic, "has_rows": np.cumsum(has)}
    return out


def build_dynamic_schedule(
    module_raw: Mapping[str, pd.DataFrame],
    closes: pd.DataFrame,
    base_weights: Mapping[str, float],
    *,
    disabled: Iterable[str] = (),
    horizon: int = 10,
    window: int = 60,
    min_multiplier: float = 0.25,
    max_multiplier: float = MAX_MULTIPLIER,
    ema_alpha: float = EMA_ALPHA,
    dates: Optional[pd.DatetimeIndex] = None,
    min_cross_section: int = MIN_CROSS_SECTION,
) -> pd.DataFrame:
    """Smoothed multiplier per module for every replay date (dates x modules).

    Point-in-time: the row for date ``d`` uses panel days dated ``<= d`` whose
    ``horizon``-th later usable close is dated ``<= d`` only. It reproduces, per
    date, ``module_ic_stats`` on the last ``window + horizon + 5`` replay dates
    up to ``d`` (panel slice and closes from that slice's first date), but the
    daily ICs are computed once (:func:`_precompute_daily_ic`) instead of
    ~``window`` times each; the record, the multipliers and the EMA are the
    engine's own code. Equivalence with the per-date recomputation is pinned by
    ``tests/test_signal_replay_weighting_family.py`` (``_reference_schedule``).
    """
    horizon = int(horizon)
    window = int(window)
    modules = list(base_weights)
    disabled = list(disabled or ())
    first = next(iter(module_raw.values()))
    all_dates = pd.DatetimeIndex(first.index)
    # Replay positions (lo, i) index every module frame, so the frames must
    # share one index; fail closed rather than read the wrong days.
    for m, f in module_raw.items():
        if not pd.DatetimeIndex(f.index).equals(all_dates):
            raise ValueError(f"build_dynamic_schedule: module {m!r} frame index differs from the panel's")
    all_norm = all_dates.normalize()
    # Dates are compared normalized below; the per-date recomputation this
    # replaced sliced raw labels, which only agrees for midnight daily dates.
    if not all_norm.equals(all_dates) or getattr(all_dates, "tz", None) is not None:
        raise ValueError("build_dynamic_schedule: panel dates must be tz-naive midnight dates")
    _cidx = pd.DatetimeIndex(pd.to_datetime(closes.index)) if len(closes.index) else pd.DatetimeIndex([])
    if getattr(_cidx, "tz", None) is not None or not _cidx.normalize().equals(_cidx):
        raise ValueError("build_dynamic_schedule: closes index must be tz-naive midnight dates")
    if dates is None:
        dates = all_dates
    pos = {d: i for i, d in enumerate(all_dates)}
    span = window + horizon + _SLICE_SLACK

    raw_norm = _normalize_closes(closes)
    raw_idx = raw_norm.index
    usable = _usable_closes(closes, None, min_cross_section)
    u_idx = usable.index
    pre = _precompute_daily_ic(
        {m: f for m, f in module_raw.items() if m in base_weights}, usable, horizon, min_cross_section,
    )

    mult_rows: Dict[pd.Timestamp, Dict[str, float]] = {}
    prior: Dict[str, float] = {}
    for d in dates:
        i = pos[d]
        lo = max(0, i + 1 - span)
        lo_day, d_day = all_norm[lo], pd.Timestamp(d).normalize()
        # closes window [lo_day, d_day] (the reference's closes.loc[lo:d], cut to as_of)
        raw_n = int(raw_idx.searchsorted(d_day, side="right") - raw_idx.searchsorted(lo_day, side="left"))
        a = int(u_idx.searchsorted(lo_day, side="left"))
        b = int(u_idx.searchsorted(d_day, side="right")) - 1
        n_usable = max(0, b - a + 1)
        thin_only = raw_n > 0 and n_usable == 0
        ic_stats: Dict[str, Dict[str, object]] = {}
        for m in modules:
            rec = _base_ic_record(horizon, window)
            p = pre.get(m)
            has = p["has_rows"] if p is not None else None
            n_rows = 0 if has is None else int(has[i] - (has[lo - 1] if lo > 0 else 0))
            if n_rows == 0:
                rec["status"] = "unavailable"
                ic_stats[m] = rec
                continue
            sel = np.empty(0, dtype=int)
            if n_usable > horizon:
                rp, upos = p["rp"], p["upos"]
                j0 = int(np.searchsorted(rp, lo, side="left"))
                j1 = int(np.searchsorted(rp, i, side="right"))
                sel = np.arange(j0, j1)
                sel = sel[upos[sel] <= b - horizon]
            if sel.size == 0:
                rec.update(status="undefined" if thin_only else "immature",
                           n_days=0, n_eff=0.0, n_matured_days=0, n_undefined_days=0)
                ic_stats[m] = rec
                continue
            ic = pd.Series(p["ic"][sel], index=all_dates[p["rp"][sel]])
            ic_stats[m] = _fill_ic_record(rec, ic, window, horizon)
        evidence = {m: {"gate": dict(NEUTRAL_GATE), "ic": ic_stats.get(m) or {}} for m in modules}
        proposed = compute_weight_multipliers(
            evidence, base_weights, disabled=disabled,
            min_multiplier=min_multiplier, max_multiplier=max_multiplier,
        )
        row: Dict[str, float] = {}
        for m in modules:
            rec = proposed[m]
            raw = float(rec["multiplier"])
            if rec["pinned"]:
                sm = 1.0
            else:
                p_ = prior.get(m)
                sm = raw if p_ is None else ema_alpha * raw + (1.0 - ema_alpha) * p_
                sm = max(min_multiplier, min(max_multiplier, sm))
            row[m] = float(sm)
        prior = row
        mult_rows[d] = row
    return pd.DataFrame.from_dict(mult_rows, orient="index", columns=modules).reindex(dates)


def apply_schedule_to_weights(base_weights: Mapping[str, float], schedule: pd.DataFrame) -> pd.DataFrame:
    """Per-date weights = base weight x smoothed multiplier (dates x modules)."""
    cols = {m: schedule[m] * float(base_weights[m]) for m in schedule.columns if m in base_weights}
    return pd.DataFrame(cols, index=schedule.index)


def top_half_book(
    scores: pd.DataFrame,
    rets: pd.DataFrame,
    spy_close: pd.Series,
) -> Dict[str, pd.DataFrame | pd.Series]:
    """Equal-weight top-half book on a score panel, SPY-SMA200 gated.

    The arithmetic of ``_build_signal_replay_adapter`` (rank >= 0.5, one-day
    lag, cash after a SPY close below its 200-day SMA). Returns gross daily
    returns, the effective weights held each day and the day's turnover
    (``sum |w_t - w_{t-1}|``, going to cash counts as selling everything).
    """
    score_df = (scores - 50.0) / 50.0
    weights = score_df.rank(axis=1, pct=True).ge(0.5).astype(float)
    weights = weights.div(weights.sum(axis=1).replace(0.0, np.nan), axis=0).fillna(0.0)
    held = weights.shift(1)
    gross = (held * rets).sum(axis=1).fillna(0.0)
    spy_sma200 = spy_close.rolling(window=200).mean()
    uptrend = (spy_close > spy_sma200).shift(1, fill_value=False)
    trend_gate = uptrend.reindex(score_df.index, fill_value=False)
    gross = gross.where(trend_gate, 0.0)
    eff = held.fillna(0.0).where(trend_gate, 0.0)
    turnover = eff.diff().abs().sum(axis=1)
    if len(turnover):
        turnover.iloc[0] = float(eff.iloc[0].abs().sum())
    return {"gross": gross, "effective_weights": eff, "turnover": turnover}
