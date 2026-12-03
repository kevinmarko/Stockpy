"""Macroeconomic regime detection and gating. Builds the current-snapshot MacroEconomicDTO for the kill switch and computes an HMM risk-on-probability second opinion (via regime/hmm_regime.py) from historical VIX / yield-curve series, degrading to None (never fabricated) when history is insufficient so the statistical second opinion can never crash the primary rules-based pipeline."""

# ==============================================================================
# MODULE: SYSTEMIC MACROECONOMIC & QUANTITATIVE RESEARCH ENGINE
# File: macro_engine.py
# Description: Implements top-down macro risk assessment ("MACRO FREEZE") and
#              the Fama-French 3-Factor regression model for Alpha isolation.
# ==============================================================================

import copy
import functools
import logging
import datetime
import math
from pathlib import Path
from typing import Dict, Any, FrozenSet, Optional, List, Tuple
import numpy as np
import pandas as pd
import statsmodels.api as sm
import pandera.pandas as pa
from pandera.typing import Series, DateTime

# Core project imports
from data_engine import (
    FRED_MAX_OBSERVATION_AGE_DAYS,
    DataEngine,
    _observation_date,
    fred_latest_observation,
    fred_observation_is_stale,
    fred_series,
)
from dto_models import MacroEconomicDTO
from regime.hmm_regime import HMMRegimeDetector, build_feature_matrix

# Try importing pandas_datareader for Fama-French factor loading
try:
    import pandas_datareader.data as web  # type: ignore
    DATA_READER_AVAILABLE = True
except ImportError:
    DATA_READER_AVAILABLE = False

# Set up module logger
logger = logging.getLogger("MacroEngine")
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")


# ==============================================================================
# 1. PANDERA SCHEMA FOR MACRO REGIME VALIDATION
# ==============================================================================
class MacroDataSchema(pa.DataFrameModel):
    """
    Validates top-down economic data output from the "Macro Freeze" / "killSwitch" logic.
    Ensures strict type-safety and logical correctness before system ingestion.
    """
    date: Series[DateTime] = pa.Field(nullable=False)
    yield_curve_10y_2y: Series[float] = pa.Field(nullable=False)
    high_yield_oas: Series[float] = pa.Field(ge=0.0, nullable=False)
    # No lower bound (2026-11-18): FRED's SAHMREALTIME compares the current
    # 3-month average against the minimum of the PREVIOUS 12 months, so it is
    # legitimately negative while unemployment is falling (265 of its 802
    # monthly readings 1959-12..2026-10, incl. 2026-07 -0.03, 2026-08 -0.07).
    # The old ge=0.0 was harmless only because the Sahm read used to return
    # the series' 1960-04 row (0.03); reading the latest value made it a
    # cycle-crashing SchemaError on a real reading. NaN is still rejected
    # (nullable=False).
    sahm_rule_indicator: Series[float] = pa.Field(nullable=False)
    market_regime: Series[str] = pa.Field(isin=["RISK ON", "NEUTRAL", "RECESSION", "CREDIT EVENT"])
    # True when one or more of the FRED series this classification depends on
    # (T10Y2Y / BAMLH0A0HYM2) was absent from the input macro_raw dict for this
    # call -- see macro_killswitch_data_unavailable() below. CONSTRAINT #4/#6:
    # a caller must never let a substituted benign default read as a real
    # "risk on" measurement, so market_regime is forced to "RECESSION" (see
    # run_macro_killswitch) whenever this is True, and that fact is surfaced
    # here rather than silently absorbed into the regime string alone.
    data_unavailable: Series[bool] = pa.Field(nullable=False)

    class Config:
        coerce = True
        strict = True


# Full set of FRED series MacroEconomicDTO.killSwitch's base condition and
# regime classification depend on across every construction site (see
# dto_models.py::MacroEconomicDTO.killSwitch / ::_rules_based_regime).
# CPIAUCSL_YoY / DGS10 feed inflation/real_yield only and are deliberately
# excluded -- this constant answers "is the killswitch safe-gate data
# trustworthy," not "is macro_raw complete." DTO-construction call sites
# (pipeline/advisory_inputs.py, pipeline/production_steps.py) check the full set below; the two
# regime-classification-only keys (T10Y2Y, BAMLH0A0HYM2) are exposed
# separately since run_macro_killswitch never receives VIXCLS as an argument
# and must not be told data is unavailable purely because a key outside its
# own contract wasn't passed in.
REGIME_CRITICAL_MACRO_KEYS = ("T10Y2Y", "BAMLH0A0HYM2")
KILLSWITCH_CRITICAL_MACRO_KEYS = REGIME_CRITICAL_MACRO_KEYS + ("VIXCLS",)


def macro_killswitch_data_unavailable(
    macro_raw: Dict[str, Any],
    keys: Tuple[str, ...] = KILLSWITCH_CRITICAL_MACRO_KEYS,
    fabricated_keys: FrozenSet[str] = frozenset(),
) -> bool:
    """True if any FRED series in *keys* is absent from macro_raw for this
    cycle (default: the full killSwitch-critical set -- T10Y2Y,
    BAMLH0A0HYM2, VIXCLS), OR is present but known-fabricated.

    A caller substituting a benign literal default (e.g. ``.get('VIXCLS',
    15.0)``) in place of a genuinely missing key must not let that read as a
    real "risk on" measurement for a safety-critical gate (CONSTRAINT #4:
    never fabricate; CONSTRAINT #6: fail closed). Callers pass this into
    ``MacroEconomicDTO(..., data_unavailable=...)`` (see dto_models.py), which
    forces ``killSwitch`` and ``market_regime`` to the conservative branch
    when True. ``run_macro_killswitch`` passes ``keys=REGIME_CRITICAL_MACRO_KEYS``
    (T10Y2Y/BAMLH0A0HYM2 only) since it never receives ``VIXCLS`` as an
    argument at all (only ``macro_raw`` plus a separately computed
    ``sahm_rule_val``) -- checking for a key outside that function's own
    contract would make it report "unavailable" unconditionally regardless of
    whether the data it actually uses is present.

    ``fabricated_keys`` closes a gap plain key-presence checking can't see:
    ``data_engine.DataEngine.fetch_macro_raw()``'s hardcoded emergency
    fallback populates EVERY key it's asked for with a benign literal
    constant, so a plain presence check reports "available" even when the
    whole snapshot is fabricated. Callers get this from
    ``DataEngine.fetch_macro_raw_detailed()``'s second return value (or
    ``getattr(de, "last_macro_raw_fabricated_keys", frozenset())`` after a
    plain ``fetch_macro_raw()`` call). Default ``frozenset()`` reproduces
    every pre-existing call site's behavior exactly.

    A value that is present but not a finite number (NaN -- FRED's "."
    missing-observation marker as fredapi parses it, e.g. a market holiday or
    a skipped release --, +/-inf, a non-numeric string, a bool) counts as
    missing too (2026-11-18, #1185 and #1186): every killSwitch /
    ``_rules_based_regime`` comparison against NaN is False, so letting it
    through would fail the gate OPEN as if it were a real calm reading.
    """
    if any(k in fabricated_keys for k in keys):
        return True
    return any(k not in macro_raw or not is_finite_macro_value(macro_raw.get(k)) for k in keys)


def is_finite_macro_value(value: Any) -> bool:
    """True only for a real, finite number (int/float/numpy scalar or a
    numeric string). None, NaN, +/-inf, bools and anything ``float()`` can't
    read are False. Never raises."""
    if value is None or isinstance(value, (bool, np.bool_)):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


#: Monthly UNRATE rows ``sahm_from_unrate`` needs: 3 for the newest 3-month
#: average, plus 12 earlier 3-month averages (each 3 rows) reaching back to
#: t-14.
SAHM_MIN_UNRATE_ROWS = 15

