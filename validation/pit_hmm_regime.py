"""
InvestYo Quant Platform - Point-in-time HMM regime series (validation only)
============================================================================
Replays the live HMM regime second opinion (``regime/hmm_regime.py``, wired in
``macro_engine.py::MacroEngine.compute_hmm_risk_on_probability``) one trading
day at a time, so a backtest can see the regime reading the daemon WOULD have
had on each historical date. Nothing in the live pipeline imports this module.

WHAT IT MIRRORS (and how)
-------------------------
* **Same features.** ``regime.hmm_regime.build_feature_matrix`` on SPY closes
  plus FRED VIXCLS / T10Y2Y (and BAMLH0A0HYM2 / T10YIE / the vol-term spread /
  standardization only when the same ``settings.HMM_*`` flags production reads
  are on). The macro series are combined into one frame first, as
  ``compute_hmm_risk_on_probability`` does.
* **Same trailing window.** The daemon hands the HMM ``ctx.tech_raw["SPY"]``,
  which ``DataEngine.fetch_technical_raw_cached`` serves from
  ``HistoricalStore.get_bars_bulk(lookback_days=serving_lookback_days())``:
  the trailing ``BARS_BACKFILL_DAYS`` CALENDAR days of SPY bars, never fewer
  than 450 (``data/bars_window.py``, since 2026-12-21) (the store's
  ``_bars_lookback_cutoff``: ``date >= now - N days``). The macro history is
  not trimmed, so the SPY window bounds the feature frame. Here, for decision
  date ``t``, the SPY window is ``[t - N days, t]`` and the features are built
  from that window alone (so the 20-day realized-vol warm-up is dropped inside
  each window exactly as it is live). ``N`` defaults to
  ``data.bars_window.serving_lookback_days()`` (``BARS_BACKFILL_DAYS``, field
  default 504, never below 450).
* **Refit cadence, cold refits.** One ``HMMRegimeDetector`` is handed
  each date's window in date order; ``fit()``'s own gate refits only when
  ``retrain_freq_days`` calendar days have passed since the last fit, so each
  fit sees only rows <= the refit date. Each refit starts EM COLD (default
  ``warm_start_refits=False``): live, ``fit()`` warm-starts from the previous
  fit only within one daemon process, and each process starts with a fresh
  detector (``macro_engine``). Restart frequency is not measured anywhere; on
  2026-11-20 alone the daemon restarted at 09:23, 09:57, 10:57 and 12:10 ET,
  so live fits are assumed to be cold or short warm chains. A single warm
  chain over 20 years is NOT what live runs:
  measured on the 2026-11-20 run it locked into one degenerate solution from
  2005-06 on (raw label "bear", P(bull) = 0 on every date 2006-2026), while
  cold fits on 40 sampled dates read bull/sideways/bear 13/11/16 with
  P(bull) >= 0.2 on 35% of them. ``warm_start_refits=True`` keeps the old
  single-chain behavior for comparison. Detector settings come from
  ``settings.HMM_*`` with the class's default seed (``random_state=42``), so
  the series is deterministic.
* **Same read-outs.** The raw value is ``predict_proba(window)``'s
  ``risk_on_probability`` (variance labels, last row) -- today's live measure
  with ``HMM_REGIME_CALIBRATION_ENABLED`` off. The calibrated value is
  ``calibrated_regime(window, T, k, w)`` (mean-risk tiers, forward-only
  filter, k-session mean; None when the labels are ambiguous) for each
  requested ``(T, k)`` cell. Standardized features are refused for the
  calibrated reading, as ``macro_engine`` refuses them.
* **Fewer than ``HMM_MIN_FIT_ROWS`` (100) feature rows, or a failed fit, gives
  no reading** (NaN / None), as production returns None.

DISCLOSED DIFFERENCES FROM LIVE
-------------------------------
* One reading per completed session (the daemon runs hourly and, with the
  calibration flag off, its raw path can include today's partial bar).
* Every refit is cold; live, refits inside one long-running daemon process
  warm-start from the previous fit.
* Fit dates sit on a fixed 7-day grid from the first reading; live, each
  daemon start fits immediately, so live fit dates are off that grid and a
  live fit's window can differ from the replay's by up to 6 days.
* **FRED publication lag.** FRED posts its daily series (VIXCLS, T10Y2Y,
  BAMLH0A0HYM2) one to two business days behind (``data_engine.py``'s
  staleness notes), and ``build_feature_matrix`` drops SPY rows with no VIX,
  so live the HMM's last feature row is t-1 or t-2. The replay therefore only
  uses macro observations dated <= the SPY session ``macro_lag_sessions``
  sessions before t (default ``DEFAULT_MACRO_LAG_SESSIONS`` = 1); the SPY rows
  after that date then drop out of the features exactly as they do live.
  ``macro_lag_sessions=0`` would use VIX for t at t's close, which live never
  sees before the next session's open; the replay reports a lag-0 / lag-2
  sensitivity for V0 and N.

CACHE
-----
Results are cached under ``settings.LOCAL_DATA_ROOT / "cache" / "pit_hmm"``,
keyed by a sha256 of (input data fingerprint, detector settings, cells, w,
window, date range, module version). Files are written atomically (temp file
+ ``os.replace``). A synthetic-data replay must pass ``cache=False``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# Bump when the series' construction changes, so old cache files are ignored.
PIT_HMM_CACHE_VERSION = 5  # 2: cold refits (warm_start_refits); 3: transition_floor; 4: credit_spread_series;
                           # 5: p_bull / p_sideways per cell (the ensemble combines them)

# Mirrors macro_engine.MacroEngine.HMM_MIN_FIT_ROWS (a class attribute there;
# copied here so this module does not import macro_engine and its data stack).
HMM_MIN_FIT_ROWS = 100

# FRED daily series post 1-2 business days behind; 1 session is the
# conservative-but-typical default (a lag-0/lag-2 sensitivity is reported).
DEFAULT_MACRO_LAG_SESSIONS = 1

# PR C's pre-registered calibration grid: T in {1, 5, 20} x k in {1, 5}, w = 0.5.
DEFAULT_CALIBRATION_GRID: Tuple[Tuple[float, int], ...] = (
    (1.0, 1), (1.0, 5), (5.0, 1), (5.0, 5), (20.0, 1), (20.0, 5),
)
PRE_REGISTERED_SIDEWAYS_WEIGHT = 0.5

_CAL_FIELDS = ("risk_on", "risk_score", "p_bear", "p_bull", "p_sideways", "label", "ambiguous")


def cell_key(temperature: float, smoothing_sessions: int) -> str:
    """Column-safe name for a (T, k) cell, e.g. ``T5_k1`` or ``T2.5_k3``."""
    t = float(temperature)
    t_txt = str(int(t)) if t.is_integer() else repr(t)
    return f"T{t_txt}_k{int(smoothing_sessions)}"


def cal_column(temperature: float, smoothing_sessions: int, field: str) -> str:
    """Column name of one calibrated field for one cell."""
    return f"cal_{cell_key(temperature, smoothing_sessions)}_{field}"


def _serving_window_days() -> int:
    """The calendar-day SPY window production serves (data/bars_window.py)."""
    from data.bars_window import serving_lookback_days

    return serving_lookback_days()


@dataclass(frozen=True)
class PitHmmConfig:
    """Detector + feature settings for the replay (production's by default)."""

    n_states: int = 3
    covariance_type: str = "diag"
    n_iter: int = 150
    tol: float = 1e-4
    n_inits: int = 1
    retrain_freq_days: int = 7
    random_state: int = 42
    credit_spread_feature: bool = False
    # FRED id of the credit spread (production's HMM_CREDIT_SPREAD_SERIES);
    # read only while credit_spread_feature. In asdict(config), so in the
    # cache key.
    credit_spread_series: str = "BAMLH0A0HYM2"
    inflation_feature: bool = False
    vol_term_spread_feature: bool = False
    standardize_features: bool = False
    window_calendar_days: int = 504
    min_fit_rows: int = HMM_MIN_FIT_ROWS
    macro_lag_sessions: int = DEFAULT_MACRO_LAG_SESSIONS
    # False: every refit starts EM cold (the live daemon's usual case, see the
    # module docstring). True: one warm-started chain from the first date.
    warm_start_refits: bool = False
    # The calibrated cells' transition floor (production's
    # HMM_CALIBRATION_TRANSITION_FLOOR), applied to every (T, k) cell. 0.0 =
    # the fitted transition matrix. In asdict(config), so in the cache key.
    transition_floor: float = 0.0
    # The fit ensemble (production's HMM_ENSEMBLE_SEEDS x
    # HMM_ENSEMBLE_WINDOW_DAYS), read only by build_pit_hmm_ensemble_series.
    # Empty = one fit (random_state, window_calendar_days). Each member is run
    # with these cleared, so a member's cache entry does not depend on which
    # ensemble it belongs to.
    ensemble_seeds: Tuple[int, ...] = ()
    ensemble_window_days: Tuple[int, ...] = ()

    @classmethod
    def from_settings(cls, **overrides: Any) -> "PitHmmConfig":
        """Production's values (``settings.HMM_*`` and ``BARS_BACKFILL_DAYS``)."""
        from settings import settings as s

        values = dict(
            n_states=int(s.HMM_N_STATES),
            covariance_type=str(s.HMM_COVARIANCE_TYPE),
            n_iter=int(s.HMM_N_ITER),
            tol=float(s.HMM_TOL),
            n_inits=int(s.HMM_N_INITS),
            retrain_freq_days=int(s.HMM_RETRAIN_FREQ_DAYS),
            credit_spread_feature=bool(s.HMM_CREDIT_SPREAD_FEATURE_ENABLED),
            credit_spread_series=str(s.HMM_CREDIT_SPREAD_SERIES),
            inflation_feature=bool(getattr(s, "HMM_INFLATION_FEATURE_ENABLED", False)),
            vol_term_spread_feature=bool(s.HMM_VOL_TERM_SPREAD_FEATURE_ENABLED),
            standardize_features=bool(s.HMM_STANDARDIZE_FEATURES_ENABLED),
            # The window the daemon actually serves (BARS_BACKFILL_DAYS,
            # floored at 450 since 2026-12-21: data/bars_window.py).
            window_calendar_days=_serving_window_days(),
            transition_floor=float(s.HMM_CALIBRATION_TRANSITION_FLOOR),
            ensemble_seeds=tuple(int(x) for x in s.HMM_ENSEMBLE_SEEDS),
            ensemble_window_days=tuple(int(x) for x in s.HMM_ENSEMBLE_WINDOW_DAYS),
        )
        values.update(overrides)
        return cls(**values)


def credit_input_id(credit_spread_feature: bool, credit_spread_series: Any) -> str:
    """See ``regime.hmm_regime.credit_input_id`` (the one definition)."""
    from regime.hmm_regime import credit_input_id as _cid

    return _cid(credit_spread_feature, credit_spread_series)


def required_macro_series(config: PitHmmConfig) -> List[str]:
    """FRED series ids the replay needs under ``config`` (production's set)."""
    ids = ["VIXCLS", "T10Y2Y"]
    if config.credit_spread_feature:
        ids.append(config.credit_spread_series)
    if config.inflation_feature:
        ids.append("T10YIE")
    return ids


def _normalize_series(s: Optional[pd.Series]) -> pd.Series:
    if s is None:
        return pd.Series(dtype=float)
    s = pd.Series(s).dropna()
    if s.empty:
        return s.astype(float)
    idx = pd.DatetimeIndex(s.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    out = pd.Series(s.to_numpy(dtype=float), index=idx.normalize())
    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out


def _fingerprint(series: Mapping[str, pd.Series]) -> str:
    h = hashlib.sha256()
    for name in sorted(series):
        s = series[name]
        h.update(name.encode("utf-8"))
        h.update(np.asarray(s.index.asi8, dtype=np.int64).tobytes())
        h.update(np.asarray(s.to_numpy(dtype=float), dtype=np.float64).tobytes())
    return h.hexdigest()


def cache_key(
    spy_close: pd.Series,
    macro: Mapping[str, pd.Series],
    *,
    config: PitHmmConfig,
    cells: Sequence[Tuple[float, int]],
    sideways_weight: float,
    start: Optional[pd.Timestamp],
    end: Optional[pd.Timestamp],
) -> str:
    """sha256 over everything the series depends on (data, settings incl. the
    macro lag, cells, w, window, date range, this module's version, the
    ``regime/hmm_regime.py`` source and the hmmlearn version)."""
    data = {"SPY": _normalize_series(spy_close)}
    for sid in required_macro_series(config):
        data[sid] = _normalize_series(macro.get(sid))
    payload = {
        "version": PIT_HMM_CACHE_VERSION,
        "detector_code": _detector_code_fingerprint(),
        "data": _fingerprint(data),
        "config": asdict(config),
        "cells": [[float(t), int(k)] for t, k in cells],
        "sideways_weight": float(sideways_weight),
        "start": None if start is None else pd.Timestamp(start).date().isoformat(),
        "end": None if end is None else pd.Timestamp(end).date().isoformat(),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _detector_code_fingerprint() -> str:
    """sha256 of ``regime/hmm_regime.py``'s source + the hmmlearn version, so
    a change to the detector code or the library invalidates the cache."""
    import hmmlearn

    import regime.hmm_regime as hr

    h = hashlib.sha256()
    try:
        h.update(Path(hr.__file__).read_bytes())
    except OSError:  # unreadable source: never reuse a cache we cannot tie to it
        h.update(os.urandom(16))
    h.update(str(getattr(hmmlearn, "__version__", "unknown")).encode("utf-8"))
    return h.hexdigest()


def default_cache_dir() -> Path:
    from settings import settings as s

    return Path(s.LOCAL_DATA_ROOT) / "cache" / "pit_hmm"


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_cache(cache_dir: Path, key: str, frame: pd.DataFrame, meta: Dict[str, Any]) -> None:
    import io

    buf = io.BytesIO()
    frame.to_parquet(buf)
    _atomic_write_bytes(cache_dir / f"{key}.parquet", buf.getvalue())
    _atomic_write_bytes(cache_dir / f"{key}.json", json.dumps(meta, indent=2, default=str).encode("utf-8"))


def _read_cache(cache_dir: Path, key: str) -> Optional[pd.DataFrame]:
    path = cache_dir / f"{key}.parquet"
    if not path.is_file():
        return None
    try:
        return pd.read_parquet(path)
    except Exception as exc:  # noqa: BLE001 -- a bad cache file is a miss, never a crash
        logger.warning("pit_hmm_regime: unreadable cache %s (%s); rebuilding.", path, exc)
        return None


def _empty_row(cells: Sequence[Tuple[float, int]]) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "status": None, "n_rows": 0, "features_as_of": None,
        "raw_risk_on": np.nan, "raw_label": None,
        "fit_id": None, "fit_date": None, "refit": False,
        "raw_label_pre_refit": None, "ambiguity_reason": None,
    }
    for t, k in cells:
        row[cal_column(t, k, "risk_on")] = np.nan
        row[cal_column(t, k, "risk_score")] = np.nan
        row[cal_column(t, k, "p_bear")] = np.nan
        row[cal_column(t, k, "p_bull")] = np.nan
        row[cal_column(t, k, "p_sideways")] = np.nan
        row[cal_column(t, k, "label")] = None
        row[cal_column(t, k, "ambiguous")] = None
        row[cal_column(t, k, "label_pre_refit")] = None
    return row


class _FilterMemo:
    """Per-(date, fit) memo of ``detector.filtered_posteriors`` keyed by
    (T, transition_floor).

    ``calibrated_regime`` runs the full forward pass on every call, so the
    six-cell grid would run it six times per date although only three
    temperatures differ. Installed as an INSTANCE attribute that shadows the
    bound method, it returns the very array production's method computed for
    that (window, T): the readings are identical, only the repeat work is
    skipped. ``reset()`` must be called whenever the window or the fit changes.
    """

    def __init__(self, detector) -> None:
        self._orig = type(detector).filtered_posteriors.__get__(detector)
        self._cache: Dict[Tuple[float, float], np.ndarray] = {}
        detector.filtered_posteriors = self  # shadows the class method

    def reset(self) -> None:
        self._cache.clear()

    def __call__(self, features_df: pd.DataFrame, temperature: float = 1.0,
                 transition_floor: float = 0.0) -> np.ndarray:
        key = (float(temperature), float(transition_floor))
        if key not in self._cache:
            self._cache[key] = self._orig(features_df, temperature=temperature,
                                          transition_floor=transition_floor)
        return self._cache[key].copy()


def _calibrated_fields(detector, features: pd.DataFrame, t: float, k: int, w: float,
                       standardized: bool, transition_floor: float = 0.0) -> Dict[str, Any]:
    """One cell's calibrated reading, via production's ``calibrated_regime``.
    Any failure or refusal is a None reading with a reason (fail closed)."""
    if standardized:
        return {"risk_on": np.nan, "risk_score": np.nan, "p_bear": np.nan, "p_bull": np.nan,
                "p_sideways": np.nan, "label": None,
                "ambiguous": None, "reason": "standardized_features_unsupported"}
    try:
        cal = detector.calibrated_regime(features, temperature=t, smoothing_sessions=k, sideways_weight=w,
                                         transition_floor=transition_floor)
    except Exception as exc:  # noqa: BLE001 -- macro_engine turns this into None too
        return {"risk_on": np.nan, "risk_score": np.nan, "p_bear": np.nan, "p_bull": np.nan,
                "p_sideways": np.nan, "label": None,
                "ambiguous": None, "reason": f"calibration_error: {type(exc).__name__}"}
    ro = cal.get("calibrated_risk_on_probability")
    rs = cal.get("risk_score")
    pb = cal.get("p_bear")
    pbu = cal.get("p_bull")
    psi = cal.get("p_sideways")
    return {
        "risk_on": float(ro) if ro is not None else np.nan,
        "risk_score": float(rs) if rs is not None else np.nan,
        "p_bear": float(pb) if pb is not None else np.nan,
        "p_bull": float(pbu) if pbu is not None else np.nan,
        "p_sideways": float(psi) if psi is not None else np.nan,
        "label": cal.get("regime_state_label") if ro is not None else None,
        "ambiguous": bool(cal.get("labels_ambiguous")),
        "reason": cal.get("ambiguity_reason"),
    }


def build_pit_hmm_series(
    spy_close: pd.Series,
    macro: Mapping[str, pd.Series],
    *,
    cells: Iterable[Tuple[float, int]] = DEFAULT_CALIBRATION_GRID,
    sideways_weight: float = PRE_REGISTERED_SIDEWAYS_WEIGHT,
    config: Optional[PitHmmConfig] = None,
    start: Optional[Any] = None,
    end: Optional[Any] = None,
    cache: bool = True,
    cache_dir: Optional[Path] = None,
) -> pd.DataFrame:
    """Point-in-time HMM readings, one row per SPY session in ``[start, end]``.

    Every value in row ``t`` is computed from SPY / macro rows dated <= ``t``
    with the detector as it stood after the ``fit()`` call for ``t`` (which
    itself saw only rows <= ``t``). Sessions before ``start`` are still walked
    (unrecorded) when ``start`` is given, so the fit chain is the same as an
    unbounded run.

    Columns: ``status`` ("ok" or the reason there is no reading), ``n_rows``,
    ``features_as_of`` (last feature row's date; FRED gaps can make it older
    than ``t``), ``raw_risk_on`` (live P(bull)), ``raw_label`` (variance label
    of the dominant state), ``fit_id``, ``fit_date``, ``refit`` (a new fit on
    this date), ``raw_label_pre_refit`` (on refit dates: the previous fit's
    dominant label for the same window, for the relabel rate),
    ``ambiguity_reason`` (mean-risk tiering of the current fit), and per cell
    ``cal_<T..>_<k..>_{risk_on, risk_score, p_bear, p_bull, p_sideways, label,
    ambiguous, label_pre_refit}``.
    """
    from regime.hmm_regime import HMMRegimeDetector, build_feature_matrix

    config = config or PitHmmConfig.from_settings()
    cells = tuple((float(t), int(k)) for t, k in cells)
    w = float(sideways_weight)
    if not (math.isfinite(w) and 0.0 <= w <= 1.0):
        raise ValueError("sideways_weight must be in [0, 1]")

    spy = _normalize_series(spy_close)
    macro_n = {sid: _normalize_series(macro.get(sid)) for sid in required_macro_series(config)}
    start_ts = pd.Timestamp(start).normalize() if start is not None else None
    end_ts = pd.Timestamp(end).normalize() if end is not None else None

    key = None
    if cache:
        key = cache_key(spy, macro_n, config=config, cells=cells, sideways_weight=w,
                        start=start_ts, end=end_ts)
        cache_dir = Path(cache_dir) if cache_dir is not None else default_cache_dir()
        hit = _read_cache(cache_dir, key)
        if hit is not None:
            logger.info("pit_hmm_regime: cache hit %s (%d rows).", key[:12], len(hit))
            return hit

    if spy.empty or macro_n["VIXCLS"].empty or macro_n["T10Y2Y"].empty:
        raise ValueError("build_pit_hmm_series: SPY, VIXCLS and T10Y2Y are all required.")

    # One frame, as compute_hmm_risk_on_probability builds macro_history.
    macro_df = pd.DataFrame({sid: s for sid, s in macro_n.items() if not s.empty})
    macro_dates = macro_df.index

    detector = HMMRegimeDetector(
        n_states=config.n_states,
        retrain_freq_days=config.retrain_freq_days,
        random_state=config.random_state,
        covariance_type=config.covariance_type,
        n_iter=config.n_iter,
        tol=config.tol,
        n_inits=config.n_inits,
    )
    memo = _FilterMemo(detector)
    window = pd.Timedelta(days=int(config.window_calendar_days))
    lag = int(config.macro_lag_sessions)
    if lag < 0:
        raise ValueError("macro_lag_sessions must be >= 0")

    dates = spy.index if end_ts is None else spy.index[spy.index <= end_ts]
    spy_dates = spy.index
    rows: List[Dict[str, Any]] = []
    out_index: List[pd.Timestamp] = []
    for t in dates:
        record = start_ts is None or t >= start_ts
        row = _empty_row(cells)
        lo = spy_dates.searchsorted(t - window, side="left")
        hi = spy_dates.searchsorted(t, side="right")
        spy_win = spy.iloc[lo:hi]
        # FRED publication lag: macro dated <= the session `lag` sessions back.
        cut_pos = hi - 1 - lag
        if cut_pos < 0:
            mac = macro_df.iloc[0:0]
        else:
            m_lo = macro_dates.searchsorted(t - window, side="left")
            m_hi = macro_dates.searchsorted(spy_dates[cut_pos], side="right")
            mac = macro_df.iloc[m_lo:m_hi]
        try:
            features = build_feature_matrix(
                spy_win.to_frame("Close"),
                mac["VIXCLS"],
                mac["T10Y2Y"],
                credit_spread_series=mac.get(config.credit_spread_series) if config.credit_spread_feature else None,
                inflation_expectation_series=mac.get("T10YIE") if config.inflation_feature else None,
                include_vol_term_spread=config.vol_term_spread_feature,
                standardize_features=config.standardize_features,
            )
        except Exception as exc:  # noqa: BLE001 -- no reading, never a crash
            row["status"] = f"feature_matrix_failed: {type(exc).__name__}"
            if record:
                rows.append(row)
                out_index.append(t)
            continue
        row["n_rows"] = int(len(features))
        if len(features) < config.min_fit_rows:
            row["status"] = "insufficient_feature_rows"
            if record:
                rows.append(row)
                out_index.append(t)
            continue
        row["features_as_of"] = pd.Timestamp(features.index[-1]).date().isoformat()

        # Will fit() refit? (Its own gate; recomputed here only to capture the
        # outgoing fit's labels for the relabel rate.)
        last = pd.Timestamp(features.index[-1])
        will_refit = (
            detector.model is not None and detector.last_fit_date is not None
            and (last - detector.last_fit_date).days >= detector.retrain_freq_days
        )
        pre_raw_label = None
        pre_cal_labels: Dict[str, Any] = {}
        memo.reset()  # new window
        if will_refit and record:
            try:
                pre_raw_label = detector.predict_proba(features)["regime_state_label"]
            except Exception:  # noqa: BLE001
                pre_raw_label = None
            for t_, k_ in cells:
                pre_cal_labels[cell_key(t_, k_)] = _calibrated_fields(
                    detector, features, t_, k_, w, config.standardize_features,
                    config.transition_floor)["label"]

        prev_fit_date = detector.last_fit_date
        memo.reset()  # the fit may change below
        if will_refit and not config.warm_start_refits:
            # Cold refit: fit() warm-starts EM from self.model when one exists.
            detector.model = None
        try:
            detector.fit(features)
            raw = detector.predict_proba(features)
        except Exception as exc:  # noqa: BLE001 -- production: None, rules stay primary
            row["status"] = f"fit_predict_failed: {type(exc).__name__}"
            if record:
                rows.append(row)
                out_index.append(t)
            continue
        refit = detector.last_fit_date != prev_fit_date
        row.update({
            "status": "ok",
            "raw_risk_on": float(raw["risk_on_probability"]),
            "raw_label": raw["regime_state_label"],
            "fit_id": detector.fit_id(),
            "fit_date": pd.Timestamp(detector.last_fit_date).date().isoformat(),
            "refit": bool(refit),
            "raw_label_pre_refit": pre_raw_label if refit else None,
        })
        if not record:
            continue
        try:
            row["ambiguity_reason"] = detector.mean_risk_tiering()["ambiguity_reason"]
        except Exception as exc:  # noqa: BLE001
            row["ambiguity_reason"] = f"tiering_error: {type(exc).__name__}"
        for t_, k_ in cells:
            fields = _calibrated_fields(detector, features, t_, k_, w, config.standardize_features,
                                        config.transition_floor)
            for f in _CAL_FIELDS:
                row[cal_column(t_, k_, f)] = fields[f]
            row[cal_column(t_, k_, "label_pre_refit")] = pre_cal_labels.get(cell_key(t_, k_)) if refit else None
        rows.append(row)
        out_index.append(t)

    frame = pd.DataFrame(rows, index=pd.DatetimeIndex(out_index, name="date"))
    if frame.empty:
        frame = pd.DataFrame(columns=list(_empty_row(cells)), index=pd.DatetimeIndex([], name="date"))
    # Parquet-friendly dtypes: object columns that hold bools/None stay object.
    for col in frame.columns:
        if col.endswith("_ambiguous") or col.endswith("label") or col.endswith("_pre_refit") \
                or col in ("status", "fit_id", "fit_date", "features_as_of", "ambiguity_reason"):
            frame[col] = frame[col].astype(object)

    if cache and key is not None:
        try:
            _write_cache(cache_dir, key, frame, {
                "key": key, "version": PIT_HMM_CACHE_VERSION, "config": asdict(config),
                "cells": [list(c) for c in cells], "sideways_weight": w,
                "start": None if start_ts is None else start_ts.date().isoformat(),
                "end": None if end_ts is None else end_ts.date().isoformat(),
                "rows": int(len(frame)),
            })
        except Exception as exc:  # noqa: BLE001 -- the cache is an optimization
            logger.warning("pit_hmm_regime: cache write failed (%s); result not cached.", exc)
    return frame


def ensemble_members(config: PitHmmConfig) -> List[Tuple[int, int]]:
    """(seed, window_days) of every fit in ``config``'s ensemble, the primary
    (seed ``random_state`` if configured, else the first seed; the first
    window) first. No ensemble configured: the one fit
    ``(random_state, window_calendar_days)``."""
    seeds = [int(x) for x in config.ensemble_seeds] or [int(config.random_state)]
    windows = [int(x) for x in config.ensemble_window_days] or [int(config.window_calendar_days)]
    members = [(sd, wd) for sd in seeds for wd in windows]
    primary_seed = int(config.random_state) if int(config.random_state) in seeds else seeds[0]
    primary = (primary_seed, windows[0])
    return [primary] + [m for m in members if m != primary]


def ensemble_id_for(config: PitHmmConfig) -> str:
    """``regime.hmm_regime.ensemble_id`` of ``config``'s ensemble."""
    from regime.hmm_regime import ensemble_id

    members = ensemble_members(config)
    return ensemble_id(sorted({m[0] for m in members}), sorted({m[1] for m in members}))


def build_pit_hmm_ensemble_series(
    spy_close: pd.Series,
    macro: Mapping[str, pd.Series],
    *,
    cells: Iterable[Tuple[float, int]] = DEFAULT_CALIBRATION_GRID,
    sideways_weight: float = PRE_REGISTERED_SIDEWAYS_WEIGHT,
    config: Optional[PitHmmConfig] = None,
    start: Optional[Any] = None,
    end: Optional[Any] = None,
    cache: bool = True,
    cache_dir: Optional[Path] = None,
) -> pd.DataFrame:
    """The replay of production's calibrated reading under the fit ensemble.

    Runs ``build_pit_hmm_series`` once per member (seed x window, each cached
    on its own) and combines every (T, k) cell per date with
    ``regime.hmm_regime.combine_calibrated``, the rule the live path uses: a
    member without an "ok" reading, with ambiguous labels or a non-finite
    reading is excluded, and fewer than a majority of usable members is no
    reading. Each member reads only rows dated <= t, so the combined row does
    too.

    Columns are ``build_pit_hmm_series``'s. The raw columns (``raw_*``,
    ``status``, ``fit_id``, ``refit``, ``*_label_pre_refit``, ...) are the
    primary member's, since live keeps one raw detector; every
    ``cal_*`` value is the ensemble's, plus ``cal_<cell>_members_used``.
    With one member the frame is that member's frame plus ``members_used``.
    """
    from dataclasses import replace

    from regime.hmm_regime import combine_calibrated

    config = config or PitHmmConfig.from_settings()
    cells = tuple((float(t), int(k)) for t, k in cells)
    members = ensemble_members(config)
    frames: List[pd.DataFrame] = []
    for i, (seed, win) in enumerate(members, start=1):
        member_cfg = replace(config, random_state=seed, window_calendar_days=win,
                             ensemble_seeds=(), ensemble_window_days=())
        # One line per member: a full walk-forward refits weekly over the whole
        # history and can take minutes, with nothing else logged meanwhile.
        logger.info("pit_hmm_regime: ensemble member %d/%d (seed %d, %d-day window, macro lag %d): start.",
                    i, len(members), seed, win, int(config.macro_lag_sessions))
        t0 = time.monotonic()
        frames.append(build_pit_hmm_series(
            spy_close, macro, cells=cells, sideways_weight=sideways_weight, config=member_cfg,
            start=start, end=end, cache=cache, cache_dir=cache_dir,
        ))
        logger.info("pit_hmm_regime: ensemble member %d/%d done in %.1f min.",
                    i, len(members), (time.monotonic() - t0) / 60.0)
    out = frames[0].copy()
    if out.empty or not cells:
        for t_, k_ in cells:
            out[cal_column(t_, k_, "members_used")] = pd.Series(dtype=float)
        return out
    aligned = [f.reindex(out.index) for f in frames]
    w = float(sideways_weight)
    for t_, k_ in cells:
        cols = {f: cal_column(t_, k_, f) for f in _CAL_FIELDS}
        vals: Dict[str, List[Any]] = {f: [] for f in _CAL_FIELDS}
        used: List[float] = []
        per_member = [
            (f["status"].tolist(), {fld: f[c].tolist() for fld, c in cols.items()}, f["features_as_of"].tolist())
            for f in aligned
        ]
        for i in range(len(out)):
            readings = []
            for (seed, win), (status, fields, as_of) in zip(members, per_member):
                if status[i] != "ok":
                    readings.append({"seed": seed, "window_days": win, "calibration": None,
                                     "excluded_reason": status[i] or "no_reading"})
                    continue
                ro = fields["risk_on"][i]
                readings.append({"seed": seed, "window_days": win, "excluded_reason": None, "calibration": {
                    "calibrated_risk_on_probability": None if ro is None or not np.isfinite(ro) else float(ro),
                    "p_bull": fields["p_bull"][i], "p_sideways": fields["p_sideways"][i],
                    "p_bear": fields["p_bear"][i],
                    "labels_ambiguous": bool(fields["ambiguous"][i]) if fields["ambiguous"][i] is not None else True,
                    "regime_state_label": fields["label"][i],
                    "sideways_weight": w, "as_of": as_of[i],
                }})
            comb = combine_calibrated(readings)
            ro = comb["calibrated_risk_on_probability"]
            vals["risk_on"].append(np.nan if ro is None else float(ro))
            vals["risk_score"].append(np.nan if comb["risk_score"] is None else float(comb["risk_score"]))
            vals["p_bear"].append(np.nan if comb["p_bear"] is None else float(comb["p_bear"]))
            vals["p_bull"].append(np.nan if comb["p_bull"] is None else float(comb["p_bull"]))
            vals["p_sideways"].append(np.nan if comb["p_sideways"] is None else float(comb["p_sideways"]))
            vals["label"].append(comb["regime_state_label"])
            vals["ambiguous"].append(bool(comb["labels_ambiguous"]))
            used.append(float(comb["members_used"]))
        for fld, c in cols.items():
            out[c] = pd.Series(vals[fld], index=out.index, dtype=object if fld in ("label", "ambiguous") else float)
        out[cal_column(t_, k_, "members_used")] = pd.Series(used, index=out.index, dtype=float)
    return out


def load_macro_from_store(config: Optional[PitHmmConfig] = None) -> Dict[str, pd.Series]:
    """Production's macro history for the HMM, from ``HistoricalStore.get_macro``
    (the same accessor ``compute_hmm_risk_on_probability`` uses; it may top up
    from FRED when its cache is stale, as it does live)."""
    from data.historical_store import HistoricalStore

    config = config or PitHmmConfig.from_settings()
    store = HistoricalStore()
    return {sid: store.get_macro(sid) for sid in required_macro_series(config)}
