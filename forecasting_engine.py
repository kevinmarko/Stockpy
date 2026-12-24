"""Multi-horizon price forecasting: ARIMA, Monte Carlo, Holt-Winters and Prophet, blended (optionally skill-weighted by realized RMSE). Monte Carlo sigma is sourced from the GJR-GARCH estimator; several optimizations (GARCH reuse, model persistence) are settings. The CNN-LSTM forecaster is archived (2026-12, ``legacy/forecasting/cnn_lstm_forecaster.py``): it is no longer called."""

# =============================================================================
# MODULE: FORECASTING ENGINE
# File: forecasting_engine.py
# Description: Handles advanced quantitative modeling (ARIMA, Monte Carlo, 
#              Holt-Winters grid search, and Prophet).
#              Returns a FLAT dictionary matching config.py Schema keys.
# =============================================================================

import contextlib
from dataclasses import dataclass, field
import importlib.util
import logging
import math
import statistics
import threading
import time
import warnings
from datetime import datetime, timezone


import numpy as np
import pandas as pd
from statsmodels.tsa.arima.model import ARIMA
from statsmodels.tsa.holtwinters import ExponentialSmoothing
from typing import Callable, Dict, Any, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

from numeric_utils import finite_or_nan as _finite_or_nan


def _positive_price(value) -> bool:
    """True for a measured, positive, finite price. A missing price is NaN
    (sw003), which the old ``not price or price == 0`` check let through."""
    return _finite_or_nan(value) > 0


# No module-level warnings.filterwarnings("ignore") / logging.basicConfig():
# importing this module used to silence EVERY warning process-wide and
# configure the root logger for whichever process imported it (the daemon).
# The noisy statsmodels / Holt-Winters / Prophet fits are instead wrapped
# locally in ``_quiet_fit_warnings()`` below, and logging configuration is the
# entry point's job.
logger = logging.getLogger("ForecastingEngine")