#: Decimal places FRED publishes SAHMREALTIME / SAHMCURRENT with. The
#: computed indicator is rounded to this (2026-11-18 review, F1): UNRATE has
#: one decimal, so a true Sahm of exactly 0.50 comes out of the float
#: arithmetic as 0.49999999999999956 (2001-06, 2003-07, 2024-07) and every
#: ``>= 0.5`` / ``>= 0.6`` threshold read it as below the line -- failing the
#: kill switch open on the very readings it exists for. The true value is
#: always k/30 for an integer k, which is never within float error of a
#: rounding midpoint (x.xx5), so the rounding is unambiguous; on the full
#: 1985-2026 UNRATE history it reproduces FRED's SAHMCURRENT exactly.
SAHM_DECIMALS = 2


def _unrate_on_monthly_grid(unrate: pd.Series) -> pd.Series:
    """``unrate`` as floats, one row per calendar month.

    With a ``DatetimeIndex`` the rows are placed on a contiguous month-start
    grid from the first to the last observed month, so a month with no
    observation (FRED's '.', or a row a cache read dropped) is a NaN row in
    the positional Sahm windows instead of silently stretching them (F8). A
    month observed more than once is ambiguous for a one-row-per-month
    window and becomes NaN too (only that month: the decision is local, so
    it cannot leak into earlier months). Undated rows (NaT) are dropped.

    Any other index (a plain positional series) is taken as already one row
    per month in ascending order, exactly as before the grid existed.
    """
    values = pd.to_numeric(unrate, errors="coerce").astype(float)
    if not isinstance(values.index, pd.DatetimeIndex):
        return values
    index = values.index
    if index.tz is not None:
        index = index.tz_convert(None)
    values = pd.Series(values.to_numpy(), index=index)
    values = values[values.index.notna()]
    if values.empty:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    periods = values.index.to_period("M")
    single = ~periods.duplicated(keep=False)
    monthly = pd.Series(values.to_numpy()[single], index=periods[single])
    grid = pd.period_range(periods.min(), periods.max(), freq="M")
    monthly = monthly.reindex(grid)
    monthly.index = grid.to_timestamp()
    return monthly


def sahm_series_from_unrate(unrate: pd.Series) -> pd.Series:
    """The Sahm Rule recession indicator for EVERY row of a monthly
    unemployment-rate series (FRED ``UNRATE``), rounded to FRED's published
    precision (``SAHM_DECIMALS``).

    3-month moving average of UNRATE minus the minimum of that 3-month
    average over the PREVIOUS 12 months (t-12..t-1), as FRED's SAHMREALTIME
    defines it: ``ma3.shift(1).rolling(window=12).min()`` keeps the current
    month out of its own window (2026-11-18 review fix: the unshifted window
    t-11..t could never go negative and missed a low exactly 12 months back,
    understating a rise).

    Input: a ``DatetimeIndex`` series is first put on a contiguous monthly
    grid (``_unrate_on_monthly_grid``), and the result is indexed by month
    start. Any other index is used positionally (one row per month,
    ascending) and the result keeps that index.

    Each row is NaN -- never 0.0 or another placeholder -- when fewer than
    ``SAHM_MIN_UNRATE_ROWS`` rows end there, or any month in its 15-row
    window is missing or non-finite (an unpublished month, FRED's '.').

    Pure and lookahead-free: row t reads only rows t-14..t, so changing or
    appending later observations never changes an earlier row
    (``tests/test_macro_engine.py`` perturbation test).
    """
    if unrate is None or len(unrate) == 0:
        return pd.Series(dtype=float)
    monthly = _unrate_on_monthly_grid(unrate)
    ma3 = monthly.rolling(window=3).mean()
    # Minimum ma3 over the PREVIOUS 12 months (t-12..t-1).
    min_ma3 = ma3.shift(1).rolling(window=12).min()
    sahm = (ma3 - min_ma3).round(SAHM_DECIMALS)
    return sahm.where(np.isfinite(sahm.to_numpy()))


def sahm_from_unrate(unrate: pd.Series) -> float:
    """The Sahm Rule indicator for the LAST row of ``unrate``: the last value
    of ``sahm_series_from_unrate`` (same grid, rounding and gap rules).

    NaN when the series is empty or that last value is missing; the caller
    decides how NaN fails closed.

    Shared by ``MacroEngine._calculate_sahm_rule_detailed`` (the live UNRATE
    fallback) and ``execution/macro_snapshot.py`` (the HistoricalStore cache
    read, when no fresh published SAHMREALTIME is cached), so both compute
    Sahm the same way.
    """
    series = sahm_series_from_unrate(unrate)
    if series.empty:
        return float("nan")
    last = series.iloc[-1]
    return float(last) if is_finite_macro_value(last) else float("nan")


def _finite_or_placeholder(value: Any, placeholder: float) -> float:
    """``float(value)`` when it is a finite number, else ``placeholder``.

    Only for run_macro_killswitch's output frame, where a missing key has
    always been written as the placeholder with ``data_unavailable=True``
    beside it; a non-finite value is the same case (and a NaN would also
    fail MacroDataSchema's non-null columns and crash the call).
    """
    return float(value) if is_finite_macro_value(value) else placeholder


# ==============================================================================
# 1b. CALIBRATED HMM REGIME HELPERS (settings.HMM_REGIME_CALIBRATION_ENABLED)
# ==============================================================================
HMM_CALIBRATION_SIDECAR_NAME = "hmm_regime_calibration.json"


def hmm_calibration_dto_kwargs(
    hmm_result: Optional[Dict[str, Any]], *, calibration_enabled: bool,
) -> Dict[str, Any]:
    """Extra ``MacroEconomicDTO`` kwargs describing the calibrated HMM reading.

    With ``HMM_REGIME_CALIBRATION_ENABLED`` off this returns ``{}``, so every
    DTO builder constructs its DTO exactly as before. With it on,
    ``hmm_risk_on_probability`` is the calibrated measure, so the DTO also
    carries:

    - ``hmm_calibration_enabled=True``;
    - ``hmm_raw_risk_on_probability`` -- the raw P(bull) kept by
      ``MacroEngine._apply_hmm_calibration`` (None when the HMM produced no
      reading; never 0.0, CONSTRAINT #4);
    - ``hmm_data_as_of`` -- ``calibrated_as_of``, the session the calibrated
      value describes (FRED VIX lags, so it can be older than the last SPY
      bar), or None when unknown. It replaces the SPY last-bar date
      ``build_macro_dto`` would otherwise use.

    ``calibration_enabled`` is the flag as read by the caller right before
    ``compute_hmm_risk_on_probability`` (the daemon refreshes runtime flags
    between cycles, never inside one).
    """
    if not calibration_enabled:
        return {}
    result = hmm_result if isinstance(hmm_result, dict) else {}
    as_of = result.get("calibrated_as_of")
    return {
        "hmm_calibration_enabled": True,
        "hmm_raw_risk_on_probability": result.get("raw_risk_on_probability"),
        "hmm_data_as_of": str(as_of) if as_of else None,
    }


def _utc_now() -> datetime.datetime:
    """Current UTC time (a seam for tests)."""
    return datetime.datetime.now(datetime.timezone.utc)


def drop_partial_session_row(
    features: pd.DataFrame, now_utc: datetime.datetime,
) -> Tuple[pd.DataFrame, bool]:
    """Drops the last feature row when it may be a still-forming session.

    The daemon runs hourly, so the SPY frame's last bar can be today's
    partial intraday bar. The row is dropped when its date is today's ET
    session date and the 16:00 ET regular close has not passed
    (``shared.market_hours.has_regular_session_closed``), or when it is
    dated after today. Fail closed: if the date cannot be read, the row is
    dropped. Only the calibrated path uses this; the raw path is unchanged.

    Returns (frame, dropped).
    """
    if features is None or features.empty:
        return features, False
    try:
        from shared.market_hours import et_session_date, has_regular_session_closed

        last_day = pd.Timestamp(features.index[-1]).date()
        today_et = et_session_date(now_utc)
        if last_day < today_et:
            return features, False
        if last_day == today_et and has_regular_session_closed(now_utc):
            return features, False
    except Exception as exc:  # noqa: BLE001 -- unsure: drop it (fail closed)
        logger.warning("HMM regime calibration: could not date the last feature row (%s); dropping it.", exc)
    return features.iloc[:-1], True


def _last_valid_date(series: Optional[pd.Series]) -> Optional[str]:
    """ISO date of a series' last non-NaN value, or None (log detail only)."""
    try:
        if series is None:
            return None
        idx = series.last_valid_index()
        return None if idx is None else pd.Timestamp(idx).date().isoformat()
    except Exception:  # noqa: BLE001 -- log detail only
        return None


def hmm_macro_history_staleness(
    features: pd.DataFrame,
    macro_series_ids: List[str],
    now_utc: datetime.datetime,
) -> Tuple[bool, Dict[str, Any]]:
    """Is the HMM's latest feature row too old to be read as today's regime?

    ``build_feature_matrix`` joins SPY with the FRED macro series and drops
    any row missing a feature, so when the macro history stops (a FRED
    outage, a stale ``HistoricalStore``) the "latest" row is just the last
    date that has every feature, and the fit reads out a regime for that old
    date as if it were current (``docs/known_issues/hmm_regime_stale_macro_history_2026_11.md``).

    The bound is the snapshot path's own: the largest
    ``data_engine.FRED_MAX_OBSERVATION_AGE_DAYS`` entry among
    ``macro_series_ids`` (series without an entry, e.g. T10YIE/BAA10Y, add
    no bound). The age is calendar days from the last row's date to today's
    ET session date (``shared.market_hours.et_session_date``), compared the
    way ``data_engine.fred_observation_is_stale`` compares (``age > bound``),
    so a weekend or a holiday after a current session never trips it.
    Fail closed: an empty frame or an undatable last row counts as stale.

    Returns ``(stale, detail)``; ``detail`` holds ``features_as_of``,
    ``features_age_days``, ``max_age_days``, ``today_et`` and
    ``bound_series`` for the log and the calibration sidecar.
    """
    bounded = [s for s in macro_series_ids if s in FRED_MAX_OBSERVATION_AGE_DAYS]
    max_age = max((int(FRED_MAX_OBSERVATION_AGE_DAYS[s]) for s in bounded), default=None)
    detail: Dict[str, Any] = {
        "features_as_of": None, "features_age_days": None,
        "max_age_days": max_age, "today_et": None, "bound_series": bounded,
    }
    if max_age is None:
        return False, detail
    try:
        from shared.market_hours import et_session_date

        today_et = et_session_date(now_utc)
        detail["today_et"] = today_et.isoformat()
        last_day = pd.Timestamp(features.index[-1]).date()
        detail["features_as_of"] = last_day.isoformat()
        age = (today_et - last_day).days
        detail["features_age_days"] = int(age)
    except Exception as exc:  # noqa: BLE001 -- undatable: cannot show it is current
        logger.warning("HMM regime: could not date the last feature row (%s); treating it as stale.", exc)
        return True, detail
    return age > max_age, detail


def _json_safe(value: Any) -> Any:
    """NaN/inf -> None, numpy scalars -> Python, recursively (sidecar JSON)."""
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


# ==============================================================================
# 2. MAIN MACRO ENGINE IMPLEMENTATION
# ==============================================================================
_FAMA_FRENCH_KEYS = ("alpha", "beta_market", "beta_size", "beta_value", "p_value_alpha", "r_squared")

# A calendar month counts as complete for the monthly Fama-French regression
# once it holds this many daily observations (a full month has ~21).
_MIN_DAYS_PER_MONTH = 15


def _fama_french_unavailable(reason: str) -> Dict[str, Any]:
    """Every regression output NaN plus ``unavailable_reason`` (sw086)."""
    out: Dict[str, Any] = {k: float("nan") for k in _FAMA_FRENCH_KEYS}
    out["unavailable_reason"] = f"Fama-French factors unavailable: {reason}"
    return out


def _compound_to_months(returns: pd.Series) -> pd.Series:
    """Compound daily simple returns to month-start-indexed monthly returns,
    keeping only months with at least ``_MIN_DAYS_PER_MONTH`` observations
    (a partial first/last month is dropped, not compared with a full-month
    factor return). A series that is already monthly or coarser is returned
    unchanged."""
    idx = pd.DatetimeIndex(returns.index)
    if len(idx) > 1 and pd.Series(idx).diff().dt.days.median() >= 20:
        return returns
    r = pd.Series(returns.to_numpy(dtype=float), index=idx)
    grouped = (1.0 + r).groupby(idx.to_period("M"))
    monthly = grouped.prod() - 1.0
    counts = grouped.count()
    monthly = monthly[counts >= _MIN_DAYS_PER_MONTH]
    monthly.index = monthly.index.to_timestamp()
    return monthly