@contextlib.contextmanager
def _quiet_fit_warnings() -> Iterator[None]:
    """Ignore warnings for the duration of one model fit/predict call.

    statsmodels (ConvergenceWarning, ValueWarning about the unindexed
    series) and Prophet emit harmless optimizer chatter on almost every fit.
    Note ``warnings.catch_warnings`` swaps the process-global filter list, so
    concurrent fits on ForecastingStep's thread pool can briefly overlap;
    the worst case is a stray fit warning printed or suppressed, never a
    changed forecast.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        yield


# Prophet is imported lazily (2026-11). ``from prophet import Prophet`` pulls in
# cmdstanpy and cost ~0.6 s in every process that imports this module (each
# pytest-xdist worker, the MCP server, scripts), most of which never fit a
# Prophet model. PROPHET_AVAILABLE says whether it is installed, without
# importing it; the class is imported on first use by ``_prophet_class()`` and
# bound as the module global ``Prophet``, which is also what a plain
# ``forecasting_engine.Prophet`` attribute access resolves to (module
# ``__getattr__`` below). The fit site must keep looking the class up through
# that module global, never a function-local ``from prophet import Prophet``:
# tests patch ``forecasting_engine.Prophet`` with a fake, and a local import
# would shadow the patch. A present-but-broken install (find_spec succeeds, the
# import raises) is reported once at WARNING and every Prophet forecast is
# then the same NaN triple as an uninstalled one (CONSTRAINT #4 / #6).
try:
    PROPHET_AVAILABLE = importlib.util.find_spec("prophet") is not None
except (ImportError, ValueError):
    PROPHET_AVAILABLE = False
if not PROPHET_AVAILABLE:
    logger.debug("prophet library not available. Prophet forecasting will fall back.")

_PROPHET_IMPORT_LOCK = threading.Lock()
# The exception the lazy prophet import raised, or None while it has not
# failed. Set once; later calls then skip the import (and the warning).
_PROPHET_IMPORT_ERROR: Optional[BaseException] = None


#: Attribute on a pickled Prophet model holding the forecast made right after its
#: fit: ``{days_forward: (yhat, lower, upper)}``.
_PROPHET_FORECAST_ATTR = "_stockpy_forecast"


def _saved_prophet_forecast(model, days_forward: int) -> Optional[Tuple[float, float, float]]:
    """The finite forecast saved with ``model`` for this horizon, else None
    (an artifact from before 2026-12, another horizon, or a malformed value:
    the caller predicts as before)."""
    try:
        a, b, c = getattr(model, _PROPHET_FORECAST_ATTR)[int(days_forward)]
        out = (float(a), float(b), float(c))
    except Exception:  # noqa: BLE001 - nothing usable saved -> predict
        return None
    return out if all(math.isfinite(v) for v in out) else None


def _prophet_class() -> Optional[type]:
    """The ``prophet.Prophet`` class, imported on first use; None when unusable.

    Returns the module global ``Prophet`` when it is already bound (an earlier
    import, or a test's patched fake), else imports prophet and binds it.
    Returns None without trying when prophet is not installed, and None when
    the import failed (logged once at WARNING, then cached): the caller turns
    None into the NaN triple, never into a forecast.
    """
    global _PROPHET_IMPORT_ERROR
    cls = globals().get("Prophet")
    if cls is not None:
        return cls
    if not PROPHET_AVAILABLE or _PROPHET_IMPORT_ERROR is not None:
        return None
    with _PROPHET_IMPORT_LOCK:
        cls = globals().get("Prophet")
        if cls is not None:
            return cls
        if _PROPHET_IMPORT_ERROR is not None:
            return None
        try:
            from prophet import Prophet as _imported  # type: ignore
        except Exception as exc:  # noqa: BLE001 - broken install -> Prophet excluded (NaN), never a crash
            _PROPHET_IMPORT_ERROR = exc
            logger.warning(
                "prophet is installed but failed to import (%s: %s). Prophet forecasts "
                "are excluded (NaN) for the rest of this process.",
                type(exc).__name__, exc,
            )
            return None
        globals()["Prophet"] = _imported
        return _imported


def __getattr__(name: str) -> Any:
    """Module attribute fallback (PEP 562), only for the lazily imported ``Prophet``."""
    if name == "Prophet":
        cls = _prophet_class()
        if cls is not None:
            return cls
        raise AttributeError(
            f"module {__name__!r} has no attribute 'Prophet' (prophet is not installed or failed to import)"
        ) from _PROPHET_IMPORT_ERROR
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# Per-sector primary-forecast config: ``days`` (the Target_Days horizon for
# ARIMA / MC_Target / MC_Lower / MC_Upper) and ``model`` (the preferred model
# of _blend_with_skill's static fallback). Frozen in forecasting rebuild F4
# part 1 (2026-10) from exactly what the former runtime loader resolved to in
# the live deployment: the committed walk-forward artifact
# ``forecasting/sector_configs.json`` (generated 2026-07-30, now
# ``legacy/forecasting/sector_configs.json``) overlaid on the old hand-picked
# defaults, with the ``SECTOR_FORECAST_CONFIGS`` override empty. The artifact
# covered all 11 sectors, so these are its entries verbatim. The loader, the
# override setting and the backtest pipeline that produced the artifact are
# archived in ``legacy/``. Sectors not listed here (incl. "Unknown") keep the
# ``{"days": 60, "model": "MC"}`` fallback in generate_forecast. The
# ``model`` preference itself is removed with the F3 naive-gate flip
# (.claude/forecasting_rebuild_implementation_plan.md, F4).
SECTOR_FORECAST_CONFIGS_FROZEN: Dict[str, Dict[str, Any]] = {
    "Basic Materials": {"days": 30, "model": "ARIMA"},
    "Communication Services": {"days": 30, "model": "ARIMA"},
    "Consumer Cyclical": {"days": 30, "model": "ARIMA"},
    "Consumer Defensive": {"days": 30, "model": "MC"},
    "Energy": {"days": 30, "model": "HW"},
    "Financial Services": {"days": 30, "model": "MC"},
    "Healthcare": {"days": 30, "model": "MC"},
    "Industrials": {"days": 30, "model": "ARIMA"},
    "Real Estate": {"days": 30, "model": "MC"},
    "Technology": {"days": 30, "model": "MC"},
    "Utilities": {"days": 30, "model": "HW"},
}


# Forecasting rebuild F3: the shadow naive-gated forecast's ledger name.
from forecasting.forecast_tracker import (  # noqa: E402
    MODEL_GATED_BLEND, MODEL_MONTE_CARLO, MODEL_MONTE_CARLO_MEDIAN, MODEL_MONTE_CARLO_T,
)

# Drop reasons reported by apply_forecast_guards (forecasting rebuild F2).
GUARD_REASON_INPUT_PRICE = "input_price"
GUARD_REASON_CLAMP = "clamp"

# Minimum number of daily log returns for the realized-sigma fallback of the
# F2 clamp (realized_daily_log_sigma). Same order as the 20-day window the
# GARCH estimator itself falls back to.
REALIZED_SIGMA_MIN_RETURNS = 20

# Monte Carlo band fixes (2026-11-25, see
# docs/known_issues/forecast_mc_band_undercoverage_2026_11.md). Both ship on;
# set False (e.g. monkeypatch in a test, or edit here) to get the previous
# behavior back byte-for-byte.
#
# MC_DIVIDEND_DRIFT_ENABLED: the price history is dividend-ADJUSTED (FMP
# "dividend-adjusted" bars, a total-return series), so the drift Monte Carlo
# measures includes the dividend. Since #1376/#1412 the ledger keeps two
# outcomes: the point forecast is scored on TOTAL RETURN (``actual_price``),
# like every other model and the blend weights, and the 90% band on the PRICE
# (``actual_price_raw``), which drops by every dividend paid before the due
# date. So the Monte Carlo mean and median stay on the total-return drift, and
# with this on only the band is moved down by the dividend yield (dashboard
# column ``Div Yield``) over the horizon: ``exp(-ln(1+y) * h / 252)``, the
# exact price band of the same simulated paths (2026-11-25 follow-up).
MC_DIVIDEND_DRIFT_ENABLED = True
# MC_BAND_CALIBRATION_ENABLED: widen each symbol's Monte Carlo band by the
# factor ForecastTracker.mc_band_calibration measures from that symbol's own
# past misses (needs a tracker; never narrows the band).
MC_BAND_CALIBRATION_ENABLED = True


@dataclass(frozen=True)
class LedgerSnapshot:
    """One symbol's forecast-ledger reads, taken once before the forecasting
    worker pool (backlog C1, ``ForecastingEngine.prefetch_ledger``).

    ``generate_forecast(ledger=...)`` uses these values instead of reading
    the ledger itself, and skips its inline ``update_actuals`` when
    ``actualized`` (the prefetch already did it, in the same order: actualize
    first, then read, so the reads see this cycle's newly scored outcomes).
    Every value comes from the same helper the inline path calls, with the
    same error fallback, so a forecast is identical either way.

    ``skill_weights_by_h`` holds a horizon only when it was read; a missing
    horizon makes ``generate_forecast`` read it live."""

    symbol: str
    as_of: datetime
    actualized: bool
    gate_stats: Optional[Dict[str, Any]]
    band_scale_by_h: Dict[int, float]
    skill_weights_by_h: Dict[int, Dict[str, float]] = field(default_factory=dict)
# A reported yield at or above this is treated as bad data, not a dividend.
MC_DIVIDEND_YIELD_MAX = 1.0
# run_monte_carlo inputs are DAILY log-return drift/vol. Values above these
# cannot be a daily estimate of a tradable equity and are refused (NaN result)
# rather than guessed at / rescaled.
MC_DAILY_MU_MAX = 0.05
MC_DAILY_SIGMA_MAX = 0.5
# The ``monte_carlo_t`` shadow (2026-12) needs a Student-t with a finite
# variance to rescale to unit variance: nu must exceed 2. At nu <= 2.05 the
# scale factor sqrt((nu-2)/nu) is ~0.16 or less and the draws are dominated by
# a handful of enormous shocks, so the fit is treated as giving no usable tail
# estimate and no row is recorded (never a band from a degenerate nu).
MC_T_MIN_NU = 2.05
# 2.05 is also arch's lower bound for the Student-t nu, and the optimizer can
# stop a hair inside it (2.0500000000157312 observed): a nu within this of the
# bound is a pinned fit and is refused like nu <= 2.05.
_MC_T_NU_BOUND_TOL = 1e-6
# z of the 95th percentile of N(0, 1), 1.6448536269514722: run_monte_carlo's
# p5/p95 are exact Gaussian quantiles (2026-12 closed form, see its docstring).
_MC_Z95 = statistics.NormalDist().inv_cdf(0.95)


def realized_daily_log_sigma(
    closes: Optional[Union[pd.Series, np.ndarray, Sequence[float]]],
    min_returns: int = REALIZED_SIGMA_MIN_RETURNS,
    *,
    origin: Optional[Union[int, pd.Timestamp]] = None,
) -> Optional[float]:
    """Sample standard deviation of daily log returns over ``closes`` up to
    and including the forecast ``origin``.

    The F2 clamp's fallback scale when no GARCH sigma exists (forecasting
    rebuild F2 guard hole, 2026-11). ``origin`` is the last bar that may be
    used: an integer position, or a timestamp label when ``closes`` is a
    ``pd.Series`` (``closes.loc[:origin]``). Every bar after it is ignored,
    so the result is lookahead-free even when later bars are passed
    (``tests/test_forecasting_lookahead.py`` perturbs exactly those).
    ``origin=None`` means the last bar of ``closes`` is the origin, which is
    how ``generate_forecast`` calls it (its fit history ends at the origin by
    definition). Non-finite and non-positive
    closes are DROPPED (one bad bar must not switch the clamp off -- that
    would fail open); the bars either side of a dropped one then form a
    single multi-day return, which slightly overstates that one return's
    daily variance (a wider, i.e. more permissive, clamp band for it), never
    a fabricated value. Returns ``None`` -- never an invented sigma
    (CONSTRAINT #4) -- only when fewer than ``min_returns`` valid log
    returns remain or the std is degenerate (``< 1e-12``, the repo's
    degenerate-std guard). Pure function, never raises.
    """
    try:
        if closes is None:
            return None
        if origin is not None:
            if isinstance(closes, pd.Series) and not isinstance(origin, (int, np.integer)):
                closes = closes.loc[:origin]
            else:
                values = closes.to_numpy() if isinstance(closes, pd.Series) else closes
                closes = np.asarray(values, dtype=float)[: int(origin) + 1]
        arr = np.asarray(closes, dtype=float)
        if arr.ndim != 1 or arr.size < 2:
            return None
        arr = arr[np.isfinite(arr) & (arr > 0)]
        if arr.size < 2:
            return None
        rets = np.diff(np.log(arr))
        rets = rets[np.isfinite(rets)]
        if rets.size < max(int(min_returns), 2):
            return None
        sd = float(np.std(rets, ddof=1))
        if not math.isfinite(sd) or sd < 1e-12:
            return None
        return sd
    except Exception:  # pragma: no cover - defensive, pure math
        return None


def clean_log_returns(closes: Optional[Union[pd.Series, np.ndarray, Sequence[float]]]) -> pd.Series:
    """Daily log returns of ``closes`` with bad bars dropped first.

    Same rule as ``realized_daily_log_sigma``: non-finite and non-positive
    closes are dropped (the bars either side of one form a single multi-day
    return), then any non-finite return is dropped, so ``len()`` is the count
    of valid returns. A zero close would otherwise give +/-inf and a negative
    one NaN, silently removing Monte Carlo for the symbol. Uses only the bars
    passed in (lookahead-free). Pure; returns an empty Series on bad input.
    """
    try:
        s = closes if isinstance(closes, pd.Series) else pd.Series(np.asarray(closes, dtype=float))
        s = pd.to_numeric(s, errors="coerce").astype(float)
        s = s[np.isfinite(s) & (s > 0)]
        if len(s) < 2:
            return pd.Series(dtype=float)
        rets = np.log(s).diff().dropna()
        return rets[np.isfinite(rets)]
    except Exception:  # pragma: no cover - defensive
        return pd.Series(dtype=float)


def apply_forecast_guards(
    model_forecasts: Mapping[str, float],
    anchors: Mapping[str, Optional[float]],
    last_close: Optional[float],
    daily_sigma: Optional[float],
    horizon_days: int,
    clamp_k: float,
    input_tolerance: float,
) -> Tuple[Dict[str, float], List[Tuple[str, str, float]]]:
    """Forecasting rebuild F2 safety guards, applied where model outputs enter
    the blend. Pure function (no I/O, no settings reads) so it is directly
    testable.

    Two checks, in order, per model:

    1. **Input-price check.** If the model's anchor (starting) price differs
       from ``last_close`` by more than ``input_tolerance`` (a fraction), the
       model is dropped. Skipped when ``input_tolerance <= 0``, when
       ``last_close`` is missing, or when the model has no known anchor.
    2. **Clamp.** If ``|ln(price / last_close)| > clamp_k * daily_sigma *
       sqrt(horizon_days)``, the model is dropped. ``daily_sigma`` is a DAILY
       log-return vol (the caller converts the annualized GARCH vol with
       ``/ sqrt(252)``), so ``daily_sigma * sqrt(h)`` is the h-trading-day
       log-return standard deviation. Skipped when ``clamp_k <= 0`` or when
       ``daily_sigma`` / ``last_close`` is missing. ``generate_forecast``
       passes the GARCH daily sigma for the horizon, or -- when no GARCH
       sigma exists -- the realized daily log-return sigma of the fit history
       (:func:`realized_daily_log_sigma`, so the clamp fails closed), or
       ``None`` only when even that is unmeasurable. A sigma is never
       invented here.

    A dropped model is removed, never replaced with a made-up value. The
    blend then renormalizes over the survivors (graduated degrade). An empty
    return means no model survived; the caller's existing "no model output"
    path handles that.

    Returns ``(kept, drops)`` where ``drops`` is a list of
    ``(model_name, reason, measured_value)``: the relative anchor gap for
    ``input_price``, the |log-return| in units of ``daily_sigma * sqrt(h)``
    for ``clamp``.
    """
    kept: Dict[str, float] = {}
    drops: List[Tuple[str, str, float]] = []
    ref = float(last_close) if last_close is not None else float("nan")
    ref_ok = math.isfinite(ref) and ref > 0

    band = float("nan")
    if (clamp_k is not None and clamp_k > 0 and daily_sigma is not None
            and math.isfinite(daily_sigma) and daily_sigma > 0 and horizon_days > 0):
        band = float(daily_sigma) * math.sqrt(float(horizon_days))

    for name, price in model_forecasts.items():
        if input_tolerance is not None and input_tolerance > 0 and ref_ok:
            anchor = anchors.get(name)
            if anchor is not None and math.isfinite(anchor) and anchor > 0:
                gap = abs(float(anchor) / ref - 1.0)
                if gap > input_tolerance:
                    drops.append((name, GUARD_REASON_INPUT_PRICE, gap))
                    continue
        if ref_ok and math.isfinite(band) and price is not None and price > 0:
            z = abs(math.log(float(price) / ref)) / band
            if z > clamp_k:
                drops.append((name, GUARD_REASON_CLAMP, z))
                continue
        kept[name] = price
    return kept, drops


class ForecastingEngine:
    """Quantitative forecasting engine wrapping ARIMA, Monte Carlo,
    Holt-Winters, and Prophet models.

    Tier 2.2 addition: an optional ``ForecastTracker`` instance wires in
    forecast-coverage recording and (opt-in) skill-based ensemble blending.
    When a tracker is provided, the engine:
    1. Updates actuals for past forecasts (``tracker.update_actuals``) --
       unconditional whenever a tracker is attached.
    2. Fetches normalized inverse-RMSE weights (``tracker.get_skill_weights``)
       -- ONLY when ``settings.FORECAST_SKILL_WEIGHTING_ENABLED`` is True.
       When False (the default), this step is skipped and blending proceeds
       with an empty weights dict, identical to the cold-start case.
    3. Blends model outputs using those weights; falls back to the original
       sector-preference static blending when skill data is absent/skipped
       (cold start or the flag being off both look identical to this step).
    4. Records the new forecast prices for future validation
       (``tracker.record_forecasts``) -- unconditional whenever a tracker is
       attached. This is what backs ``ForecastTracker.get_covered_symbols()``
       and therefore ``forecast_available`` telemetry (``GET
       /data/sync-report`` / ``data.portfolio_sync.build_sync_report``), so it
       must never depend on ``FORECAST_SKILL_WEIGHTING_ENABLED``.

    In other words: attaching a tracker turns on RECORDING (steps 1 and 4)
    unconditionally; ``settings.FORECAST_SKILL_WEIGHTING_ENABLED`` separately
    and independently turns on READING THAT HISTORY BACK to blend (step 2).
    A production orchestrator that always attaches a tracker (see
    ``main_orchestrator.py::EngineContext.build``,
    ``engine/advisory.py::_build_forecasting_engine``,
    ``pipeline/production_steps.py::ForecastingStep.run``) therefore gets
    forecast-coverage telemetry regardless of the flag, while the flag alone
    still governs whether the blend itself is skill-weighted.

    The tracker is optional: ``ForecastingEngine()`` (no args, e.g. every
    ad-hoc/test/script call site) reproduces the pre-Tier-2.2 behavior
    exactly — no DB writes at all, static blending unchanged.
    """

    def __init__(self, tracker=None):
        """
        Parameters
        ----------
        tracker : ForecastTracker or None
            Optional skill tracker.  When ``None`` (default), skill-weighted
            blending is disabled and the original static logic is used.
        """
        from forecasting.forecast_tracker import ForecastTracker  # local import avoids circularity
        self._tracker: Optional[ForecastTracker] = tracker if isinstance(tracker, ForecastTracker) else None

        # Configuration: Target Days + static-fallback preferred model by
        # sector (frozen in F4 part 1; see SECTOR_FORECAST_CONFIGS_FROZEN).
        self.sector_configs = {k: dict(v) for k, v in SECTOR_FORECAST_CONFIGS_FROZEN.items()}

        # Forecasting rebuild F2: per-engine guard counters. generate_forecast
        # runs inside ForecastingStep's ThreadPoolExecutor with ONE shared
        # engine, so every update goes through this lock. ForecastingStep pops
        # them once per cycle (pop_guard_stats) for one aggregated log line.
        self._guard_lock = threading.Lock()
        self._guard_stats: Dict[str, int] = {}
        # 2026-11-24: per-phase wall-clock seconds summed over every
        # generate_forecast call (all worker threads) since the last
        # pop_phase_timings(). Measurement only: never read by any forecast.
        self._phase_lock = threading.Lock()
        self._phase_seconds: Dict[str, float] = {}
        self._phase_symbols = 0

    def _bump_guard_stat(self, key: str, n: int = 1) -> None:
        with self._guard_lock:
            self._guard_stats[key] = self._guard_stats.get(key, 0) + n

    def _add_phase(self, key: str, seconds: float) -> None:
        # getattr: an engine built without __init__ (test doubles) just
        # records nothing -- a timer must never break a forecast.
        lock = getattr(self, "_phase_lock", None)
        if lock is None:
            return
        with lock:
            self._phase_seconds[key] = self._phase_seconds.get(key, 0.0) + float(seconds)

    def _count_phase_symbol(self) -> None:
        lock = getattr(self, "_phase_lock", None)
        if lock is None:
            return
        with lock:
            self._phase_symbols += 1

    @contextlib.contextmanager
    def _phase(self, key: str) -> Iterator[None]:
        """Add the block's wall-clock time to phase ``key`` (measurement
        only; the block's result and exceptions pass through unchanged)."""
        t0 = time.perf_counter()
        try:
            yield
        finally:
            self._add_phase(key, time.perf_counter() - t0)

    def pop_phase_timings(self) -> Dict[str, Any]:
        """Return and reset the per-phase timers accumulated since the last
        pop: ``{"symbols": n, "seconds": {phase: s}}``. Phases: ``total``
        (whole generate_forecast), ``fits`` (ARIMA + Holt-Winters fits and
        their per-horizon forecasts), ``prophet``,
        ``monte_carlo``, ``garch_sigma``, ``tracker_read`` (naive-gate stats
        and skill-weight reads) and ``tracker_write`` (update_actuals and
        record_forecasts, including any wait for the tracker lock). Seconds
        are summed over worker threads, so they can exceed the step's wall
        time."""
        lock = getattr(self, "_phase_lock", None)
        if lock is None:
            return {"symbols": 0, "seconds": {}}
        with lock:
            out = {"symbols": self._phase_symbols, "seconds": dict(self._phase_seconds)}
            self._phase_seconds = {}
            self._phase_symbols = 0
        return out

    def ledger_batch(self) -> "contextlib.AbstractContextManager":
        """``ForecastTracker.batch()`` of the attached tracker (one commit for
        one symbol's ledger writes), or a no-op context without one."""
        from forecasting.forecast_tracker import ForecastTracker
        tracker = getattr(self, "_tracker", None)
        if isinstance(tracker, ForecastTracker):
            return tracker.batch()
        return contextlib.nullcontext()

    # -- forecast-ledger calls (backlog C1) --------------------------------
    # Each helper is the exact try/except block generate_forecast used to run
    # inline; generate_forecast and prefetch_ledger both call them, so the
    # values (and the error fallbacks) cannot drift apart.

    def _ledger_update_actuals(self, symbol: str, horizons: Sequence[int], current_price: float,
                               now_utc: datetime, cycle_bars: Optional[pd.DataFrame]) -> None:
        try:
            with self._phase("tracker_write"):
                self._tracker.update_actuals(
                    symbol, list(horizons), current_price, now_utc,
                    cycle_bars=cycle_bars,
                )
        except Exception as _exc:
            logger.debug("ForecastTracker.update_actuals skipped for %s: %s", symbol, _exc)

    def _ledger_gate_stats(self, symbol: str, horizons: Sequence[int], window_days: Any,
                           now_utc: datetime) -> Dict[str, Any]:
        try:
            with self._phase("tracker_read"):
                return self._tracker.naive_gate_stats(
                    symbol, horizons, window_days=window_days, as_of=now_utc,
                )
        except Exception as _exc:
            logger.debug("ForecastTracker.naive_gate_stats skipped for %s: %s", symbol, _exc)
            return {"by_horizon": {}, "reason": "error"}

    def _ledger_band_scales(self, symbol: str, needed_horizons: Sequence[int],
                            now_utc: datetime) -> Dict[int, float]:
        band_scale_by_h: Dict[int, float] = {}
        try:
            with self._phase("tracker_read"):
                _cal = self._tracker.mc_band_calibration(
                    symbol, needed_horizons, as_of=now_utc,
                )
            band_scale_by_h = self._band_scales_from_calibration(_cal)
        except Exception as _exc:
            logger.debug("ForecastTracker.mc_band_calibration skipped for %s: %s", symbol, _exc)
            band_scale_by_h = {}
        return band_scale_by_h

    @staticmethod
    def _band_scales_from_calibration(cal: Mapping[str, Any]) -> Dict[int, float]:
        band_scale_by_h: Dict[int, float] = {}
        for _h, _info in (cal.get("by_horizon") or {}).items():
            _k = float(_info.get("scale", 1.0))
            if math.isfinite(_k) and _k > 0:
                band_scale_by_h[int(_h)] = _k
        return band_scale_by_h

    def _ledger_skill_weights(self, symbol: str, h: int) -> Dict[str, float]:
        skill_weights: Dict[str, float] = {}
        try:
            from settings import settings as _settings
            if _settings.FORECAST_SKILL_WEIGHTING_ENABLED:
                with self._phase("tracker_read"):
                    skill_weights = self._tracker.get_skill_weights(
                        symbol, h,
                        window_days=_settings.FORECAST_SKILL_WINDOW_DAYS,
                        min_obs=_settings.FORECAST_SKILL_MIN_OBS,
                    )
        except Exception as _exc:
            logger.debug("ForecastTracker.get_skill_weights skipped for %s h=%d: %s", symbol, h, _exc)
        return skill_weights

    FORECAST_HORIZONS: Tuple[int, ...] = (10, 30, 60, 90)

    def target_days_for(self, row: Union[pd.Series, Mapping[str, Any]]) -> int:
        """The sector's ``Target_Days``, the same lookup ``generate_forecast``
        does (``sector_configs``, 60 days for an unlisted sector)."""
        sector = row.get('sector', 'Unknown')
        return int(self.sector_configs.get(sector, {"days": 60, "model": "MC"})['days'])

    def prefetch_ledger(
        self,
        items: Sequence[Tuple[Union[pd.Series, Mapping[str, Any]], float, Optional[pd.DataFrame], bool]],
        now_utc: datetime,
        *,
        should_write: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, "LedgerSnapshot"]:
        """Backlog C1: every symbol's ledger reads (and, when it persists, its
        ``update_actuals``), on the calling thread, BEFORE the worker pool.

        ``items`` are ``(row, current_price, cycle_bars, persist)``. Phase A
        actualizes every persisting symbol (one commit each, as before: one
        symbol's failure never rolls back another's scored actuals); phase B
        then reads the gate stats, band calibration and skill weights, so they
        see this cycle's newly scored outcomes, exactly as the inline order
        did. ``should_write`` is the caller's write-time check
        (``pipeline/cycle_abandon.should_persist``), called before EACH
        symbol's ``update_actuals``: once it returns False (the cycle was
        abandoned mid-prefetch) the remaining symbols are not actualized and
        their snapshots carry ``actualized=False``, so ``generate_forecast``'s
        own per-call persist check governs them. Returns
        ``{SYMBOL: LedgerSnapshot}``; no tracker -> ``{}``.
        Never raises (each call keeps its own fallback)."""
        if self._tracker is None:
            return {}
        horizons = list(self.FORECAST_HORIZONS)
        prepared = []
        for row, price, cycle_bars, persist in items:
            symbol = str(row.get('Symbol', row.get('Ticker', 'UNKNOWN'))).upper()
            if not (_positive_price(price)):
                continue  # generate_forecast returns before any ledger call
            actualized = bool(persist)
            if actualized and should_write is not None:
                try:
                    actualized = bool(should_write())
                except Exception:  # noqa: BLE001 -- fail closed: no write
                    actualized = False
            if actualized:
                self._ledger_update_actuals(symbol, horizons, price, now_utc, cycle_bars)
            prepared.append((row, symbol, actualized))
        out: Dict[str, LedgerSnapshot] = {}
        gate = self._read_naive_gate_settings()
        needed_by: Dict[str, List[int]] = {}
        meta: Dict[str, bool] = {}
        for row, symbol, actualized in prepared:
            try:
                target_days = self.target_days_for(row)
            except Exception:  # noqa: BLE001 -- generate_forecast reads it itself
                continue
            needed_by[symbol] = sorted(set(horizons) | {target_days})
            meta[symbol] = actualized
        syms = list(needed_by)
        if not syms:
            return out
        # Phase B, the reads: one multi-symbol query per read (per horizon
        # for the skill weights) instead of ~6 per symbol. Same SQL and
        # computation as the single-symbol reads (ForecastTracker *_many),
        # all anchored at the step's one now_utc. The *_many reads never
        # raise: a failed chunk query is re-read symbol by symbol inside the
        # tracker, so a transient failure costs only the symbols whose own
        # read fails. The except branches below are a belt-and-braces
        # fallback to the single-symbol helpers for an unexpected raise.
        tr = self._tracker
        try:
            with self._phase("tracker_read"):
                gates = tr.naive_gate_stats_many(syms, horizons, gate["window_days"], now_utc)
        except Exception as _exc:  # noqa: BLE001
            logger.debug("ForecastTracker.naive_gate_stats_many failed (%s); reading per symbol.", _exc)
            gates = {s_: self._ledger_gate_stats(s_, horizons, gate["window_days"], now_utc) for s_ in syms}
        bands: Dict[str, Dict[int, float]] = {s_: {} for s_ in syms}
        if MC_BAND_CALIBRATION_ENABLED:
            try:
                with self._phase("tracker_read"):
                    cals = tr.mc_band_calibration_many(needed_by, as_of=now_utc)
                bands = {s_: self._band_scales_from_calibration(cals[s_]) for s_ in syms}
            except Exception as _exc:  # noqa: BLE001
                logger.debug("ForecastTracker.mc_band_calibration_many failed (%s); reading per symbol.", _exc)
                bands = {s_: self._ledger_band_scales(s_, needed_by[s_], now_utc) for s_ in syms}
        skills: Dict[str, Dict[int, Dict[str, float]]] = {s_: {} for s_ in syms}
        try:
            from settings import settings as _settings
            weighting = bool(_settings.FORECAST_SKILL_WEIGHTING_ENABLED)
            win, mobs = _settings.FORECAST_SKILL_WINDOW_DAYS, _settings.FORECAST_SKILL_MIN_OBS
        except Exception:  # noqa: BLE001
            weighting = False
        for h in horizons:
            if not weighting:
                for s_ in syms:
                    skills[s_][h] = {}
                continue
            try:
                with self._phase("tracker_read"):
                    by_s = tr.get_skill_weights_many(syms, h, window_days=win, min_obs=mobs,
                                                     as_of=now_utc)
                for s_ in syms:
                    skills[s_][h] = by_s.get(s_, {})
            except Exception as _exc:  # noqa: BLE001
                logger.debug("ForecastTracker.get_skill_weights_many(h=%d) failed (%s); per symbol.", h, _exc)
                for s_ in syms:
                    skills[s_][h] = self._ledger_skill_weights(s_, h)
        for s_ in syms:
            out[s_] = LedgerSnapshot(s_, now_utc, meta[s_], gates.get(s_), bands[s_], skills[s_])
        return out

    def flush_ledger_records(self, records: Sequence[Tuple[tuple, Dict[str, Any]]], *,
                             persist: bool) -> Dict[str, int]:
        """Backlog C1: write the ``record_forecasts`` calls the worker pool
        buffered (``generate_forecast(record_sink=...)``) in one commit, AFTER
        the pool. ``persist`` is the caller's write-time check
        (``pipeline/cycle_abandon.should_persist``): False writes nothing.
        When the batch's one commit does not land (it failed and was rolled
        back: ``ForecastTracker.last_batch_committed``) or the block raised,
        every call is retried on its own, each committing by itself, so one
        bad row or one failed commit cannot lose the cycle's records.
        ``written``/``failed`` count each call's own result
        (``record_forecasts`` returns False when it caught an error; a
        tracker that returns nothing counts as written).
        Returns ``{"written", "dropped", "failed"}``. Never raises."""
        stats = {"written": 0, "dropped": 0, "failed": 0}
        if not records:
            return stats
        if not persist or self._tracker is None:
            stats["dropped"] = len(records)
            return stats

        def _write(args: tuple, kwargs: Dict[str, Any]) -> bool:
            with self._phase("tracker_write"):
                return self._tracker.record_forecasts(*args, **kwargs) is not False

        from forecasting.forecast_tracker import ForecastTracker
        try:
            results = []
            with self.ledger_batch():
                for args, kwargs in records:
                    results.append(_write(args, kwargs))
            landed = True
            if isinstance(self._tracker, ForecastTracker):
                landed = self._tracker.last_batch_committed() is not False
            if landed:
                stats["written"] = sum(1 for ok in results if ok)
                stats["failed"] = len(results) - stats["written"]
                return stats
            logger.warning("Forecast ledger batch commit did not land; writing %d records one by one.",
                           len(records))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Forecast ledger batch flush failed (%s); writing %d records one by one.",
                           exc, len(records))
        for args, kwargs in records:
            try:
                ok = _write(args, kwargs)
            except Exception as _exc:  # noqa: BLE001
                ok = False
                logger.debug("ForecastTracker.record_forecasts skipped for %s h=%s: %s",
                             args[0] if args else "?", args[1] if len(args) > 1 else "?", _exc)
            stats["written" if ok else "failed"] += 1
        return stats

    def pop_guard_stats(self) -> Dict[str, int]:
        """Return and reset the F2 guard counters accumulated since the last
        pop. Keys: ``dropped_clamp``, ``dropped_input_price`` (model drops,
        counted per symbol x horizon x model), ``all_dropped_horizons``
        (symbol x horizon with no surviving model), ``sigma_unavailable``
        (symbols the clamp was skipped for: no GARCH sigma and no
        measurable realized sigma), ``sigma_realized_fallback`` (symbols
        clamped against the realized daily sigma because no GARCH sigma
        existed), ``no_reference_close`` (symbols with no price history to
        check against), F3 naive gate:
        ``gate_admitted_horizons`` /
        ``gate_naive_horizons`` (symbol x horizon where the gate admitted a
        model / fell back to naive; counted in shadow mode too) and
        ``gate_stats_unavailable`` (the ledger read failed)."""
        with self._guard_lock:
            out = dict(self._guard_stats)
            self._guard_stats = {}
        return out

    @staticmethod
    def _naive_gated_forecast(
        gate_stats: Optional[Mapping[str, Any]],
        horizon: int,
        model_forecasts: Mapping[str, float],
        current_price: float,
        gate: Mapping[str, Any],
    ) -> Tuple[Optional[float], Optional[Dict[str, Any]], bool]:
        """Forecasting rebuild F3: the gated forecast for one horizon.

        Returns ``(gated_price, decision, trusted)``:

        * ``(None, None, False)`` when the gate was not evaluated
          (``gate_stats is None``: no tracker attached).
        * Otherwise ``decision`` is :func:`compute_naive_gate`'s output over
          this cycle's GUARDED ``model_forecasts`` (so an F2-dropped model can
          never be admitted), and ``gated_price`` is the inverse-median-log-
          error weighted average of the admitted models, or ``current_price``
          (naive) when nothing was admitted.
        * ``trusted`` is False when the stats read failed (reason
          ``"error"``); the decision is then naive (no evidence), and the
          caller does not record a shadow row for it.

        Naive is ``current_price`` -- the same value recorded as the
        ``naive`` ledger row, so a gate fallback scores exactly like naive.
        Never raises.
        """
        if gate_stats is None:
            return None, None, False
        from forecasting.forecast_tracker import compute_naive_gate

        trusted = isinstance(gate_stats, Mapping) and gate_stats.get("reason") != "error"
        stats_h: Mapping[str, Any] = {}
        if trusted:
            by_h = gate_stats.get("by_horizon")
            if isinstance(by_h, Mapping):
                candidate = by_h.get(horizon, {})
                if isinstance(candidate, Mapping):
                    stats_h = candidate
        try:
            decision = compute_naive_gate(
                stats_h, model_forecasts.keys(),
                min_improvement=float(gate["min_improvement"]),
                min_obs=int(gate["min_obs"]),
                equal_weight_shrink=float(gate.get("equal_weight_shrink", 0.0)),
                max_p_value=float(gate.get("max_p_value", 0.05)),
            )
        except Exception as exc:  # pragma: no cover - pure function, defensive
            logger.debug("compute_naive_gate failed for h=%d: %s", horizon, exc)
            decision = {"weights": {}, "admitted": [], "rejected": {}, "fallback_to_naive": True}
            trusted = False
        weights = decision["weights"]
        if decision["fallback_to_naive"] or not weights:
            return float(current_price), decision, trusted
        gated = sum(float(model_forecasts[m]) * w for m, w in weights.items())
        return float(gated), decision, trusted

    @staticmethod
    def _read_naive_gate_settings() -> Dict[str, Any]:
        """Forecasting rebuild F3 settings, read per call (live_safe) so a
        runtime flip takes effect on the next forecast. ``window_days`` is
        the live skill blend's own window (``FORECAST_SKILL_WINDOW_DAYS``),
        so the gate and the blend it replaces judge models over the same
        history. Never raises: a settings hiccup yields the shadow-only
        defaults (gate OFF)."""
        out: Dict[str, Any] = {
            "enabled": False, "min_improvement": 0.005, "min_obs": 60, "window_days": 180,
            "equal_weight_shrink": 0.0, "max_p_value": 0.05,
        }
        try:
            from settings import settings as _s
            out["enabled"] = bool(getattr(_s, "FORECAST_NAIVE_GATE_ENABLED", False))
            out["min_improvement"] = float(getattr(_s, "FORECAST_NAIVE_GATE_MIN_IMPROVEMENT", 0.005))
            out["min_obs"] = int(getattr(_s, "FORECAST_NAIVE_GATE_MIN_OBS", 60))
            out["max_p_value"] = float(getattr(_s, "FORECAST_NAIVE_GATE_MAX_P_VALUE", 0.05))
            out["window_days"] = int(getattr(_s, "FORECAST_SKILL_WINDOW_DAYS", 180))
            out["equal_weight_shrink"] = float(
                getattr(_s, "FORECAST_NAIVE_GATE_EQUAL_WEIGHT_SHRINK", 0.0)
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("naive gate settings unavailable, using defaults: %s", exc)
        return out

    # =========================================================================
    # CORE MODELS
    # =========================================================================
    
    @staticmethod
    def shrink_drift(mu: float, sigma: float, n: int) -> float:
        """Shrink the trailing mean daily log return toward 0 before Monte
        Carlo extrapolates it over h days (2026-11-19 review, finding 12).

        The raw trailing mean made every Monte Carlo forecast "the last two
        years' trend continues": recent winners got a built-in bullish target
        from drift alone, and the naive gate showed it almost never beat a
        random walk. The sample mean of n daily log returns has standard
        error ``se = sigma / sqrt(n)`` and t-statistic ``t = mu / se``; the
        estimate kept is

            mu * max(0, 1 - 1 / t**2)

        -- the positive-part shrinkage factor of an empirical-Bayes normal
        prior ``mu_true ~ N(0, tau^2)`` with ``tau^2`` estimated by moments as
        ``max(0, mu^2 - se^2)`` (James-Stein form). A drift that is not
        distinguishable from 0 (``|t| <= 1``) is dropped entirely; a strongly
        measured one (``|t| = 3`` keeps 89%) is kept almost whole. Sign is
        preserved; the magnitude never grows.

        Measured 2026-11-19 (rolling origins on 22 cached symbols, 360-bar
        windows; see ``.claude/forecast_review_2026_11_19_fixes_walkthrough.md``):
        Monte Carlo's median |log error| relative to naive at h=30 went
        1.020 -> 0.979, and its mean forecast log return 1.9% -> 1.3%.

        Unmeasurable inputs return NaN, never 0.0 (CONSTRAINT #4): a
        non-finite / non-numeric ``mu`` or ``sigma``, a negative ``sigma`` or
        fewer than 2 returns (no standard error). ``run_monte_carlo`` then
        returns NaN and Monte Carlo is excluded, exactly as for an unmeasured
        raw mean. A zero-volatility series (``sigma < 1e-12``) has an
        unbounded t-statistic, so its drift is kept whole.
        """
        try:
            mu_f = float(mu)
            sigma_f = float(sigma)
            n_i = int(n)
        except (TypeError, ValueError):
            return float("nan")
        if not (math.isfinite(mu_f) and math.isfinite(sigma_f)) or sigma_f < 0 or n_i < 2:
            return float("nan")
        if sigma_f < 1e-12:
            return mu_f
        t2 = (mu_f / (sigma_f / math.sqrt(n_i))) ** 2
        if t2 <= 1.0:
            return 0.0
        return mu_f * (1.0 - 1.0 / t2)

    @staticmethod
    def dividend_daily_log_drift(annual_yield: Any) -> Optional[float]:
        """Daily log-price drift a dividend yield removes from a total-return
        drift: ``ln(1 + y) / 252``.

        A stock paying a fraction ``y`` of its price per year in dividends
        drops by about that much in price (each ex-dividend date lowers the
        price by the dividend), so on a dividend-adjusted (total-return)
        history ``price log-drift = total-return log-drift - ln(1 + y)``
        (continuous-yield approximation; ``ln(1.2) / 252 = 0.072%`` a day for a
        20% yielder, about 2.2% over 30 trading days).

        ``y`` is the fraction the rest of the platform uses
        (``FundamentalDataDTO.dividend_yield``; 0.05 = 5%). Returns ``0.0``
        for ``y == 0`` (a measured non-payer) and ``None`` -- "unknown",
        leave the drift as it is -- for a missing, non-numeric, non-finite,
        negative or implausible (``>= MC_DIVIDEND_YIELD_MAX``) value. Never a
        made-up yield (CONSTRAINT #4). Never raises.
        """
        try:
            if annual_yield is None or isinstance(annual_yield, bool):
                return None
            y = float(annual_yield)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(y) or y < 0.0 or y >= MC_DIVIDEND_YIELD_MAX:
            return None
        if y == 0.0:
            return 0.0
        return math.log1p(y) / 252.0

    def run_monte_carlo(self, start_price: float, mu: float, sigma: float, days_forward: int, simulations: int = 4000, seed: Optional[int] = None, return_median: bool = False, band_scale: float = 1.0, band_log_shift: float = 0.0):
        """
        Geometric Brownian Motion terminal-price statistics, in CLOSED FORM.

        Returns ``(mean, p5, p95)`` of the terminal price. With
        ``return_median=True`` it returns ``(mean, p5, p95, median)``. Since the 2026-12 forecast review the MEDIAN is the
        published Monte Carlo point forecast (the blend input, ``MC_Target``,
        the ``monte_carlo_median`` ledger row): with the drift shrunk to 0
        for most symbols the lognormal mean sits above it by
        ``exp(sigma^2 T / 2)``, a variance-only upward bias, and the
        ledger's median |log error| is minimised by the median. The mean is
        still recorded as the measurement-only ``monte_carlo`` row (with the
        band). The return order is unchanged for compatibility, so callers
        that publish a point forecast pass ``return_median=True`` and take
        index 3. Every early return carries the same fourth element (NaN on
        a failure).

        F-05 FIX: Explicit daily-units contract enforced.
        IMPORTANT: mu and sigma MUST be expressed as DAILY values (i.e. daily log-return
        mean and std). Out-of-range values (``|mu| > MC_DAILY_MU_MAX`` or
        ``sigma > MC_DAILY_SIGMA_MAX``) are refused with a NaN result and a
        warning; they are NOT rescaled (the former "looks annualized"
        heuristic narrowed genuine daily sigmas above 0.20 by ~16x).

        Formula: S_T = S_0 * exp(mu*T + sigma*sqrt(T)*Z), Z ~ N(0,1)

        Closed form (2026-12): the terminal log-return is the sum of T i.i.d.
        N(mu, sigma^2) daily draws, so it is EXACTLY N(mu*T, sigma^2*T), and
        ``median = S0*exp(mu*T)``, ``mean = S0*exp(mu*T + sigma^2*T/2)``,
        ``p5/p95 = S0*exp(mu*T -/+ z*sigma*sqrt(T))`` with
        ``z = Phi^-1(0.95)``. The former 4000-path simulation only estimated
        these numbers, with about ``0.02*sigma*sqrt(T)`` of log sampling noise
        (and ~3.6 ms per call). ``simulations`` and ``seed`` are kept for
        call-site compatibility but no longer affect the result (a
        non-positive ``simulations`` still returns the start-price tuple, as
        before); no random numbers are drawn. The Student-t shadow
        (:meth:`_mc_student_t_band`) is still simulated: a sum of t shocks
        has no closed form.

        ``mu`` here is the mean of the log-returns themselves (e.g.
        ``log_returns.mean()``), which already sits ``-0.5*sigma^2`` below the
        arithmetic-return drift by construction (Jensen's inequality / Ito).
        Subtracting ``0.5*sigma^2`` a second time here was a double
        correction that systematically depressed every Monte Carlo band --
        see docs/known_issues/forecast_ito_double_correction_and_horizon_units.md
        (F1). ``E[S_T] = S_0 * exp((mu + 0.5*sigma^2)*T)``, which is a
        consequence of this formula (lognormal mean), not something to
        subtract out of the simulated path.

        ``band_scale`` (default 1.0 = unchanged) widens the published p5/p95
        band in log space around the MEDIAN:
        ``p = median * (p_raw / median) ** band_scale``. The mean and the
        median themselves are untouched, so the Monte Carlo point forecast
        (the median) and the blend do not move. It is the calibration factor
        ``ForecastTracker.mc_band_calibration`` measures (2026-11-25); a
        non-finite or non-positive value is ignored (treated as 1.0).

        ``band_log_shift`` (default 0.0 = unchanged) then multiplies p5 and
        p95 by ``exp(band_log_shift)``, again leaving the mean and the median
        alone. ``generate_forecast`` passes ``-dividend_daily_log_drift(y) * h``
        so the band is the PRICE band of the same paths (a dividend payer's
        price ends lower than its total return by the dividends paid), while
        the mean and the median stay total-return forecasts. Under GBM this equals running
        the simulation with the drift lowered by the dividend, draw for draw.
        A non-finite value is ignored.
        """
        nan_triplet = (float('nan'),) * (4 if return_median else 3)
        try:
            # A non-positive or non-finite start price has no lognormal forecast:
            # NaN, never a band of negative prices (batch review 31).
            if not (math.isfinite(float(start_price)) and float(start_price) > 0):
                return nan_triplet
            if days_forward <= 0 or simulations <= 0:
                return (start_price,) * (4 if return_median else 3)

            # No measured drift/vol (no price history) -> no Monte Carlo
            # forecast. NaN, never an invented mu/sigma: generate_forecast's
            # `m_res > 0` test then excludes Monte Carlo from the blend, the
            # ledger and the Forecast_{h}_Is_Fallback count (CONSTRAINT #4).
            try:
                if not (math.isfinite(float(mu)) and math.isfinite(float(sigma))) or float(sigma) < 0:
                    return nan_triplet
            except (TypeError, ValueError):
                return nan_triplet

            # F-05 GUARD (2026-12 rewrite): mu and sigma are DAILY log-return
            # drift/vol. A value above the bounds cannot be a daily estimate
            # of a tradable equity (it is almost surely annualized or
            # corrupted), so it is refused, never rescaled: the old
            # "looks annualized" heuristic silently divided a genuine daily
            # sigma in (0.20, 0.5] by sqrt(252) (bands ~16x too narrow).
            # NaN, never a guessed value (CONSTRAINT #4).
            if abs(float(mu)) > MC_DAILY_MU_MAX or float(sigma) > MC_DAILY_SIGMA_MAX:
                logger.warning(
                    "Monte Carlo: mu=%.4f / sigma=%.4f outside the daily-units bounds "
                    "(|mu| <= %.2f, sigma <= %.2f); no forecast (inputs must be DAILY "
                    "log-return drift/vol).",
                    float(mu), float(sigma), MC_DAILY_MU_MAX, MC_DAILY_SIGMA_MAX,
                )
                return nan_triplet

            # Closed form (see the docstring): the terminal log-return is
            # exactly N(mu*T, sigma^2*T). mu is the mean of the log returns
            # (not mu - 0.5*sigma^2, see above), and sigma is daily.
            m, sg, T = float(mu), float(sigma), int(days_forward)
            s0 = float(start_price)
            drift = m * T
            spread = sg * math.sqrt(T)
            median = s0 * math.exp(drift)
            mean = s0 * math.exp(drift + 0.5 * spread * spread)
            p5 = s0 * math.exp(drift - _MC_Z95 * spread)
            p95 = s0 * math.exp(drift + _MC_Z95 * spread)
            try:
                k = float(band_scale)
            except (TypeError, ValueError):
                k = 1.0
            if math.isfinite(k) and k > 0 and k != 1.0 and median > 0 and p5 > 0 and p95 > 0:
                p5 = median * float(np.exp(k * np.log(p5 / median)))
                p95 = median * float(np.exp(k * np.log(p95 / median)))
            try:
                shift = float(band_log_shift)
            except (TypeError, ValueError):
                shift = 0.0
            if math.isfinite(shift) and shift != 0.0:
                p5 = p5 * math.exp(shift)
                p95 = p95 * math.exp(shift)
            stats = (float(mean), float(p5), float(p95))
            if return_median:
                return stats + (float(median),)
            return stats
        except Exception as e:
            # NaN, not start_price x3: a flat 0% "forecast" here would be
            # read downstream as genuine model output (CONSTRAINT #4/#6).
            logger.error(f"Monte Carlo computation failed: {e}")
            return nan_triplet

    def _mc_student_t_band(self, start_price: float, mu: float, sigma: float, nu: Optional[float],
                           days_forward: int, simulations: int = 4000, seed: Optional[int] = None,
                           band_log_shift: float = 0.0) -> Optional[Tuple[float, float, float]]:
        """The ``monte_carlo_t`` SHADOW band (2026-12): measurement only.

        Same model as :meth:`run_monte_carlo` (same daily drift convention
        -- the terminal log-return is ``mu*T`` plus the summed daily shocks,
        no Ito term, since ``mu`` is already the mean of the log returns)
        except that each daily shock is a Student-t draw
        with the GJR-GARCH fit's own ``nu``, rescaled to UNIT variance by
        ``sqrt((nu-2)/nu)`` and then multiplied by ``sigma``, so the per-day
        variance matches the Gaussian simulation exactly and only the shape
        differs. A sum of t shocks has no closed form, so this band is still
        SIMULATED (seed ``FORECAST_MC_RANDOM_SEED``, 4000 paths), while the
        Gaussian band it is compared with is exact since 2026-12: the t row
        carries its own sampling noise (about ``0.02*sigma*sqrt(T)`` in log
        terms). The dividend ``band_log_shift`` is applied to p5/p95 the same
        way; the calibration ``band_scale`` is NOT (it was measured on the
        Gaussian band and would hide the comparison this row exists for).

        Returns ``(point, p5, p95)``, where ``point = start_price *
        exp(mu * T)`` is the median of the terminal price (the shocks are
        symmetric about 0), or ``None`` when there is nothing honest to
        record: non-finite inputs, ``mu``/``sigma`` outside the same daily
        bounds ``run_monte_carlo`` refuses, ``nu`` missing, non-finite or
        ``<= MC_T_MIN_NU``, or any failure. Never feeds a published value.
        """
        try:
            from settings import settings as _settings
            s0, m, sg = float(start_price), float(mu), float(sigma)
            T, n = int(days_forward), int(simulations)
            if nu is None:
                return None
            v = float(nu)
            if not all(math.isfinite(x) for x in (s0, m, sg, v)):
                return None
            if s0 <= 0 or sg < 0 or T <= 0 or n <= 0 or v <= MC_T_MIN_NU + _MC_T_NU_BOUND_TOL:
                return None
            if abs(m) > MC_DAILY_MU_MAX or sg > MC_DAILY_SIGMA_MAX:
                return None
            mc_seed = seed if seed is not None else getattr(_settings, "FORECAST_MC_RANDOM_SEED", None)
            rng = np.random.default_rng(mc_seed)
            shock = rng.standard_t(v, (n, T)) * math.sqrt((v - 2.0) / v)
            total_log_return = m * T + sg * np.sum(shock, axis=1)
            terminal = s0 * np.exp(total_log_return)
            p5 = float(np.percentile(terminal, 5))
            p95 = float(np.percentile(terminal, 95))
            point = s0 * math.exp(m * T)
            try:
                shift = float(band_log_shift)
            except (TypeError, ValueError):
                shift = 0.0
            if math.isfinite(shift) and shift != 0.0:
                p5 *= math.exp(shift)
                p95 *= math.exp(shift)
            if not all(math.isfinite(x) and x > 0 for x in (point, p5, p95)):
                return None
            return point, p5, p95
        except Exception as exc:  # noqa: BLE001 - a shadow never breaks the forecast
            logger.debug("Student-t Monte Carlo shadow failed: %s", exc)
            return None

    def _get_last_forecast_value(self, forecast):
        """Extracts the last value from a forecast result."""
        if hasattr(forecast, 'iloc'):
            return float(forecast.iloc[-1])
        if isinstance(forecast, (list, np.ndarray)) and len(forecast) > 0:
            return float(forecast[-1])
        return float(forecast)

    def run_arima_fit(self, history: np.ndarray, order=(1,1,1)):
        """Fits an ARIMA model ONCE (horizon-independent). Returns the fitted model
        or None on insufficient history / fit failure.

        Split out of run_arima so a single fit can serve every forecast horizon
        (the fit does not depend on days_forward). Mirrors run_arima's guards:
        <30 rows or any exception -> None (the forecast helper then returns NaN).

        Fit with ``trend='n'``: with ``d=1`` a ``trend='t'`` term is a constant
        drift on the differenced series, i.e. the window's average daily move
        extrapolated over h days (2026-11-19 review, finding 12). Measured on
        22 cached symbols (360-bar windows, rolling origins), dropping it moved
        the h=30 median |log error| from 1.028x to 1.008x naive and the mean
        forecast log return from +0.69% to +0.02%.
        """
        if len(history) < 30:
            return None
        try:
            with _quiet_fit_warnings():
                # trend='n': no drift on the differenced series (see docstring).
                model = ARIMA(history, order=order, trend='n')
                return model.fit()
        except Exception:
            return None

    def forecast_from_arima_fit(self, fitted, days_forward: int) -> float:
        """Forecasts from a pre-fitted ARIMA model. None or a forecast failure ->
        NaN (run_arima's insufficient-history / fit-failure sentinel)."""
        if fitted is None:
            return float('nan')
        try:
            with _quiet_fit_warnings():
                forecast = fitted.forecast(steps=days_forward)
            return self._get_last_forecast_value(forecast)
        except Exception:
            return float('nan')

    def run_arima(self, history: np.ndarray, days_forward: int, order=(1,1,1)) -> float:
        """Runs ARIMA model. Returns forecast price.

        Back-compat shim: fit once + forecast once via run_arima_fit /
        forecast_from_arima_fit (NaN on insufficient history or failure).
        """
        return self.forecast_from_arima_fit(self.run_arima_fit(history, order=order), days_forward)

    # Holt-Winters candidates, most parsimonious first so an exact AICc tie
    # keeps the level-only model: (trend, damped_trend).
    _HW_CANDIDATES = ((None, False), ("add", True), ("add", False))

    def run_holt_winters_fit(self, history: np.ndarray):
        """Fits the Holt-Winters candidates ONCE on the full history and returns
        the one with the lowest AICc (horizon-independent).

        Candidates: level only (simple exponential smoothing), additive damped
        trend, additive trend. The level-only model competes so a trend is used
        only when the data support it (2026-11-19 review, finding 12: the old
        grid always fit an additive trend, i.e. extrapolated the window's
        drift).

        Selection is by AICc on the full history, not by a 5-bar holdout MSE.
        A 5-bar holdout is too noisy to tell a trend from none: on 22 cached
        symbols (360-bar windows, rolling origins) it picked a trend 63% of the
        time and its h=30 median |log error| stayed 1.018x naive, the same as
        the always-trend grid; 30- and 60-bar holdouts did no better (1.021x,
        1.012x). AICc charges the trend's two extra parameters: it picked
        level only 87% of the time and gave 1.003x naive at h=30 (1.008x at
        h=10, vs 1.009x for the always-trend grid).

        Split out of run_holt_winters_grid_search so a single fit serves every
        horizon. Returns the selected fitted model; a candidate that fails to
        fit is skipped; when every candidate fails it returns None (the
        forecast helper then returns NaN). If no successful fit has a finite
        AICc, the first successful candidate in the order above is used.
        Callers must guard <30-row history themselves (the shim does).
        """
        best_fit = None
        best_aicc = float("inf")
        for trend, damped in self._HW_CANDIDATES:
            try:
                with _quiet_fit_warnings():
                    fitted = ExponentialSmoothing(
                        history, trend=trend, damped_trend=damped, seasonal=None,
                    ).fit()
            except Exception as e:  # noqa: BLE001 - a failed candidate is skipped
                logger.debug("Holt-Winters fit (trend=%s, damped=%s) failed: %s", trend, damped, e)
                continue
            try:
                aicc = float(fitted.aicc)
            except Exception:  # noqa: BLE001
                aicc = float("nan")
            if best_fit is None:
                best_fit = fitted
                if math.isfinite(aicc):
                    best_aicc = aicc
                continue
            if math.isfinite(aicc) and aicc < best_aicc:
                best_fit = fitted
                best_aicc = aicc
        return best_fit

    def forecast_from_hw_fit(self, fitted, days_forward: int, history: np.ndarray) -> float:
        """Forecasts from a pre-fitted Holt-Winters model. None -> float('nan')"""
        if fitted is None:
            return float('nan')
        try:
            with _quiet_fit_warnings():
                forecast = fitted.forecast(days_forward)
            return self._get_last_forecast_value(forecast)
        except Exception:
            return float('nan')

    def run_holt_winters_grid_search(self, history: np.ndarray, days_forward: int) -> float:
        """
        Runs Exponential Smoothing (Holt-Winters), choosing level-only,
        damped-trend or additive-trend by AICc (see run_holt_winters_fit).

        Back-compat shim: fit once + forecast once via run_holt_winters_fit /
        forecast_from_hw_fit. Fewer than 30 rows returns NaN.
        """
        if len(history) < 30:
            return float('nan')
        return self.forecast_from_hw_fit(self.run_holt_winters_fit(history), days_forward, history)

    def run_prophet_forecast(self, history_series: pd.Series, days_forward: int, ticker: Optional[str] = None,
                             *, persist: bool = True) -> Tuple[float, float, float]:
        """
        Deploys a Facebook Prophet implementation to generate 30-day baseline price predictions,
        extracting the yhat, yhat_lower, and yhat_upper confidence intervals.

        Model persistence (2026-07, on by default since 2026-11-21 via ``settings.FORECAST_MODEL_PERSISTENCE_ENABLED``):
        when a ``ticker`` is supplied and a fresh (within ``FORECAST_MODEL_RETRAIN_DAYS``)
        persisted model exists, skip ``model.fit()`` entirely and just call ``.predict()``
        on the loaded model -- Prophet's Stan MAP fit is expensive and was previously run
        from scratch on every call. Any load/save failure degrades to the original
        fit-every-call path (never raises -- CONSTRAINT #6).

        The forecast is saved inside the artifact too (2026-12): a later cycle
        on the same bar reuses the same model, so it would only repeat the same
        ``predict()`` (most of the cost once the fit is cached). The point
        forecast is identical; the bounds, which Prophet samples at random, stop
        moving between cycles of one bar.

        ``persist=False`` (a synthetic-data cycle, ``pipeline/synthetic_gate.py``)
        still LOADS a fresh cached model but never SAVES one, so a model fitted
        on synthetic bars is never reused by a later real cycle.

        Returns ``(nan, nan, nan)`` when Prophet is unavailable or its fit /
        predict fails -- never the last price x3, which would enter the h=30
        blend, the ledger and ``Forecast_30_Prophet`` as a genuine flat
        forecast (CONSTRAINT #4; same rule as ``run_monte_carlo``).
        generate_forecast's ``> 0`` test then excludes Prophet everywhere.
        """
        nan_triplet = (float('nan'), float('nan'), float('nan'))
        if not PROPHET_AVAILABLE:
            return nan_triplet

        try:
            persistence_enabled = False
            artifact = None
            if ticker:
                try:
                    from settings import settings as _settings
                    persistence_enabled = bool(getattr(_settings, "FORECAST_MODEL_PERSISTENCE_ENABLED", False))
                except Exception:  # noqa: BLE001
                    persistence_enabled = False

            if persistence_enabled:
                from forecasting.model_persistence import artifact_path, is_fresh, touch
                artifact = artifact_path("prophet", ticker, ".pkl")
                if is_fresh(artifact, _settings.FORECAST_MODEL_RETRAIN_DAYS):
                    try:
                        import pickle
                        with open(artifact, "rb") as f:
                            # Bandit B301: local model-cache artifact written
                            # by this same pipeline's own prior cycle under
                            # LOCAL_DATA_ROOT, not externally-supplied data.
                            model = pickle.load(f)  # nosec B301
                    except Exception as exc:  # noqa: BLE001 - corrupt/unreadable cache -> refit
                        logger.debug("Prophet cache load failed for %s: %s. Refitting.", ticker, exc)
                        model = None
                else:
                    model = None
            else:
                model = None

            # A cached Prophet model can only forecast forward from the last
            # date it was FIT on: make_future_dataframe() extends the fit's own
            # history, and Prophet has no way to absorb new bars without a
            # refit. A model cached up to FORECAST_MODEL_RETRAIN_DAYS ago would
            # therefore answer "30 bars after an old date" (~23 bars from
            # today) while never seeing the newest bars, and the F2 guard's
            # anchor (last_close) would be wrong for it. So the cache is only
            # reused when its fit history ends on exactly the current history's
            # last date (e.g. a second cycle on the same bar); otherwise --
            # including an unreadable fit end, or a fit end AFTER the current
            # data (that would be lookahead) -- it is refit, and the refit is
            # saved below as usual.
            if model is not None:
                try:
                    current_last_ds = pd.Timestamp(
                        pd.to_datetime(history_series.index[-1])
                    ).tz_localize(None)
                    cached_dates = getattr(model, "history_dates", None)
                    if cached_dates is None:
                        cached_dates = model.history["ds"]
                    cached_last_ds = pd.Timestamp(pd.to_datetime(cached_dates).max()).tz_localize(None)
                    cache_current = cached_last_ds == current_last_ds
                except Exception:  # noqa: BLE001 - unknown fit end -> refit
                    cache_current = False
                if not cache_current:
                    logger.debug("Prophet cache for %s does not end on the latest bar. Refitting.", ticker)
                    model = None

            fitted_now = model is None
            if model is not None:
                saved = _saved_prophet_forecast(model, days_forward)
                if saved is not None:
                    return saved

            if model is None:
                # Resolved through the module global (lazy import above); a
                # broken install yields None -> the NaN triple, never a value.
                # It runs BEFORE the setLevel below: importing prophet sets its
                # own logger to INFO, which would undo the silencing on the
                # first fit of the process.
                prophet_cls = _prophet_class()
                if prophet_cls is None:
                    return nan_triplet

                # Silence Prophet logger
                logging.getLogger('prophet').setLevel(logging.ERROR)

                # Prepare data conforming to Prophet format
                df_prophet = pd.DataFrame({
                    'ds': history_series.index,
                    'y': history_series.values
                })
                # Ensure ds is timezone-naive
                df_prophet['ds'] = pd.to_datetime(df_prophet['ds']).dt.tz_localize(None)

                model = prophet_cls(daily_seasonality=False, weekly_seasonality=True, yearly_seasonality=False)
                with _quiet_fit_warnings():
                    model.fit(df_prophet)

            # Forecasting rebuild F2: `days_forward` is in TRADING days like
            # every other model here (h=30 means 30 bars). Prophet's default
            # freq="D" counted calendar days, so its "30-day" forecast was
            # really ~21 trading days out yet was blended and scored as 30.
            # freq="B" makes the last future row the h-th business day after
            # the last history date. (US market holidays are not excluded;
            # "B" is Mon-Fri, off by at most a day or two over 30 bars.)
            future = model.make_future_dataframe(periods=days_forward, freq="B")
            with _quiet_fit_warnings():
                forecast = model.predict(future)

            latest = forecast.iloc[-1]
            result = (float(latest['yhat']), float(latest['yhat_lower']), float(latest['yhat_upper']))

            if fitted_now and persistence_enabled and persist and artifact is not None:
                try:
                    import pickle
                    if all(math.isfinite(v) for v in result):
                        setattr(model, _PROPHET_FORECAST_ATTR, {int(days_forward): result})
                    with open(artifact, "wb") as f:
                        pickle.dump(model, f)
                    touch(artifact)
                except Exception as exc:  # noqa: BLE001 - persistence is best-effort
                    logger.debug("Prophet cache save failed for %s: %s", ticker, exc)
            return result
        except Exception as e:
            logger.warning(f"Prophet baseline forecast failed: {e}. Excluding Prophet (NaN).")
            return nan_triplet


    # =========================================================================
    # SKILL-WEIGHTED BLENDING HELPER (Tier 2.2)
    # =========================================================================

    @staticmethod
    def _blend_with_skill(
        model_forecasts: Dict[str, float],
        skill_weights: Dict[str, float],
        preferred_model: str,
        current_price: float,
    ) -> float:
        """Blend model forecast prices using normalized inverse-RMSE skill weights.

        When ``skill_weights`` is non-empty and covers at least one model that
        produced output, the function computes a weighted average restricted to
        models in both ``model_forecasts`` and ``skill_weights``.

        Falls back to the original static sector-preference blending when:
        * ``skill_weights`` is empty (cold start / tracker not wired).
        * No model in ``skill_weights`` produced a valid forecast price.

        Parameters
        ----------
        model_forecasts : dict[str, float]
            Model name → forecast price (positive prices only; zeros excluded).
        skill_weights : dict[str, float]
            Normalized inverse-RMSE weights from ``ForecastTracker.get_skill_weights()``.
            Empty dict → cold-start equal weighting → static fallback.
        preferred_model : str
            Sector-preferred model key (``"MC"``, ``"ARIMA"``, or ``"HW"``).
        current_price : float
            Current price — returned as last-resort fallback when all models
            fail to produce output, to avoid returning 0.0 (CONSTRAINT #4).

        Returns
        -------
        float
            Blended forecast price. :meth:`_blend_with_skill_detail` returns
            the same price plus the models that carried weight.
        """
        return ForecastingEngine._blend_with_skill_detail(
            model_forecasts, skill_weights, preferred_model, current_price,
        )[0]

    @staticmethod
    def _blend_with_skill_detail(
        model_forecasts: Dict[str, float],
        skill_weights: Dict[str, float],
        preferred_model: str,
        current_price: float,
    ) -> Tuple[float, Tuple[str, ...]]:
        """:meth:`_blend_with_skill` plus the blend's composition: the sorted
        names of the models that carried a non-zero weight in the returned
        price (``()`` when the price is the ``current_price`` fallback). The
        arithmetic is exactly ``_blend_with_skill``'s. The composition is
        recorded on the ``blend`` ledger row (``blend_models``) so F3
        statistics can tell blends of different model sets apart.
        """
        if not model_forecasts:
            return current_price, ()  # no models produced output; never return float('nan')

        # Skill-weighted blend: restrict to models in both dicts
        if skill_weights:
            active: Dict[str, float] = {
                name: weight
                for name, weight in skill_weights.items()
                if name in model_forecasts
            }
            if active:
                total = sum(active.values())
                if total > 0:
                    price = sum(model_forecasts[name] * (w / total) for name, w in active.items())
                    return price, tuple(sorted(n for n, w in active.items() if w > 0))
                # Degenerate: all weights zero → fall through to static logic

        # Static sector-preference fallback (original logic)
        from settings import settings as _settings

        hw_price = model_forecasts.get("holt_winters", 0.0)
        arima_price = model_forecasts.get("arima", 0.0)
        # The Monte Carlo blend input is the GBM MEDIAN since the 2026-12
        # forecast review (``monte_carlo``, the mean, is measurement-only).
        mc_price = model_forecasts.get(MODEL_MONTE_CARLO_MEDIAN, 0.0)

        # Compute the original static blend result into `base` (unchanged weights).
        if preferred_model == "HW" and hw_price > 0:
            base = hw_price
            used = ["holt_winters"]
        elif preferred_model == "ARIMA" and arima_price > 0:
            base = arima_price
            used = ["arima"]
        # General static blend (mirrors original hardcoded weights)
        elif arima_price > 0 and mc_price > 0:
            # The general static blend (the CNN-LSTM term it once carried was
            # removed with the forecaster's archive, 2026-12).
            base = arima_price * 0.4 + mc_price * 0.6
            used = ["arima", MODEL_MONTE_CARLO_MEDIAN]
        elif arima_price > 0 or mc_price > 0:
            base = arima_price if arima_price > 0 else mc_price
            used = ["arima" if arima_price > 0 else MODEL_MONTE_CARLO_MEDIAN]
        elif hw_price > 0:
            # F2: ARIMA and MC both dropped; Holt-Winters is the survivor.
            # Pre-F2 this branch was unreachable (MC always produced output).
            base = hw_price
            used = ["holt_winters"]
        elif model_forecasts.get("prophet", 0.0) > 0:
            # F2: only Prophet survived; the overlay below then returns it.
            base = model_forecasts["prophet"]
            used = ["prophet"]
        else:
            base = current_price
            used = []

        # Prophet overlay: fold the Prophet 30-day forecast into the static blend.
        # When prophet is absent (0/missing), `base` is byte-identical to the
        # original static return value.
        prophet_price = model_forecasts.get("prophet", 0.0)
        if prophet_price > 0:
            w = float(getattr(_settings, "FORECAST_PROPHET_WEIGHT", 0.0))
            w = min(max(w, 0.0), 1.0)
            base = base * (1.0 - w) + prophet_price * w
            if w >= 1.0:
                used = ["prophet"]
            elif w > 0:
                used.append("prophet")
        return base, tuple(sorted(set(used)))

    def _estimate_daily_sigma(self, history_df, fallback_daily_sigma: float,
                              precomputed_garch_annual_vol: Optional[float] = None) -> float:
        """Return a DAILY volatility for Monte Carlo, sourced from the GJR-GARCH(1,1)
        estimator (forward-looking, fat-tailed) when available, else the caller's
        historical daily stdev.

        CRITICAL UNIT CONVERSION: estimate_gjr_garch_volatility returns ANNUALIZED
        vol; Monte Carlo needs DAILY. We divide by sqrt(252). run_monte_carlo does
        not auto-correct units: an out-of-range (e.g. annualized) mu/sigma gives NaN.

        precomputed_garch_annual_vol lets a caller (e.g. main_orchestrator, which
        already fit GJR-GARCH per ticker) supply the SAME annualized vol this method
        would otherwise refit, avoiding a redundant fit. It is used only when finite
        and > 0; a 0.0/None/non-finite value transparently falls through to the
        internal fit path (byte-identical to the no-precompute behavior).

        Degrades to fallback_daily_sigma (never raises) when the GARCH flag is off,
        history_df is None/insufficient, or the estimator fails.
        """
        from settings import settings as _settings
        if not _settings.FORECAST_USE_GARCH_SIGMA:
            return fallback_daily_sigma
        if history_df is None or len(history_df) < 22:
            return fallback_daily_sigma
        # Reuse an already-computed annualized GARCH vol when supplied. Same input
        # DataFrame -> same estimator output, so this is byte-identical to refitting.
        if (precomputed_garch_annual_vol is not None
                and np.isfinite(precomputed_garch_annual_vol)
                and precomputed_garch_annual_vol > 0):
            daily = float(precomputed_garch_annual_vol) / np.sqrt(252.0)
            if not np.isfinite(daily) or daily <= 0:
                return fallback_daily_sigma
            return max(daily, 1e-6)
        try:
            from volatility.garch import GarchVolatilityEstimator
            annual_sigma = float(GarchVolatilityEstimator().estimate_gjr_garch_volatility(history_df))
            daily = annual_sigma / np.sqrt(252.0)
            if not np.isfinite(daily) or daily <= 0:
                return fallback_daily_sigma
            return max(daily, 1e-6)
        except Exception as _exc:
            logger.debug("GJR-GARCH daily sigma estimation failed; using historical stdev: %s", _exc)
            return fallback_daily_sigma

    def _estimate_daily_sigma_multi_horizon(self, history_df, fallback_daily_sigma: float,
                                             horizons, precomputed_garch_term_structure: Optional[Dict[int, float]] = None,
                                             return_source: bool = False,
                                             precomputed_garch_nu: Optional[float] = None,
                                             return_tail: bool = False,
                                             ) -> Union[Dict[int, float], Tuple[Dict[int, float], bool],
                                                        Tuple[Dict[int, float], bool, Optional[float]]]:
        """Per-horizon counterpart to _estimate_daily_sigma: returns a DAILY
        volatility for Monte Carlo for EACH requested horizon, sourced from
        the GJR-GARCH(1,1) term structure (volatility/garch.py's
        estimate_gjr_garch_volatility_term_structure -- forward-looking,
        mean-reversion-aware) when available, else the caller's historical
        daily stdev broadcast flatly to every horizon.

        THIS is the fix for the bug where every forecast horizon (10/30/60/90
        days) shared ONE daily sigma derived from a 1-day-ahead GARCH forecast,
        scaled up via run_monte_carlo's naive sigma*sqrt(T) -- which ignores
        GARCH's conditional-variance mean-reversion over the forecast window.
        Each horizon here gets its own sigma reflecting where that horizon's
        cumulative variance forecast actually lands.

        precomputed_garch_term_structure lets a caller that already fit
        GJR-GARCH this cycle (e.g. pipeline/production_steps.py's options
        step, engine/advisory.py's Step 5) supply {horizon: annualized_vol}
        and avoid a redundant second fit -- used only when it's a dict
        covering EVERY requested horizon with finite, positive values; a
        partial/invalid supplied structure falls through to a fresh fit
        rather than silently mixing precomputed and freshly-fit horizons.

        Degrades to {h: fallback_daily_sigma for h in horizons} (never
        raises) when the GARCH flag is off, history_df is None/insufficient,
        or the estimator fails -- same dead-letter contract as
        _estimate_daily_sigma.

        ``return_source=True`` (forecasting rebuild F2) returns
        ``(sigmas, from_garch)`` instead, where ``from_garch`` is False when
        the flat historical-stdev fallback was used. The F2 clamp needs to
        know this so it never treats the fallback as a GARCH sigma. Note the
        GARCH estimator itself degrades to a 20-day realized vol when arch
        fails (see volatility/garch.py); that still counts as ``True`` here,
        since it is the engine's own term-structure source.

        ``return_tail=True`` (2026-12, the ``monte_carlo_t`` shadow) returns
        ``(sigmas, from_garch, nu)``: ``nu`` is the Student-t degrees of
        freedom of the SAME GJR-GARCH-t fit the sigmas come from, or None
        when there is none to report -- the flat historical fallback, the
        estimator's own 20-day fallback (``fitted`` False), a fit without a
        finite nu, or a precomputed term structure supplied without
        ``precomputed_garch_nu`` (no refit just to get nu). Measurement only:
        nu never changes a sigma.
        """
        horizons = sorted({int(h) for h in horizons})

        def _out(sigmas: Dict[int, float], from_garch: bool, nu: Optional[float] = None):
            if return_tail:
                return sigmas, from_garch, nu
            return (sigmas, from_garch) if return_source else sigmas

        def _finite_nu(v) -> Optional[float]:
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            return f if math.isfinite(f) else None

        from settings import settings as _settings
        if not _settings.FORECAST_USE_GARCH_SIGMA:
            return _out({h: fallback_daily_sigma for h in horizons}, False)
        if history_df is None or len(history_df) < 22:
            return _out({h: fallback_daily_sigma for h in horizons}, False)

        def _annual_to_daily(annual_vol) -> Optional[float]:
            if annual_vol is None or not np.isfinite(annual_vol) or annual_vol <= 0:
                return None
            daily = float(annual_vol) / np.sqrt(252.0)
            if not np.isfinite(daily) or daily <= 0:
                return None
            return max(daily, 1e-6)

        # Reuse a caller-supplied term structure when it covers every
        # requested horizon with a valid value -- same input DataFrame ->
        # same estimator output, so this is byte-identical to refitting.
        if precomputed_garch_term_structure:
            daily_by_horizon = {h: _annual_to_daily(precomputed_garch_term_structure.get(h)) for h in horizons}
            if all(v is not None for v in daily_by_horizon.values()):
                # The caller vouches for nu (it passes one only from a
                # converged fit of this same frame); without one there is no
                # nu, and none is invented by refitting.
                return _out(daily_by_horizon, True, _finite_nu(precomputed_garch_nu))

        try:
            from volatility.garch import GarchVolatilityEstimator
            fit = GarchVolatilityEstimator().estimate_gjr_garch_fit(history_df, horizons=horizons)
            term_structure = fit["term_structure"] if fit is not None else None
            fit_nu = _finite_nu(fit.get("nu")) if (fit is not None and fit.get("fitted")) else None
            # None means "not enough history to measure anything" (CONSTRAINT
            # #4 -- see the estimator's own docstring); fall straight through
            # to the flat historical-stdev fallback below rather than
            # subscripting None, which would still be caught by this try's
            # except but only incidentally.
            if term_structure is None:
                raise ValueError("GARCH term structure unavailable (insufficient history)")
            daily_by_horizon = {h: _annual_to_daily(term_structure.get(h)) for h in horizons}
            if all(v is not None for v in daily_by_horizon.values()):
                return _out(daily_by_horizon, True, fit_nu)
        except Exception as _exc:
            logger.debug("GJR-GARCH term-structure sigma estimation failed; using historical stdev: %s", _exc)

        return _out({h: fallback_daily_sigma for h in horizons}, False)

    # =========================================================================
    # ORCHESTRATOR
    # =========================================================================

    def generate_forecast(self, row: Union[pd.Series, Mapping[str, Any]], current_price: float, history_series: Optional[pd.Series] = None, history_df: Optional[pd.DataFrame] = None, precomputed_garch_annual_vol: Optional[float] = None, precomputed_garch_term_structure: Optional[Dict[int, float]] = None, *, persist: bool = True, cycle_bars: Optional[pd.DataFrame] = None, ledger: Optional["LedgerSnapshot"] = None, record_sink: Optional[List[Tuple[tuple, Dict[str, Any]]]] = None, forecast_now: Optional[datetime] = None, precomputed_garch_nu: Optional[float] = None) -> Dict[str, Any]:
        """
        Generates forecasts and maps them to SCHEMA KEYS:
        Forecast_10, Forecast_30, Forecast_60, Forecast_90.

        ``row`` only ever needs ``.get()`` lookups (``sector``/``Symbol``/
        ``Ticker``) -- a plain dict works identically to a ``pd.Series`` here
        and is what ``pipeline/production_steps.py``'s per-ticker forecasting
        loop passes (sourced from ``DataFrame.to_dict('records')`` rather
        than ``iterrows()``); ``engine/advisory.py``'s call site still passes
        a real ``pd.Series``. Do not add ``.name``/``.index``/attribute-style
        access here -- that would silently break the dict call path.

        ``precomputed_garch_term_structure`` (``{horizon: annualized_vol}``)
        is the per-horizon Monte Carlo sigma source -- see
        ``_estimate_daily_sigma_multi_horizon``'s docstring. ``precomputed_garch_annual_vol``
        (a single 1-day-ahead scalar) is kept for source compatibility but no
        longer short-circuits the multi-horizon estimator: a single point
        estimate cannot supply a genuine per-horizon answer, so when no term
        structure is supplied the engine fits one fresh from ``history_df``
        instead of naively broadcasting the scalar via ``sigma*sqrt(T)``.

        ``precomputed_garch_nu`` (keyword) is the Student-t degrees of freedom
        of the SAME converged GJR-GARCH-t fit that produced
        ``precomputed_garch_term_structure`` (``TrendVolatilityStep`` threads
        it). It feeds only the measurement-only ``monte_carlo_t`` ledger row;
        a term structure supplied without it records no such row.

        ``persist=False`` (a synthetic-data cycle, ``pipeline/synthetic_gate.py``)
        leaves no durable trace: no ``tracker.update_actuals`` (it would stamp
        the synthetic price onto real past forecasts as their realized
        actual), no ``tracker.record_forecasts`` and no model-artifact save.
        The tracker READS (naive-gate stats, skill weights) and cached-model
        loads still run, so the forecast is computed exactly as on a real
        cycle, except that the reads do not see this cycle's own actuals.

        Failure contract: every price key is pre-seeded NaN (unmeasured), never
        0.0 -- a $0 target is a fabricated number (CONSTRAINT #4). An
        unexpected exception mid-run is logged and RE-RAISED rather than
        returning a half-filled dict (some horizons real, the rest unset), so
        each caller's existing failure path runs: ForecastingStep's disclosed
        Monte Carlo fallback (``pipeline/production_steps.py``), advisory's
        ``forecast_failed`` partial flag (``engine/advisory.py``) and
        metrics_api's 404. Expected degradations (a model failing, thin
        history, the guards) never raise -- they are handled per model below.
        """
        _nan = float('nan')
        results = {
            'Target_Days': 60,
            'ARIMA': _nan,
            'MC_Target': _nan,
            'MC_Lower': _nan,
            'MC_Upper': _nan,
            'Forecast_10': _nan,
            'Forecast_30': _nan,
            'Forecast_60': _nan,
            'Forecast_90': _nan,
        }

        def _publish_primary(guarded: Mapping[str, float], mc_lo: float, mc_hi: float) -> None:
            """Fill the Target_Days columns from one horizon's GUARDED model
            dict: a model that failed or that an F2 guard dropped stays NaN,
            and so does its Monte Carlo band."""
            if "arima" in guarded:
                results['ARIMA'] = float(guarded["arima"])
            # MC_Target is the GBM MEDIAN (2026-12 forecast review).
            if MODEL_MONTE_CARLO_MEDIAN in guarded:
                results['MC_Target'] = float(guarded[MODEL_MONTE_CARLO_MEDIAN])
                if mc_lo is not None and math.isfinite(mc_lo) and mc_lo > 0:
                    results['MC_Lower'] = float(mc_lo)
                if mc_hi is not None and math.isfinite(mc_hi) and mc_hi > 0:
                    results['MC_Upper'] = float(mc_hi)

        # A missing price is NaN since sw003 (2026-11); NaN is truthy, so the
        # old ``not current_price`` check let it through.
        if not _positive_price(current_price):
            return results

        # cycle_bars (keyword, default None): ONLY ForecastingStep passes it --
        # the cycle's store-served bars frame, for
        # ForecastTracker.update_actuals(cycle_bars=). Other callers (the
        # advisory path's direct provider fallback, the MCP server) leave it
        # None so the tracker keeps its own HistoricalStore read.
        _t_total0 = time.perf_counter()
        self._count_phase_symbol()
        try:
            sector = row.get('sector', 'Unknown')
            
            # Config lookup
            config_data = self.sector_configs.get(sector, {"days": 60, "model": "MC"})
            target_days = config_data['days']
            preferred_model = config_data['model']
            
            results['Target_Days'] = target_days

            # Construct history DataFrame if not passed but series is available
            if history_df is None and history_series is not None and not history_series.empty:
                history_df = pd.DataFrame({
                    'Open': history_series,
                    'High': history_series,
                    'Low': history_series,
                    'Close': history_series,
                    'Volume': [10000.0] * len(history_series)
                }, index=history_series.index)

            # Extract Close price series array
            if history_series is not None and not history_series.empty:
                history = history_series
                log_returns = clean_log_returns(history)
                # mu feeds Monte Carlo only (both run_monte_carlo calls
                # below) and is never published, so the shrunk drift is the
                # only one used: the raw trailing mean extrapolated the last
                # window's trend over h days (finding 12, see shrink_drift).
                sigma = float(log_returns.std())
                mu = self.shrink_drift(float(log_returns.mean()), sigma, len(log_returns))
                close_prices = history.values
            else:
                # No price history: drift and vol are unmeasured. NaN (never
                # the old invented mu=0.0002 / sigma=0.015), so Monte Carlo
                # returns NaN and is excluded; with no other model the
                # horizon is published as current_price with
                # Forecast_{h}_Is_Fallback=True (CONSTRAINT #4).
                mu = float('nan')
                sigma = float('nan')
                close_prices = np.array([])

            # Monte Carlo PRICE band (2026-11-25 follow-up to #1366): the
            # history is dividend-adjusted (total return), so mu includes the
            # dividend. The Monte Carlo mean and median stay on mu: they are
            # point forecasts, scored on total return like every model and
            # blended with models that also extrapolate the adjusted series.
            # The band is scored on the plain price (#1412), which drops on
            # every ex-dividend date, so only the band is moved down by the
            # dividend yield over the horizon (dashboard column "Div Yield",
            # FundamentalDataDTO's fraction). An unknown yield leaves it as is.
            mc_div_drift = 0.0
            if MC_DIVIDEND_DRIFT_ENABLED and math.isfinite(mu):
                _d = self.dividend_daily_log_drift(row.get('Div Yield'))
                if _d is not None:
                    mc_div_drift = _d

            # 2. Multi-Horizon Forecasts (horizons defined up front so the
            # per-horizon GARCH sigma below can be computed for every horizon
            # -- including target_days -- in a single pass).
            horizons = [10, 30, 60, 90]

            # GJR-GARCH(1,1) daily sigma for Monte Carlo (forward-looking, fat-tailed,
            # mean-reversion-aware), ONE PER HORIZON -- falls back to the historical
            # log-return stdev above (flat across horizons) when GARCH is unavailable.
            # Computed once here so both run_monte_carlo call sites below (the
            # target_days primary forecast, and each horizon in the loop) look up
            # THEIR OWN horizon's sigma instead of sharing a single 1-day-ahead
            # value naively scaled by sqrt(T) -- see _estimate_daily_sigma_multi_horizon's
            # docstring for why that naive scaling is wrong. precomputed_garch_term_structure
            # (when supplied by a caller that already fit GJR-GARCH on this same
            # DataFrame) avoids a redundant refit inside the engine.
            needed_horizons = sorted(set(horizons) | {target_days})
            with self._phase("garch_sigma"):
                mc_sigma_by_horizon, sigma_from_garch, garch_nu = self._estimate_daily_sigma_multi_horizon(
                    history_df, sigma, needed_horizons, precomputed_garch_term_structure,
                    return_source=True, precomputed_garch_nu=precomputed_garch_nu, return_tail=True,
                )
            # garch_nu feeds ONLY the measurement-only monte_carlo_t row below
            # (None unless a converged GJR-GARCH-t fit measured it, and never
            # when the sigmas are a fallback).
            if not sigma_from_garch:
                garch_nu = None

            # Forecasting rebuild F2 guard inputs (see apply_forecast_guards).
            # last_close: the last Close of the price history the models were
            # fit on. Anchors: the price each model starts from. ARIMA, Holt-
            # Winters and Prophet are fit on history_series, so their anchor IS last_close
            # (the input-price check cannot fire for them). Monte Carlo starts
            # from current_price (the row's price), which is the one anchor
            # that can disagree with the history -- the 2026-08-14 class of
            # bug. The clamp's sigma is the GARCH daily sigma for the horizon,
            # or the realized daily sigma of the fit history when no GARCH
            # sigma exists (clamp_sigma_by_horizon below).
            last_close: Optional[float] = None
            if len(close_prices) > 0:
                # Last finite positive close: a trailing NaN/bad bar must not
                # switch the F2 guards off (the honest reference is the last
                # valid close, never an invented value).
                _cp = np.asarray(close_prices, dtype=float)
                _ok = _cp[np.isfinite(_cp) & (_cp > 0)]
                last_close = float(_ok[-1]) if _ok.size else float(_cp[-1])
            elif history_df is not None and 'Close' in history_df and len(history_df) > 0:
                last_close = float(history_df['Close'].iloc[-1])
            if last_close is not None and not (math.isfinite(last_close) and last_close > 0):
                last_close = None
            guard_anchors: Dict[str, Optional[float]] = {
                "arima": last_close,
                "holt_winters": last_close,
                "prophet": last_close,
                MODEL_MONTE_CARLO_MEDIAN: float(current_price),
            }
            from settings import settings as _guard_settings
            clamp_k = float(getattr(_guard_settings, "FORECAST_CLAMP_SIGMA_K", 4.0) or 0.0)
            input_tol = float(getattr(_guard_settings, "FORECAST_INPUT_PRICE_TOLERANCE", 0.05) or 0.0)
            # The clamp's daily sigma per horizon. GARCH when it exists. When
            # it does not (FORECAST_USE_GARCH_SIGMA off, < 22 bars, a failed
            # fit), the clamp used to be SKIPPED, so an exploding model went
            # straight into the blend. It now falls back to the realized
            # daily log-return sigma of the same fit history (bars up to the
            # origin only: lookahead-free), so the guard fails closed. Only
            # when even that is unmeasurable (< 20 returns, degenerate) is
            # the clamp skipped -- a sigma is never invented.
            clamp_sigma_by_horizon: Optional[Dict[int, float]] = None
            if sigma_from_garch:
                clamp_sigma_by_horizon = mc_sigma_by_horizon
            elif clamp_k > 0:
                if len(close_prices) > 0:
                    _sigma_closes = close_prices
                elif history_df is not None and 'Close' in history_df:
                    _sigma_closes = history_df['Close'].to_numpy(dtype=float)
                else:
                    _sigma_closes = None
                # origin = the last bar of the fit history (explicit, so the
                # lookahead contract is visible at the call site).
                realized_sigma = realized_daily_log_sigma(
                    _sigma_closes,
                    origin=(len(_sigma_closes) - 1) if _sigma_closes is not None else None,
                )
                if realized_sigma is not None:
                    clamp_sigma_by_horizon = {h: realized_sigma for h in needed_horizons}
                    self._bump_guard_stat("sigma_realized_fallback")
                else:
                    self._bump_guard_stat("sigma_unavailable")
            if input_tol > 0 and last_close is None:
                self._bump_guard_stat("no_reference_close")

            # Fit ARIMA and Holt-Winters ONCE (both fits are horizon-independent) and
            # reuse them across the target-days forecast and every horizon below,
            # instead of refitting per horizon. Guarded by the same >30-row condition
            # the per-call run_arima / run_holt_winters_grid_search used internally.
            arima_fit = None
            hw_fit = None
            if len(close_prices) > 30:
                with self._phase("fits"):
                    arima_fit = self.run_arima_fit(close_prices)
                    hw_fit = self.run_holt_winters_fit(close_prices)

            # 1. Primary (Target_Days) columns ARIMA / MC_Target / MC_Lower /
            # MC_Upper are taken from the GUARDED per-horizon results in the
            # loop below (_publish_primary), not from a separate unguarded
            # ARIMA forecast + Monte Carlo simulation here: that duplicated
            # the h=target_days work and published a model's value/band even
            # after an F2 guard had dropped it.

            # Symbol and timestamp for skill tracker integration (Tier 2.2)
            symbol = str(row.get('Symbol', row.get('Ticker', 'UNKNOWN'))).upper()
            # forecast_now: one timestamp for a whole ForecastingStep (backlog
            # C1), the same one its ledger prefetch used.
            now_utc = forecast_now if forecast_now is not None else datetime.now(timezone.utc)
            # Ticker for model-persistence keying (2026-07) -- None for an
            # unlabeled/synthetic row so ad-hoc/test calls never touch the
            # on-disk artifact cache under a shared "UNKNOWN" key.
            persist_ticker = symbol if symbol and symbol != 'UNKNOWN' else None

            # CNN-LSTM is archived (2026-12, legacy/forecasting/cnn_lstm_forecaster.py;
            # docs/known_issues/cnn_lstm_unvalidated_in_published_blend_2026_11.md):
            # no ``cnn_lstm`` model forecast exists, so none enters the blend or
            # the ledger (never a fabricated 0.0). The ``cnn_lstm=`` phase-timing
            # field in production_steps' log line stays and prints 0.00 s.

            # Run Facebook Prophet ONCE (30-day only; it is expensive) and stash its
            # forecast so it can both feed the h=30 blend below AND populate the
            # Forecast_30_Prophet result columns after the loop without a second run.
            prophet_yhat_30 = float('nan')
            prophet_30_lower = float('nan')
            prophet_30_upper = float('nan')
            if PROPHET_AVAILABLE and history_series is not None and len(history_series) > 30:
                with self._phase("prophet"):
                    prophet_yhat_30, prophet_30_lower, prophet_30_upper = self.run_prophet_forecast(
                        history_series, days_forward=30, ticker=persist_ticker,
                        persist=persist,
                    )

            # Step 2a: update actuals for all horizons BEFORE generating new forecasts.
            # This ensures the skill weights computed below reflect the latest error data.
            # Runs whenever a tracker is attached -- NOT gated on
            # settings.FORECAST_SKILL_WEIGHTING_ENABLED (see Step 2b's own comment
            # below for why): completing past forecasts with their realized price is
            # a recording concern, not a blending concern, and other read-only
            # consumers (pilots/observability.py's per-symbol error/reliability
            # views) depend on actual_price being filled in regardless of whether
            # skill-weighted blending is enabled.
            # ledger.actualized: ForecastingStep's prefetch already ran it.
            if self._tracker is not None and persist and not (ledger is not None and ledger.actualized):
                # One call for every horizon: one historical-bar read per symbol.
                # cycle_bars: the cycle's own bars stand in for the tracker's
                # HistoricalStore read when they cover the same window and are
                # not a substituted frame (ForecastTracker._cycle_bars_for_window).
                self._ledger_update_actuals(symbol, horizons, current_price, now_utc, cycle_bars)

            # Forecasting rebuild F3: naive-gate inputs, read ONCE per symbol
            # for all horizons. Only when a tracker (the ledger) is attached:
            # a tracker-less engine (ad-hoc/diagnostic callers) has no scored
            # history, so the gate is not evaluated there and nothing below
            # changes for it. The stats only use rows whose outcome matured
            # before today's US/Eastern trading day (no lookahead; see
            # ForecastTracker.naive_gate_stats).
            gate = self._read_naive_gate_settings()
            gate_stats: Optional[Dict[str, Any]] = None
            if self._tracker is not None:
                if ledger is not None and ledger.gate_stats is not None:
                    gate_stats = ledger.gate_stats
                else:
                    gate_stats = self._ledger_gate_stats(symbol, horizons, gate["window_days"], now_utc)

            # Monte Carlo band calibration (2026-11-25): one read per symbol
            # for every horizon, of outcomes that matured before today's
            # US/Eastern day (no lookahead). 1.0 = the model's own band.
            band_scale_by_h: Dict[int, float] = {}
            if MC_BAND_CALIBRATION_ENABLED and self._tracker is not None:
                if ledger is not None:
                    band_scale_by_h = dict(ledger.band_scale_by_h)
                else:
                    band_scale_by_h = self._ledger_band_scales(symbol, needed_horizons, now_utc)

            def _mc_band_kwargs(horizon: int) -> Dict[str, float]:
                # Passed only when it changes something, so a stubbed
                # run_monte_carlo without the keyword keeps working.
                k = band_scale_by_h.get(int(horizon), 1.0)
                return {"band_scale": k} if k != 1.0 else {}

            def _mc_price_band_kwargs(horizon: int) -> Dict[str, float]:
                # Same rule: only when there is a dividend to take out.
                shift = -mc_div_drift * int(horizon)
                return {"band_log_shift": shift} if shift != 0.0 else {}

            for h in horizons:
                a_res = 0.0
                h_res = 0.0

                # Run statistical time-series models (reusing the single fits above)
                if len(close_prices) > 30:
                    with self._phase("fits"):
                        a_res = self.forecast_from_arima_fit(arima_fit, h)
                        h_res = self.forecast_from_hw_fit(hw_fit, h, close_prices)

                with self._phase("monte_carlo"):
                    _mc = self.run_monte_carlo(
                        current_price, mu, mc_sigma_by_horizon[h], days_forward=h, return_median=True,
                        **_mc_band_kwargs(h), **_mc_price_band_kwargs(h),
                    )
                mc_mean, mc_lo, mc_hi = _mc[0], _mc[1], _mc[2]
                # The MEDIAN (4th element) is the published Monte Carlo point
                # forecast since the 2026-12 forecast review: it enters the
                # guards, the gate and the blend as monte_carlo_median. The
                # MEAN only rides along as the measurement-only monte_carlo
                # ledger row (with the band) below. None if absent: a
                # 3-tuple has no median, and the mean is never substituted.
                m_res = _mc[3] if len(_mc) > 3 else None
                if m_res is None or not math.isfinite(m_res):
                    m_res = 0.0

                # Collect per-model prices for skill tracking and skill-weighted blend.
                # Only include models that produced a positive price (CONSTRAINT #4).
                model_forecasts: Dict[str, float] = {}
                if a_res > 0:
                    model_forecasts["arima"] = a_res
                if m_res > 0:
                    model_forecasts[MODEL_MONTE_CARLO_MEDIAN] = m_res
                if h_res > 0:
                    model_forecasts["holt_winters"] = h_res
                # Prophet only participates in the 30-day horizon (it is computed
                # once for 30 days only above).
                if h == 30 and math.isfinite(prophet_yhat_30) and prophet_yhat_30 > 0:
                    model_forecasts["prophet"] = prophet_yhat_30
                # Forecasting rebuild F2: drop any model that fails the input-
                # price check or the k*sigma*sqrt(h) clamp BEFORE it reaches the
                # blend. Only the blend, the `blend` row and Is_Fallback below
                # see the guarded dict. Recording (`recordable_forecasts`):
                # a CLAMPED model's raw row is still recorded, because it is a
                # real forecast from real inputs and scoring it is how the
                # ledger measures how often models blow up. An INPUT-PRICE drop
                # is NOT recorded: that output was computed from the wrong
                # starting price, so its error would measure the input bug,
                # not the model -- exactly the 2026-08-14 rows F1's
                # scripts/clean_forecast_ledger.py has to delete (category b).
                raw_model_forecasts = model_forecasts
                model_forecasts, guard_drops = apply_forecast_guards(
                    raw_model_forecasts,
                    guard_anchors,
                    last_close,
                    clamp_sigma_by_horizon[h] if clamp_sigma_by_horizon is not None else None,
                    h,
                    clamp_k,
                    input_tol,
                )
                for _name, _reason, _val in guard_drops:
                    self._bump_guard_stat(f"dropped_{_reason}")
                    logger.debug(
                        "Forecast guard dropped %s for %s h=%d (%s, measured=%.4g)",
                        _name, symbol, h, _reason, _val,
                    )
                if raw_model_forecasts and not model_forecasts:
                    self._bump_guard_stat("all_dropped_horizons")
                bad_input_models = {n for n, r, _ in guard_drops if r == GUARD_REASON_INPUT_PRICE}

                # Step 2b: retrieve skill weights for this horizon (empty dict = cold start).
                #
                # Gated on settings.FORECAST_SKILL_WEIGHTING_ENABLED -- this is the
                # ONLY tracker touchpoint gated by that flag. update_actuals (above)
                # and record_forecasts (below) are recording/telemetry concerns and
                # run unconditionally whenever a tracker is attached, so that
                # forecast_available (ForecastTracker.get_covered_symbols(), read by
                # GET /data/sync-report / data.portfolio_sync.build_sync_report)
                # reflects real per-cycle forecast coverage regardless of whether
                # skill-weighted blending itself is enabled. Reading settings
                # dynamically (not cached on the engine instance) so a mid-process
                # flag flip (e.g. a test, or a runtime-flags-store change) takes
                # effect on the very next call -- matches this same call site's
                # existing dynamic read of FORECAST_SKILL_WINDOW_DAYS/MIN_OBS below.
                skill_weights: Dict[str, float] = {}
                if self._tracker is not None:
                    if ledger is not None and h in ledger.skill_weights_by_h:
                        skill_weights = dict(ledger.skill_weights_by_h[h])
                    else:
                        skill_weights = self._ledger_skill_weights(symbol, h)

                # Forecasting rebuild F3: the naive-gated forecast, computed
                # from the SAME guarded model outputs as the live blend below.
                # gated_price stays None when the gate is not evaluated (no
                # tracker). See _naive_gated_forecast.
                gated_price, gate_decision, gate_trusted = self._naive_gated_forecast(
                    gate_stats, h, model_forecasts, current_price, gate,
                )

                # Blend using skill weights (falls back to static blend when skill_weights={})
                blended, blend_composition = self._blend_with_skill_detail(
                    model_forecasts, skill_weights, preferred_model, current_price,
                )
                published = blended
                gate_fell_back = False
                if gate_decision is not None:
                    gate_fell_back = bool(gate_decision["fallback_to_naive"])
                    self._bump_guard_stat(
                        "gate_naive_horizons" if gate_fell_back else "gate_admitted_horizons"
                    )
                    if not gate_trusted:
                        self._bump_guard_stat("gate_stats_unavailable")
                    if gate["enabled"]:
                        published = gated_price

                # Step 2c: persist new forecasts for future validation.
                # A zero-cost naive (price-stays-flat) baseline rides along
                # in the SAME recorded dict, purely for measurement -- it is
                # deliberately added to a COPY, never to model_forecasts
                # itself, so it can never enter the blend above. This is the
                # "does any model beat a naive random walk?" comparison the
                # audit found nothing in this codebase could answer (see
                # docs/known_issues/forecast_ito_double_correction_and_horizon_units.md).
                recordable_forecasts = {
                    n: v for n, v in raw_model_forecasts.items() if n not in bad_input_models
                }
                if current_price and current_price > 0:
                    recordable_forecasts["naive"] = current_price
                # The PUBLISHED blend (Forecast_{h}) rides along the same way
                # (forecasting rebuild F1) so the number decisions actually use
                # is scored. Only a REAL blend: when model_forecasts is empty,
                # `blended` is just current_price (the Is_Fallback case) and
                # recording it would score naive under another name. Same
                # COPY-only rule as naive: "blend" never enters model_forecasts,
                # and ForecastTracker.compute_skill_weights_from_stats drops it
                # (NON_BLEND_MODEL_NAMES) so it can never become a blend input.
                # Its row carries `blend_models`, the models that carried
                # weight, so F3 statistics can split blends of different
                # model sets (e.g. the 2026-11-19..20 rows that included the
                # since-retired CNN-LSTM; older rows stay NULL).
                blend_meta = None
                if model_forecasts and blended is not None and math.isfinite(blended) and blended > 0:
                    recordable_forecasts["blend"] = float(blended)
                    blend_meta = {"blend": blend_composition}
                # F3 shadow row. `blend` above stays the UNGATED blend in both
                # flag states (so the side-by-side keeps comparing the same two
                # things after the flip); `gated_blend` is the gated forecast,
                # recorded every cycle -- including when the gate fell back to
                # naive (then its price IS naive's, and gate_fallback=1 says
                # so) -- but never when the gate's stats read failed (an
                # untrusted decision is not scored). Same COPY-only rule:
                # gated_blend is in NON_BLEND_MODEL_NAMES and
                # _SKILL_ARITHMETIC_EXCLUDED.
                # The MEAN of the same Monte Carlo simulation, as its own
                # measurement-only row (since the 2026-12 forecast review):
                # recorded exactly when the median's own raw row is (same
                # inputs, same guards), never published, never blended
                # (MODEL_MONTE_CARLO is in NON_BLEND_MODEL_NAMES and
                # _SKILL_ARITHMETIC_EXCLUDED). It keeps the band
                # (model_bounds / model_band_scales below), so every band
                # reader (mc_band_calibration, coverage_report,
                # interval_score_stats) keeps reading monte_carlo rows.
                if (MODEL_MONTE_CARLO_MEDIAN in recordable_forecasts and mc_mean is not None
                        and math.isfinite(mc_mean) and mc_mean > 0):
                    recordable_forecasts[MODEL_MONTE_CARLO] = float(mc_mean)
                # Student-t SHADOW (2026-12, measurement only): the same
                # simulation with unit-variance Student-t daily shocks at the
                # GJR-GARCH fit's own nu, recorded with its band so the
                # coverage / interval-score readers can compare it with the
                # Gaussian monte_carlo band. Recorded only next to a real
                # Gaussian row (same inputs, same guards) and only when a
                # converged fit measured nu: never a Gaussian band under this
                # name. It touches nothing published (Forecast_*, MC_*, the
                # blend, the gate): MODEL_MONTE_CARLO_T is in
                # NON_BLEND_MODEL_NAMES and _SKILL_ARITHMETIC_EXCLUDED.
                mc_t_band: Optional[Tuple[float, float, float]] = None
                if (garch_nu is not None and MODEL_MONTE_CARLO in recordable_forecasts
                        and self._tracker is not None and persist):
                    with self._phase("monte_carlo_t"):
                        mc_t_band = self._mc_student_t_band(
                            current_price, mu, mc_sigma_by_horizon[h], garch_nu, h,
                            band_log_shift=-mc_div_drift * int(h),
                        )
                    if mc_t_band is not None:
                        recordable_forecasts[MODEL_MONTE_CARLO_T] = float(mc_t_band[0])
                gate_meta = None
                if (gate_decision is not None and gate_trusted and gated_price is not None
                        and math.isfinite(gated_price) and gated_price > 0):
                    recordable_forecasts[MODEL_GATED_BLEND] = float(gated_price)
                    gate_meta = {MODEL_GATED_BLEND: (gate_fell_back, gate_decision["admitted"])}
                if self._tracker is not None and persist and recordable_forecasts:
                    try:
                        record_kwargs: Dict[str, Any] = {}
                        if gate_meta is not None:
                            record_kwargs["gate_meta"] = gate_meta
                        if blend_meta is not None:
                            record_kwargs["blend_meta"] = blend_meta
                        if "monte_carlo" in recordable_forecasts and _mc_band_kwargs(h):
                            record_kwargs["model_band_scales"] = {"monte_carlo": band_scale_by_h[h]}
                        _rec_args = (symbol, h, recordable_forecasts, now_utc)
                        _bounds: Dict[str, Tuple[float, float]] = {}
                        if "monte_carlo" in recordable_forecasts:
                            _bounds["monte_carlo"] = (mc_lo, mc_hi)
                        if mc_t_band is not None and MODEL_MONTE_CARLO_T in recordable_forecasts:
                            # Its own band, never band-scaled (no
                            # model_band_scales entry).
                            _bounds[MODEL_MONTE_CARLO_T] = (mc_t_band[1], mc_t_band[2])
                        record_kwargs["model_bounds"] = _bounds or None
                        if record_sink is not None:
                            # ForecastingStep writes these after the pool, in
                            # one commit (flush_ledger_records, backlog C1).
                            record_sink.append((_rec_args, record_kwargs))
                        else:
                            with self._phase("tracker_write"):
                                self._tracker.record_forecasts(*_rec_args, **record_kwargs)
                    except Exception as _exc:
                        logger.debug("ForecastTracker.record_forecasts skipped for %s h=%d: %s", symbol, h, _exc)

                # `published` is `blended` unless FORECAST_NAIVE_GATE_ENABLED is
                # True AND the gate was evaluated (a tracker is attached), in
                # which case it is the gated forecast (F3).
                results[f'Forecast_{h}'] = published

                # Disclosure flag (CONSTRAINT #4): when model_forecasts is
                # empty, _blend_with_skill's ONLY remaining option is to hand
                # back current_price verbatim -- a real, observed number
                # (deliberately NOT NaN; see _blend_with_skill's docstring
                # and generate_forecast's module-level design note) but one
                # that is, numerically, indistinguishable from a genuine
                # model-derived prediction to any downstream reader. This
                # boolean is the seam that lets a caller tell the two apart
                # without having to change what Forecast_{h} itself contains
                # -- flipping the value to NaN instead would be actively
                # worse: pipeline/production_steps.py's vectorized signal
                # path does `dashboard_df['Forecast_30'].fillna(0.0)`, so a
                # NaN forecast silently becomes a literal "$0 price target"
                # fed into cross-sectional scoring -- a far more misleading
                # fabrication than reusing today's real price. Always set
                # (True/False), never conditionally omitted, matching this
                # repo's other *_is_fallback disclosure fields (e.g.
                # api/data_api.py's default_tickers_is_fallback).
                results[f'Forecast_{h}_Is_Fallback'] = not bool(model_forecasts)
                # F3, flag ON only (so flag-off output keeps exactly its
                # pre-F3 key set): when the gate admitted nothing, the
                # published value is naive (the price at forecast time). That
                # is "no model view", so it is disclosed as a fallback too --
                # which makes forecast_alignment score it 0 (neutral, F2)
                # instead of reading "forecast == price" as bearish -- and
                # Forecast_{h}_Gated_Naive says why.
                if gate["enabled"] and gate_decision is not None:
                    results[f'Forecast_{h}_Gated_Naive'] = gate_fell_back
                    if gate_fell_back:
                        results[f'Forecast_{h}_Is_Fallback'] = True

                # Surface the per-horizon Monte-Carlo p5/p95 confidence band so
                # downstream (the webapp forecast chart) can draw a cone that
                # widens with the forecast horizon. These are the SAME bounds
                # already discarded above; the blended mean is untouched. Honesty
                # guard (CONSTRAINT #4): only write a band key when the bound is
                # valid/positive -- a missing/invalid band leaves the key UNSET
                # (JSON null downstream), never a fabricated 0.0.
                # F2: when a guard dropped Monte Carlo (wrong anchor price or a
                # clamped path), its band is as wrong as its mean, so the band
                # keys stay unset too rather than publishing it.
                mc_band_ok = (MODEL_MONTE_CARLO_MEDIAN in model_forecasts
                              or MODEL_MONTE_CARLO_MEDIAN not in raw_model_forecasts)
                if mc_lo > 0 and mc_band_ok:
                    results[f'Forecast_{h}_Lower'] = mc_lo
                if mc_hi > 0 and mc_band_ok:
                    results[f'Forecast_{h}_Upper'] = mc_hi

                if h == target_days:
                    _publish_primary(model_forecasts, mc_lo, mc_hi)

            # Target_Days outside the published horizon set (no sector config
            # does this today: every config is 30 or 60): run the same two
            # models through the same guards for that one horizon.
            if target_days not in horizons:
                t_raw: Dict[str, float] = {}
                if len(close_prices) > 30:
                    with self._phase("fits"):
                        t_arima = self.forecast_from_arima_fit(arima_fit, target_days)
                    if t_arima > 0:
                        t_raw["arima"] = t_arima
                with self._phase("monte_carlo"):
                    _t_mc = self.run_monte_carlo(
                        current_price, mu, mc_sigma_by_horizon[target_days], days_forward=target_days,
                        return_median=True,
                        **_mc_band_kwargs(target_days), **_mc_price_band_kwargs(target_days),
                    )
                t_lo, t_hi = _t_mc[1], _t_mc[2]
                # The published MC point is the median (2026-12 review).
                t_mc = _t_mc[3] if len(_t_mc) > 3 else None
                if t_mc is not None and math.isfinite(t_mc) and t_mc > 0:
                    t_raw[MODEL_MONTE_CARLO_MEDIAN] = t_mc
                t_guarded, _t_drops = apply_forecast_guards(
                    t_raw, guard_anchors, last_close,
                    clamp_sigma_by_horizon[target_days] if clamp_sigma_by_horizon is not None else None,
                    target_days, clamp_k, input_tol,
                )
                _publish_primary(t_guarded, t_lo, t_hi)

            # Surface the Facebook Prophet 30-day baseline forecasts (already computed
            # ONCE before the horizon loop and folded into the h=30 blend above).
            # Only write the result keys when Prophet actually produced output, exactly
            # as before (keys stay unset when Prophet is unavailable).
            if math.isfinite(prophet_yhat_30) and prophet_yhat_30 > 0:
                results['Forecast_30_Prophet'] = prophet_yhat_30
                results['Forecast_30_Prophet_Lower'] = prophet_30_lower
                results['Forecast_30_Prophet_Upper'] = prophet_30_upper

        except Exception as e:
            # Re-raised, not swallowed: see the failure contract in the
            # docstring. Returning `results` here published whichever
            # horizons happened to finish next to NaN/unset ones, with no
            # Is_Fallback flag, and made the callers' fallbacks unreachable.
            logger.error(f"Forecasting Engine Error for {row.get('Symbol', 'Unknown')}: {e}")
            raise
        finally:
            self._add_phase("total", time.perf_counter() - _t_total0)

        return results