class MacroEngine:
    """
    The orchestrator for macroeconomic risk mapping, multi-factor modeling,
    and unstructured news sentiment parsing.
    """

    def __init__(self, data_engine: DataEngine):
        """
        Initializes the MacroEngine with a DataEngine instance for raw FRED data fetching.
        """
        self.data_engine = data_engine
        # Persists across calls within this MacroEngine instance's lifetime so the
        # retrain_freq_days gate (HMMRegimeDetector.fit) is meaningful for a
        # long-lived process. Callers that loop within a single process
        # (the daemon's repeated cycles) MUST reuse ONE MacroEngine
        # instance across cycles -- see pipeline/advisory_inputs.py's module-level
        # `get_macro_engine()` singleton -- otherwise a fresh, never-fitted
        # HMMRegimeDetector is constructed every cycle and the retrain gate is
        # meaningless. main_orchestrator.py constructs a fresh MacroEngine per
        # process invocation (one _main_body() call per launch, no internal
        # loop), so that context always "refits" once per launch -- expected
        # for a one-shot script, not a bug (see regime/hmm_regime.py).
        # n_states / retrain_freq_days / covariance_type / n_iter / tol /
        # n_inits are operator-tunable via settings so this is not a
        # hardcoded literal (see settings.HMM_*).
        from settings import settings as _settings
        self._hmm_detector = HMMRegimeDetector(
            n_states=_settings.HMM_N_STATES,
            retrain_freq_days=_settings.HMM_RETRAIN_FREQ_DAYS,
            covariance_type=_settings.HMM_COVARIANCE_TYPE,
            n_iter=_settings.HMM_N_ITER,
            tol=_settings.HMM_TOL,
            n_inits=_settings.HMM_N_INITS,
        )

    # Minimum rows required for a numerically stable Gaussian HMM fit.
    HMM_MIN_FIT_ROWS = 100

    def compute_hmm_risk_on_probability(
        self, spy_price_df: Optional[pd.DataFrame], *, persist: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        Computes the HMM second opinion's risk_on_probability at the latest
        available date, for use as MacroEconomicDTO.hmm_risk_on_probability.
        Now returns the full predict_proba result dictionary containing probabilities
        and regime state labels.

        Returns None (never a fabricated probability) if:
        - spy_price_df is unavailable/empty,
        - DataEngine.fetch_macro_history() returns no usable VIX/yield-curve
          history (e.g. FRED unavailable),
        - the aligned feature matrix has fewer than HMM_MIN_FIT_ROWS rows,
        - the matrix's last row (the last date with every feature) is older
          than the FRED snapshot bound for the macro series it uses
          (``hmm_macro_history_staleness``, reason ``macro_history_stale``:
          a stopped macro history is never read out as today's regime), or
        - the HMM fit/predict raises (logged, not propagated -- a statistical
          second opinion failing must never crash the primary rules-based
          pipeline).

        ``persist=False`` (a synthetic-data cycle, ``pipeline/synthetic_gate.py``)
        computes the same way but leaves nothing behind: the macro history is
        read straight from ``self.data_engine`` instead of through
        ``HistoricalStore.get_macro()`` (whose top-up would upsert the
        engine's fabricated series into ``macro_history`` under
        ``source="fred"``), and the HMM is fitted on a deep copy of the warm
        detector, so a fit on synthetic SPY bars cannot be reused by later
        real cycles for up to ``retrain_freq_days``.

        With ``settings.HMM_REGIME_CALIBRATION_ENABLED`` the partial-session
        row is dropped BEFORE the fit (the fit and the calibrated filter see
        the same frame, and so does the raw value kept alongside), and every
        early ``None`` return on a real cycle leaves an "unavailable" sidecar
        record so ``hmm_regime_calibration.json`` is never silently stale.
        With the flag off nothing here differs from before.
        """
        from settings import settings as _s_cal
        calibrate = bool(_s_cal.HMM_REGIME_CALIBRATION_ENABLED)
        _unavailable = functools.partial(self._calibration_unavailable, persist=persist)

        if spy_price_df is None or spy_price_df.empty or 'Close' not in spy_price_df.columns:
            logger.warning("HMM regime: no SPY price history available; skipping (hmm_risk_on_probability=None).")
            return _unavailable("no_spy_history")

        # ── Phase 3: route macro history through HistoricalStore ──────────────
        # When HISTORICAL_STORE_ENABLED is True, HistoricalStore.get_macro() tops
        # up only the delta from FRED and serves the rest from quant_platform.db.
        # The single-snapshot _build_macro_dto path (current-state reads) is NOT
        # touched here — only the historical series used by the HMM are cached.
        credit_series: Optional[pd.Series] = None
        inflation_series: Optional[pd.Series] = None
        try:
            from settings import settings as _s
            if not persist:
                # Synthetic cycle: the store's top-up would persist the
                # engine's fabricated macro series. Same fallback as the
                # store being disabled (below).
                raise RuntimeError("synthetic-data cycle: macro history not persisted")
            if _s.HISTORICAL_STORE_ENABLED:
                from data.historical_store import HistoricalStore
                _store = HistoricalStore()
                vix_series = _store.get_macro(
                    "VIXCLS", data_engine=self.data_engine
                )
                t10y2y_series = _store.get_macro(
                    "T10Y2Y", data_engine=self.data_engine
                )
                if _s.HMM_CREDIT_SPREAD_FEATURE_ENABLED:
                    credit_series = _store.get_macro(
                        _s.HMM_CREDIT_SPREAD_SERIES, data_engine=self.data_engine
                    )
                if getattr(_s, "HMM_INFLATION_FEATURE_ENABLED", False):
                    inflation_series = _store.get_macro(
                        "T10YIE", data_engine=self.data_engine
                    )
                if vix_series.empty or t10y2y_series.empty:
                    logger.warning(
                        "HMM regime: HistoricalStore returned empty macro series; "
                        "falling back to direct DataEngine fetch."
                    )
                    raise RuntimeError("empty series from HistoricalStore")
                macro_history_dict = {"VIXCLS": vix_series, "T10Y2Y": t10y2y_series}
                if credit_series is not None and not credit_series.empty:
                    macro_history_dict[_s.HMM_CREDIT_SPREAD_SERIES] = credit_series
                if inflation_series is not None and not inflation_series.empty:
                    macro_history_dict["T10YIE"] = inflation_series
                macro_history = pd.DataFrame(macro_history_dict)
                logger.debug(
                    "HMM regime: macro history from HistoricalStore "
                    "(%d rows, VIXCLS=%d, T10Y2Y=%d).",
                    len(macro_history), vix_series.notna().sum(), t10y2y_series.notna().sum(),
                )
            else:
                raise RuntimeError("HISTORICAL_STORE_ENABLED=False")
        except Exception as _hist_exc:
            # Graceful fallback: direct DataEngine fetch (pre-Phase-3 behavior).
            logger.debug(
                "HMM regime: HistoricalStore path skipped (%s); "
                "falling back to DataEngine.fetch_macro_history().", _hist_exc,
            )
            try:
                macro_history = self.data_engine.fetch_macro_history() if self.data_engine else pd.DataFrame()
            except Exception as e:
                logger.warning(f"HMM regime: fetch_macro_history() failed: {e}; skipping.")
                return _unavailable("macro_history_fetch_failed")

        if macro_history is None or macro_history.empty or 'VIXCLS' not in macro_history.columns:
            logger.warning("HMM regime: no usable VIX/yield-curve history; skipping (hmm_risk_on_probability=None).")
            return _unavailable("no_macro_history")

        from settings import settings as _s

        def _build_features(spy_df: pd.DataFrame, macro_df: pd.DataFrame) -> pd.DataFrame:
            # The fallback frame (fetch_macro_history) carries both
            # BAMLH0A0HYM2 and BAA10Y; pick the configured one by name.
            credit_spread_arg = (
                macro_df.get(_s.HMM_CREDIT_SPREAD_SERIES)
                if _s.HMM_CREDIT_SPREAD_FEATURE_ENABLED else None
            )
            inflation_arg = macro_df.get('T10YIE') if getattr(_s, "HMM_INFLATION_FEATURE_ENABLED", False) else None
            return build_feature_matrix(
                spy_df,
                macro_df['VIXCLS'],
                macro_df['T10Y2Y'],
                credit_spread_series=credit_spread_arg,
                inflation_expectation_series=inflation_arg,
                include_vol_term_spread=_s.HMM_VOL_TERM_SPREAD_FEATURE_ENABLED,
                standardize_features=_s.HMM_STANDARDIZE_FEATURES_ENABLED,
            )

        try:
            features = _build_features(spy_price_df, macro_history)
        except Exception as e:
            logger.warning(f"HMM regime: feature matrix construction failed: {e}; skipping.")
            return _unavailable("feature_matrix_failed")

        if len(features) < self.HMM_MIN_FIT_ROWS:
            logger.warning(
                f"HMM regime: only {len(features)} aligned feature rows "
                f"(< {self.HMM_MIN_FIT_ROWS} required); skipping."
            )
            return _unavailable("insufficient_feature_rows")

        # Calibrated path only: drop today's still-forming bar BEFORE the fit,
        # so the fit, the raw read-out and the calibrated filter all use the
        # same completed-session frame. Flag off: ``features`` is untouched.
        fit_features = features
        partial_dropped = False
        if calibrate:
            fit_features, partial_dropped = drop_partial_session_row(features, _utc_now())
            if len(fit_features) < self.HMM_MIN_FIT_ROWS:
                logger.warning(
                    "HMM regime: only %d feature rows after dropping the partial session "
                    "(< %d required); skipping.", len(fit_features), self.HMM_MIN_FIT_ROWS,
                )
                return _unavailable("insufficient_feature_rows_after_partial_drop")

        # Age bound on the macro inputs (both paths). The last row of the
        # frame the fit reads is the last date with EVERY feature, so a macro
        # history that stopped weeks ago would otherwise be read out as
        # today's regime. Checked on ``fit_features`` (after the calibrated
        # path's partial-row drop) because that is the frame the fit, the raw
        # read-out and every ensemble member's reading end on.
        _hmm_macro_ids = ["VIXCLS", "T10Y2Y"]
        if "credit_spread" in fit_features.columns:
            _hmm_macro_ids.append(_s.HMM_CREDIT_SPREAD_SERIES)
        if "inflation_expectation" in fit_features.columns:
            _hmm_macro_ids.append("T10YIE")
        stale, stale_detail = hmm_macro_history_staleness(fit_features, _hmm_macro_ids, _utc_now())
        if stale:
            logger.warning(
                "HMM regime: latest aligned feature row is %s, %s calendar days before the ET "
                "session %s (bound %s days, the FRED snapshot bound for %s); the macro history "
                "has stopped, so hmm_risk_on_probability=None (macro_history_stale). "
                "SPY last bar %s, VIXCLS last %s, T10Y2Y last %s.",
                stale_detail["features_as_of"], stale_detail["features_age_days"],
                stale_detail["today_et"], stale_detail["max_age_days"], stale_detail["bound_series"],
                _last_valid_date(spy_price_df.get("Close")),
                _last_valid_date(macro_history.get("VIXCLS")),
                _last_valid_date(macro_history.get("T10Y2Y")),
            )
            return _unavailable("macro_history_stale", detail=stale_detail)

        try:
            # Synthetic cycle: fit a throwaway copy. The copy starts from the
            # warm detector's exact state, so this cycle's result is the same
            # as fitting in place; only the warm fit is left untouched.
            detector = self._hmm_detector if persist else copy.deepcopy(self._hmm_detector)
            detector.fit(fit_features)
            result = detector.predict_proba(fit_features)
        except Exception as e:
            logger.error(f"HMM regime: fit/predict failed: {e}. Falling back to None (rules-based stays primary).")
            return _unavailable("fit_predict_failed")

        if not calibrate:
            return result
        return self._apply_hmm_calibration(
            detector, fit_features, result, persist=persist, partial_dropped=partial_dropped,
            ensemble_inputs={
                "spy": spy_price_df, "macro": macro_history, "build_features": _build_features,
            },
        )

    # ── HMM fit ensemble (HMM_ENSEMBLE_SEEDS x HMM_ENSEMBLE_WINDOW_DAYS) ─────────
    # A member whose SPY slice starts more than this many calendar days after
    # (reading date - window) does not have its window's history: it is
    # excluded ("insufficient_history"), never fitted on a shorter window that
    # would duplicate another member.
    HMM_ENSEMBLE_HISTORY_TOLERANCE_DAYS = 7

    def _ensemble_members(self) -> Dict[Tuple[int, int], HMMRegimeDetector]:
        """One warm detector per configured (seed, window). Members no longer
        configured (a runtime-flags change) are dropped; new ones start cold."""
        from settings import settings as _s

        wanted = [(int(seed), int(win)) for seed in _s.HMM_ENSEMBLE_SEEDS
                  for win in _s.HMM_ENSEMBLE_WINDOW_DAYS]
        members = getattr(self, "_hmm_members", None)
        if members is None:
            members = {}
        members = {k: v for k, v in members.items() if k in wanted}
        for key in wanted:
            if key not in members:
                members[key] = HMMRegimeDetector(
                    n_states=_s.HMM_N_STATES,
                    retrain_freq_days=_s.HMM_RETRAIN_FREQ_DAYS,
                    random_state=key[0],
                    covariance_type=_s.HMM_COVARIANCE_TYPE,
                    n_iter=_s.HMM_N_ITER,
                    tol=_s.HMM_TOL,
                    n_inits=_s.HMM_N_INITS,
                )
        self._hmm_members = members
        return {k: members[k] for k in wanted}

    def _ensemble_spy_history(self, spy_df: pd.DataFrame, max_window: int, *, persist: bool) -> pd.DataFrame:
        """``spy_df``, topped up from the HistoricalStore when it is shorter than
        the longest ensemble window. Any failure keeps ``spy_df`` (the long
        members are then excluded, never fitted on less data)."""
        from settings import settings as _s

        last = pd.Timestamp(spy_df.index[-1])
        need_from = last - pd.Timedelta(days=int(max_window))
        if pd.Timestamp(spy_df.index[0]) <= need_from + pd.Timedelta(days=self.HMM_ENSEMBLE_HISTORY_TOLERANCE_DAYS):
            return spy_df
        if not _s.HISTORICAL_STORE_ENABLED:
            return spy_df
        try:
            from data.historical_store import HistoricalStore
            from data.market_data import get_provider

            store = HistoricalStore() if persist else HistoricalStore(readonly=True)
            longer = store.get_bars("SPY", lookback_days=int(max_window) + 14, provider=get_provider())
            if longer is None or longer.empty or 'Close' not in longer.columns:
                return spy_df
            longer = longer[longer.index <= spy_df.index[-1]]
            if longer.empty or longer.index[0] >= spy_df.index[0]:
                return spy_df
            # Keep the caller's bars where both have the date (same session data).
            merged = pd.concat([longer[longer.index < spy_df.index[0]], spy_df])
            return merged[~merged.index.duplicated(keep="last")].sort_index()
        except Exception as exc:  # noqa: BLE001 -- fail closed on the long members
            logger.warning("HMM ensemble: SPY history top-up failed (%s); long-window fits excluded.", exc)
            return spy_df

    def _ensemble_calibration(self, ensemble_inputs: Dict[str, Any], *, persist: bool) -> Dict[str, Any]:
        """Fits every ensemble member on its own window and combines their
        calibrated readings (``regime.hmm_regime.combine_calibrated``). Each
        member's window is applied to the SPY and macro history before the
        feature matrix is built, as ``validation/pit_hmm_regime.py`` does."""
        from settings import settings as _s

        from regime.hmm_regime import combine_calibrated, ensemble_id

        members = self._ensemble_members()
        spy_long = self._ensemble_spy_history(
            ensemble_inputs["spy"], max(w for _, w in members), persist=persist,
        )
        macro = ensemble_inputs["macro"]
        build = ensemble_inputs["build_features"]
        now = _utc_now()
        last = pd.Timestamp(spy_long.index[-1])
        readings: List[Dict[str, Any]] = []
        for (seed, win), warm in members.items():
            entry: Dict[str, Any] = {"seed": seed, "window_days": win, "calibration": None, "excluded_reason": None}
            readings.append(entry)
            start = last - pd.Timedelta(days=int(win))
            spy_win = spy_long[spy_long.index >= start]
            if spy_win.empty or pd.Timestamp(spy_win.index[0]) > start + pd.Timedelta(
                    days=self.HMM_ENSEMBLE_HISTORY_TOLERANCE_DAYS):
                entry["excluded_reason"] = "insufficient_history"
                continue
            try:
                feats = build(spy_win, macro[macro.index >= start])
                feats, _ = drop_partial_session_row(feats, now)
                if len(feats) < self.HMM_MIN_FIT_ROWS:
                    entry["excluded_reason"] = "insufficient_feature_rows"
                    continue
                det = warm if persist else copy.deepcopy(warm)
                det.fit(feats)
                entry["calibration"] = det.calibrated_regime(
                    feats,
                    temperature=_s.HMM_CALIBRATION_TEMPERATURE,
                    smoothing_sessions=_s.HMM_CALIBRATION_SMOOTHING_SESSIONS,
                    sideways_weight=_s.HMM_SIDEWAYS_RISK_WEIGHT,
                    transition_floor=_s.HMM_CALIBRATION_TRANSITION_FLOOR,
                )
            except Exception as exc:  # noqa: BLE001 -- one member never fails the others
                logger.warning("HMM ensemble member (seed=%s, window=%sd) failed: %s", seed, win, exc)
                entry["excluded_reason"] = f"error: {type(exc).__name__}: {exc}"
        combined = combine_calibrated(readings)
        member_errors = list(dict.fromkeys(
            r["excluded_reason"] for r in readings if str(r.get("excluded_reason") or "").startswith("error:")))
        # No reading because members failed: say why (the sidecar reports it).
        combined["error"] = ("; ".join(member_errors)
                             if member_errors and combined["calibrated_risk_on_probability"] is None else None)
        # The calibration's parameters are the settings', whether or not
        # enough members produced a reading.
        combined.update({
            "temperature": float(_s.HMM_CALIBRATION_TEMPERATURE),
            "smoothing_sessions": int(_s.HMM_CALIBRATION_SMOOTHING_SESSIONS),
            "sideways_weight": float(_s.HMM_SIDEWAYS_RISK_WEIGHT),
            "transition_floor": float(_s.HMM_CALIBRATION_TRANSITION_FLOOR),
        })
        combined["ensemble_id"] = ensemble_id(_s.HMM_ENSEMBLE_SEEDS, _s.HMM_ENSEMBLE_WINDOW_DAYS)
        combined["ensemble_seeds"] = [int(x) for x in _s.HMM_ENSEMBLE_SEEDS]
        combined["ensemble_window_days"] = [int(x) for x in _s.HMM_ENSEMBLE_WINDOW_DAYS]
        # The validation cell's "E" names the configured ensemble, not the
        # members that produced this reading. Say when they differ (e.g. the
        # long-window members dropped for want of history) so a reading from a
        # partial ensemble is never mistaken for the full one.
        combined["ensemble_complete"] = combined.get("members_used") == combined.get("members_total")
        if combined["calibrated_risk_on_probability"] is not None and not combined["ensemble_complete"]:
            logger.warning(
                "HMM ensemble %s: reading from %s of %s members (excluded: %s)",
                combined["ensemble_id"], combined.get("members_used"), combined.get("members_total"),
                sorted({str(m.get("excluded_reason")) for m in combined.get("members", [])
                        if m.get("excluded_reason")}))
        return combined

    def _calibration_unavailable(
        self, reason: str, *, persist: bool, detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Early-return helper for compute_hmm_risk_on_probability: returns None
        and, only when HMM_REGIME_CALIBRATION_ENABLED and ``persist``, writes an
        "unavailable" sidecar record so the file is never silently stale.
        ``detail`` (e.g. the stale-macro as-of date and age) is added to it."""
        from settings import settings as _s

        if _s.HMM_REGIME_CALIBRATION_ENABLED and persist:
            record: Dict[str, Any] = {
                "status": "unavailable",
                "reason": reason,
                "raw_risk_on_probability": None,
                "risk_on_probability": None,
                "regime_state_label": None,
                "calibration": None,
            }
            if detail:
                record["detail"] = dict(detail)
            self._write_calibration_sidecar(record)
        return None

    @staticmethod
    def _write_calibration_sidecar(record: Dict[str, Any]) -> None:
        """Atomically writes ``OUTPUT_DIR/hmm_regime_calibration.json`` (JSON-safe,
        stamped ``written_at_utc``). Observability only: a failure is logged."""
        try:
            from settings import settings as _s
            from reporting.atomic_write import atomic_write_json

            payload = _json_safe({"written_at_utc": _utc_now().isoformat(), **record})
            atomic_write_json(Path(_s.OUTPUT_DIR) / HMM_CALIBRATION_SIDECAR_NAME, payload)
        except Exception as exc:  # noqa: BLE001 -- observability only
            logger.warning("HMM regime calibration: sidecar write failed: %s", exc)

    def _apply_hmm_calibration(
        self,
        detector: HMMRegimeDetector,
        features: pd.DataFrame,
        result: Dict[str, Any],
        *,
        persist: bool,
        partial_dropped: bool = False,
        ensemble_inputs: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Swaps the raw P(bull) for the calibrated measure (flag-on path only).

        ``result["risk_on_probability"]`` -- the one value all four consumers
        read through ``MacroEconomicDTO.hmm_risk_on_probability`` (regime sizing
        multiplier, RISK ON downgrade, RECESSION kill-switch agreement, risk
        gate's hmm_regime BUY veto) -- becomes
        ``calibration["calibrated_risk_on_probability"]``; the raw value is
        kept as ``raw_risk_on_probability`` (computed on the same partial-bar-
        dropped frame, ``raw_computed_on_dropped_frame``). The calibrated
        session date is surfaced as ``calibrated_as_of`` (FRED VIX lags, so it
        can be older than the last SPY bar). Standardized features
        (``HMM_STANDARDIZE_FEATURES_ENABLED``) are refused: the tier tolerances
        are in raw vol / VIX-point units. Any failure, refusal or ambiguous
        labelling fails closed (``risk_on_probability=None``, sizing 0,
        ``regime_state_label=None``) while the raw reading stays visible -- it
        never raises into the cycle.
        ``persist=True`` writes ``OUTPUT_DIR/hmm_regime_calibration.json``
        atomically; ``persist=False`` (a synthetic cycle) writes nothing.
        """
        from settings import settings as _s

        from regime.hmm_regime import credit_input_id

        # What the fit actually used, not just what settings asked for: a
        # configured series that was missing from the store/fetch never
        # reaches the feature matrix, and the record must say so (CONSTRAINT
        # #4). The configured value is kept alongside for comparison.
        _credit_configured = credit_input_id(
            bool(_s.HMM_CREDIT_SPREAD_FEATURE_ENABLED), _s.HMM_CREDIT_SPREAD_SERIES
        )
        _credit_input = (
            _credit_configured
            if features is not None and "credit_spread" in getattr(features, "columns", ())
            else "none"
        )
        out = dict(result)
        raw = result.get("risk_on_probability")
        out["raw_risk_on_probability"] = raw
        out["raw_regime_state_label"] = result.get("regime_state_label")
        out["raw_computed_on_dropped_frame"] = True
        calibration: Dict[str, Any]
        try:
            if _s.HMM_STANDARDIZE_FEATURES_ENABLED:
                logger.warning(
                    "HMM regime calibration: HMM_STANDARDIZE_FEATURES_ENABLED is on; the tier "
                    "tolerances are in raw vol / VIX-point units, so the calibrated measure is "
                    "refused (risk_on_probability=None, fail closed)."
                )
                calibration = {
                    "error": None,
                    "labels_ambiguous": None,
                    "ambiguity_reason": "standardized_features_unsupported",
                    "calibrated_risk_on_probability": None,
                    "calibrated_bear_probability": None,
                    "regime_state_label": None,
                    "temperature": _s.HMM_CALIBRATION_TEMPERATURE,
                    "transition_floor": _s.HMM_CALIBRATION_TRANSITION_FLOOR,
                    "credit_input": _credit_input,
                    "credit_input_configured": _credit_configured,
                    "smoothing_sessions": _s.HMM_CALIBRATION_SMOOTHING_SESSIONS,
                    "sideways_weight": _s.HMM_SIDEWAYS_RISK_WEIGHT,
                    "fit_id": detector.fit_id(),
                    "as_of": pd.Timestamp(features.index[-1]).date().isoformat(),
                }
            elif ensemble_inputs is not None:
                # The calibrated reading is the mean over the fit ensemble
                # (HMM_ENSEMBLE_SEEDS x HMM_ENSEMBLE_WINDOW_DAYS); ``detector``
                # stays the raw single fit, unchanged.
                calibration = self._ensemble_calibration(ensemble_inputs, persist=persist)
                calibration["fit_id"] = detector.fit_id()
                calibration["credit_input"] = _credit_input
                calibration["credit_input_configured"] = _credit_configured
            else:
                calibration = detector.calibrated_regime(
                    features,
                    temperature=_s.HMM_CALIBRATION_TEMPERATURE,
                    smoothing_sessions=_s.HMM_CALIBRATION_SMOOTHING_SESSIONS,
                    sideways_weight=_s.HMM_SIDEWAYS_RISK_WEIGHT,
                    transition_floor=_s.HMM_CALIBRATION_TRANSITION_FLOOR,
                )
                calibration["error"] = None
                calibration["credit_input"] = _credit_input
                calibration["credit_input_configured"] = _credit_configured
        except Exception as exc:  # noqa: BLE001 -- fail closed, never crash the cycle
            logger.error(
                "HMM regime calibration failed (%s); risk_on_probability=None "
                "(fail closed: new entries sized at 0). Raw P(bull)=%s kept as "
                "raw_risk_on_probability.", exc, raw,
            )
            calibration = {
                "error": f"{type(exc).__name__}: {exc}",
                "labels_ambiguous": None,
                "calibrated_risk_on_probability": None,
                "calibrated_bear_probability": None,
                "regime_state_label": None,
                "temperature": _s.HMM_CALIBRATION_TEMPERATURE,
                "transition_floor": _s.HMM_CALIBRATION_TRANSITION_FLOOR,
                "credit_input": _credit_input,
                "credit_input_configured": _credit_configured,
                "smoothing_sessions": _s.HMM_CALIBRATION_SMOOTHING_SESSIONS,
                "sideways_weight": _s.HMM_SIDEWAYS_RISK_WEIGHT,
                "fit_id": None,
                "as_of": None,
            }
            try:
                calibration["fit_id"] = detector.fit_id()
            except Exception:  # noqa: BLE001
                pass
        calibration["partial_session_row_dropped"] = bool(partial_dropped)

        out["risk_on_probability"] = calibration.get("calibrated_risk_on_probability")
        # A null probability never sits next to the raw variance label.
        out["regime_state_label"] = (
            calibration.get("regime_state_label")
            if out["risk_on_probability"] is not None else None
        )
        out["calibrated_as_of"] = calibration.get("as_of")
        out["calibration"] = calibration

        logger.info(
            "HMM regime calibration: raw P(bull)=%s -> calibrated risk_on=%s (label=%s, "
            "ambiguous=%s, T=%s, k=%s, w=%s, as_of=%s, partial_bar_dropped=%s, fit_id=%s)",
            raw, out["risk_on_probability"], calibration.get("regime_state_label"),
            calibration.get("labels_ambiguous"), calibration.get("temperature"),
            calibration.get("smoothing_sessions"), calibration.get("sideways_weight"),
            calibration.get("as_of"), calibration.get("partial_session_row_dropped"),
            calibration.get("fit_id"),
        )

        if persist:
            self._write_calibration_sidecar({
                "status": "computed" if out["risk_on_probability"] is not None else "unavailable",
                "reason": (
                    None if out["risk_on_probability"] is not None
                    else (calibration.get("ambiguity_reason") or calibration.get("error"))
                ),
                "raw_risk_on_probability": raw,
                "raw_regime_state_label": out["raw_regime_state_label"],
                "raw_computed_on_dropped_frame": True,
                "risk_on_probability": out["risk_on_probability"],
                "regime_state_label": out.get("regime_state_label"),
                "calibrated_as_of": out["calibrated_as_of"],
                "calibration": calibration,
            })
        return out

    def calculate_sahm_rule(self, fallback_val: float = 0.0) -> float:
        """
        Fetches historical monthly Unemployment Rate (UNRATE) from FRED and computes
        the Sahm Rule Recession Indicator dynamically.
        Formula: 3-Month Moving Average minus the minimum 3-Month Moving Average
                 in the prior 12 months.

        Thin, byte-identical delegate over _calculate_sahm_rule_detailed --
        kept for every existing caller/test that only wants the float value.

        .. deprecated:: 2026-11-18
           No production caller is left, and the plain float cannot say
           whether ``fallback_val`` was substituted for a missing reading, so
           a caller using it cannot fail closed. Use
           ``_calculate_sahm_rule_detailed()`` and pass its second value to
           ``run_macro_killswitch(..., sahm_used_fallback=...)`` /
           ``MacroEconomicDTO(data_unavailable=...)``. Kept only for the
           tests that still pin it (``tests/test_macro_engine.py``,
           ``tests/test_bug_fixes.py``).
        """
        return self._calculate_sahm_rule_detailed(fallback_val)[0]

    def _calculate_sahm_rule_detailed(self, fallback_val: float = 0.0) -> Tuple[float, bool]:
        """Same computation as calculate_sahm_rule, but also reports whether
        *fallback_val* was actually used (True) or a real FRED-derived
        reading was returned (False).

        Callers that construct a MacroEconomicDTO (e.g.
        pipeline/production_steps.py, pipeline/advisory_inputs.py) need this second value to set
        data_unavailable=True when the Sahm input behind the kill switch was
        never a real reading -- calculate_sahm_rule()'s plain float return
        can't distinguish "FRED said 0.0" from "FRED was unreachable, so we
        used the 0.0 fallback," and CONSTRAINT #4 requires that distinction
        be preserved rather than silently discarded.
        """
        # Attempt to fetch directly if initialized
        if not self.data_engine or not getattr(self.data_engine, 'fred', None):
            logger.warning("FRED API is not active. Using default Sahm Rule fallback.")
            return fallback_val, True

        fred = self.data_engine.fred
        try:
            # Dual-path verification: First try to fetch the pre-computed FRED
            # Sahm indicator -- its NEWEST finite, current observation
            # (2026-11-18 fix: the old get_series('SAHMREALTIME', limit=5)
            # read the series' first five rows, 1959-60, because FRED sorts
            # ascending by default, and since that always succeeded the
            # UNRATE path below was never reached). Bounded by
            # FRED_REQUEST_TIMEOUT_SECONDS inside the helper; raises when the
            # 12-month window holds no finite value or the newest one is
            # older than data_engine.FRED_MAX_OBSERVATION_AGE_DAYS, which
            # falls through to the UNRATE computation.
            try:
                value, _ = fred_latest_observation(fred, 'SAHMREALTIME', n=12)
                return value, False
            except Exception as e:
                logger.debug(f"Direct SAHMREALTIME fetch omitted: {e}. Computing manually.")

            # Fallback to computing from UNRATE series history (full series,
            # ascending, bounded by FRED_REQUEST_TIMEOUT_SECONDS).
            unrate_series = fred_series(fred, 'UNRATE')
            if unrate_series is None or unrate_series.empty:
                return fallback_val, True

            # A paused or discontinued UNRATE would otherwise yield a Sahm
            # value computed on old months that reads as current: the newest
            # observation must pass the same staleness bound as the snapshot
            # read (data_engine.FRED_MAX_OBSERVATION_AGE_DAYS; an undatable
            # index fails closed).
            unrate_as_of = _observation_date(unrate_series.dropna())
            if fred_observation_is_stale('UNRATE', unrate_as_of):
                logger.warning(
                    "UNRATE history for the manual Sahm computation is stale or "
                    "undated (newest %s). Using fallback: %s",
                    unrate_as_of or "undated", fallback_val,
                )
                return fallback_val, True

            # The Sahm math lives in one pure function (sahm_from_unrate),
            # shared with execution/macro_snapshot.py's cache read. Fewer
            # than 15 monthly rows, or a missing month in the window, give
            # NaN, which fails closed below.
            sahm_indicator = sahm_from_unrate(unrate_series)
            if not is_finite_macro_value(sahm_indicator):
                # An unpublished UNRATE month (NaN, e.g. FRED's '.' for
                # 2025-10) anywhere in the last 15 months makes the
                # windowed indicator NaN. A NaN is not a reading: report the
                # fallback so the caller fails closed (data_unavailable).
                logger.warning(
                    "Sahm Rule from UNRATE is not computable (non-finite "
                    "result: a missing UNRATE observation in the rolling "
                    "window). Using fallback: %s", fallback_val,
                )
                return fallback_val, True
            return float(sahm_indicator), False

        except Exception as e:
            logger.error(f"Failed to calculate Sahm Rule from FRED: {e}. Using fallback: {fallback_val}")
            return fallback_val, True

    def run_macro_killswitch(
        self,
        macro_raw: Dict[str, Any],
        sahm_rule_val: float,
        fabricated_keys: Optional[FrozenSet[str]] = None,
        *,
        sahm_used_fallback: bool = False,
    ) -> pd.DataFrame:
        """
        Executes the systemic "MACRO FREEZE" / "killSwitch" logic.
        Outputs a pandas DataFrame that conforms to the MacroDataSchema constraints.

        Fails closed (CONSTRAINT #4/#6) when T10Y2Y or BAMLH0A0HYM2 is absent
        from macro_raw, OR is present but known-fabricated (see
        ``fabricated_keys``, and ``macro_killswitch_data_unavailable``'s own
        docstring): rather than silently letting the substituted benign
        literal defaults (0.5 / 3.5) resolve to the fallthrough "RISK ON"
        classification, market_regime is forced to "RECESSION" and
        data_unavailable=True is reported in the output. The
        sahm_rule_val >= 0.6 / high-credit-spread branches still take
        priority when the data IS present and independently produces a worse
        classification -- this only overrides the fallthrough "RISK ON" case
        that would otherwise result from fabricated inputs.

        ``fabricated_keys``: the set of keys in *macro_raw* known to hold a
        fabricated placeholder rather than a real reading (e.g. from
        ``DataEngine.fetch_macro_raw_detailed()``). Default (None, read as
        the empty set) reproduces every pre-existing caller's behavior
        exactly.

        ``sahm_used_fallback`` (2026-11-18, D3): True when *sahm_rule_val* is
        not a reading but ``_calculate_sahm_rule_detailed``'s substituted
        fallback (its second return value). It is folded into
        ``data_unavailable`` like a fabricated input, and the regime is
        forced to "RECESSION" outright: the Sahm >= 0.6 branch cannot be
        evaluated, so no milder classification is known to be right (the
        same answer ``MacroEconomicDTO`` gives when ``data_unavailable``). A
        non-finite fallback value is written as the 0.0 placeholder beside
        ``data_unavailable=True`` so the frame still validates. Default
        False keeps every existing caller byte-identical (a NaN Sahm with
        the flag off still fails schema validation, as before).
        """
        if fabricated_keys is None:
            fabricated_keys = frozenset()
        # Only T10Y2Y/BAMLH0A0HYM2 -- this function never receives VIXCLS.
        data_unavailable = macro_killswitch_data_unavailable(
            macro_raw, keys=REGIME_CRITICAL_MACRO_KEYS, fabricated_keys=fabricated_keys,
        )
        if sahm_used_fallback:
            data_unavailable = True
            sahm_rule_val = _finite_or_placeholder(sahm_rule_val, 0.0)

        # A missing, non-finite or non-numeric value takes the placeholder
        # (2026-11-18): data_unavailable above (computed with the same
        # finiteness rule) is then True, and the frame's numeric columns are
        # non-nullable, so a NaN would raise a SchemaError and crash the cycle.
        yield_curve = _finite_or_placeholder(macro_raw.get('T10Y2Y'), 0.5)
        credit_spread = _finite_or_placeholder(macro_raw.get('BAMLH0A0HYM2'), 3.5)

        # Determine Market Regime with relaxed thresholds and compound logic
        if sahm_used_fallback:
            # The Sahm input is a placeholder: fail closed to the most
            # conservative regime (see the docstring).
            regime = "RECESSION"
        elif (yield_curve < -0.25 and credit_spread > 6.0) or sahm_rule_val >= 0.6:
            regime = "RECESSION"
        elif credit_spread > 6.0:
            regime = "CREDIT EVENT"
        elif credit_spread > 4.5:
            regime = "NEUTRAL"
        elif data_unavailable:
            # Fallthrough "RISK ON" would be computed entirely off fabricated
            # placeholder inputs -- fail closed instead.
            regime = "RECESSION"
        else:
            regime = "RISK ON"

        df = pd.DataFrame({
            "date": [datetime.datetime.now()],
            "yield_curve_10y_2y": [yield_curve],
            "high_yield_oas": [credit_spread],
            "sahm_rule_indicator": [sahm_rule_val],
            "market_regime": [regime],
            "data_unavailable": [data_unavailable],
        })

        # Validate DataFrame to ensure it strictly conforms to schema constraints
        return MacroDataSchema.validate(df)

    def fetch_proxy_factors_offline(self, index: pd.Index) -> pd.DataFrame:
        """
        Builds a deterministic SYNTHETIC factor frame (random draws with
        stylized historical parameters) for tests and offline examples.

        Never a fallback for real factors: ``calculate_fama_french_alpha`` no
        longer regresses on these when the Ken French fetch fails (sw086,
        2026-11) -- an alpha against random factors is a fabricated number.
        Uses a local seeded generator, so it no longer reseeds numpy's global
        RNG for the whole process.
        """
        logger.info("Generating synthetic Fama-French factors (test/offline helper)...")
        rng = np.random.default_rng(42)
        n = len(index)

        # Draw factors from stylized historical parameters
        mkt_rf = rng.normal(0.0003, 0.01, n)
        smb = rng.normal(0.0001, 0.005, n)
        hml = rng.normal(0.0001, 0.005, n)
        rf = np.ones(n) * 0.00015  # Approx 3.8% annualized rate

        return pd.DataFrame({
            'Mkt-RF': mkt_rf,
            'SMB': smb,
            'HML': hml,
            'RF': rf
        }, index=index)

    def calculate_fama_french_alpha(
        self,
        stock_returns: pd.Series,
        factors_df: Optional[pd.DataFrame] = None
    ) -> Dict[str, Any]:
        """
        Implements the Fama-French 3-Factor regression model.
        Regresses the stock's excess returns against the Market Premium (Mkt-RF), 
        Size (SMB), and Value (HML) factors to extract Alpha (intercept).
        
        Formula: R_i - R_f = alpha + beta1*(R_m - R_f) + beta2*SMB + beta3*HML + error

        With no ``factors_df`` it fetches Ken French's MONTHLY factors and
        regresses calendar-month compounded stock returns on them. When the
        factors can't be fetched it returns every output as NaN plus an
        ``unavailable_reason`` -- never a regression on synthetic factors
        (sw086, 2026-11). A caller-supplied ``factors_df`` is used as given,
        aligned on the stock returns' own index.
        """
        # Ensure clean input data
        stock_returns = stock_returns.dropna()
        if len(stock_returns) < 5:
            raise ValueError(f"Insufficient stock return points for regression. Count: {len(stock_returns)}")

        # If factors are not passed, fetch Ken French's monthly research factors.
        if factors_df is None:
            if not DATA_READER_AVAILABLE:
                return _fama_french_unavailable("pandas_datareader is not installed")
            try:
                logger.info("Fetching Fama-French factors via pandas_datareader...")
                ff_dict = web.DataReader(
                    'F-F_Research_Data_Factors',
                    'famafrench',
                    start=stock_returns.index.min(),
                    end=stock_returns.index.max()
                )
                # Monthly factor DataFrame (index 0), PeriodIndex -> month start.
                df = ff_dict[0]
                df.index = df.index.to_timestamp()
                # Ken French's data is in percent (1.2 means 1.2%).
                factors_df = df / 100.0
            except Exception as e:
                # sw086 (2026-11): no silent regression on random synthetic
                # factors (which also reseeded the global RNG) -- an alpha
                # against noise is a fabricated number (CONSTRAINT #4).
                logger.warning(f"Failed to fetch Fama-French factors via pandas_datareader: {e}.")
                return _fama_french_unavailable(f"factor fetch failed: {type(e).__name__}")
            # The factors are MONTHLY. Forward-filling them onto daily returns
            # regressed each day on its month's whole-month factor return
            # (sw086); compound the stock's daily returns to calendar months
            # instead and regress month on month.
            stock_returns = _compound_to_months(stock_returns)
            if len(stock_returns) < 5:
                return _fama_french_unavailable(
                    f"only {len(stock_returns)} complete month(s) of returns (< 5) for a monthly regression"
                )

        # Align series to matching index dates
        combined = pd.concat([stock_returns, factors_df], axis=1, join="inner").dropna()
        if len(combined) < 5:
            raise ValueError("Empty overlap between stock returns and Fama-French factor timelines.")

        # Compute excess returns (Stock Return minus Risk-Free Rate)
        y = combined.iloc[:, 0] - combined['RF']
        
        # Prepare Regressors Matrix
        X = combined[['Mkt-RF', 'SMB', 'HML']]
        X = sm.add_constant(X)  # Add intercept for Alpha extraction

        # Execute Multiple Linear Regression (OLS)
        model = sm.OLS(y, X).fit()

        # Extract regression parameters
        alpha = float(model.params['const'])
        beta_mkt = float(model.params['Mkt-RF'])
        beta_smb = float(model.params['SMB'])
        beta_hml = float(model.params['HML'])
        p_alpha = float(model.pvalues['const'])
        r_squared = float(model.rsquared)

        return {
            "alpha": alpha,
            "beta_market": beta_mkt,
            "beta_size": beta_smb,
            "beta_value": beta_hml,
            "p_value_alpha": p_alpha,
            "r_squared": r_squared
        }

    def _fallback_sentiment(self, text: str) -> float:
        """Rule-based keyword sentiment-density scorer in [-1.0, 1.0].

        Retained NOT as a live signal (production sentiment is owned by the
        FinBERT-based ``signals/news_catalyst.py``) but as the load-bearing
        reference for the BUG-1 regression guard: ``main_orchestrator`` must use
        ``calculate_sahm_rule`` — never this keyword scorer — for the Sahm-rule
        recession indicator. ``tests/test_bug_fixes.py`` and the Gravity BUG-1
        audit assert that separation against this method, so it stays.
        """
        pos_keywords = {"bullish", "growth", "buy", "upbeat", "expansion", "profit", "sustainable", "undervalued", "gain", "strong", "outperform"}
        neg_keywords = {"bearish", "recession", "sell", "downside", "weak", "risk", "distress", "pessimism", "loss", "underperform", "slippage"}

        clean_words = text.lower().split()
        if not clean_words:
            return 0.0

        pos_matches = sum(1 for w in clean_words if any(pk in w for pk in pos_keywords))
        neg_matches = sum(1 for w in clean_words if any(nk in w for nk in neg_keywords))

        match_total = pos_matches + neg_matches
        if match_total == 0:
            return 0.0

        return float((pos_matches - neg_matches) / match_total)
