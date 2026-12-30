"""
Forecast Skill Tracker (Tier 2.2)
===================================
SQLite-backed tracker that records per-model forecast prices, matches them
with actual realized prices once their horizon elapses, and computes
normalized inverse-RMSE weights for ensemble blending.

Design goals
------------
* **Dead-letter resilient** (CONSTRAINT #6): every public method wraps its body
  in try/except so a DB failure never crashes the forecast pipeline.
* **No fabricated data** (CONSTRAINT #4): ``get_skill_weights()`` returns an
  empty dict when there is no history; callers interpret that as "use equal
  weights" rather than receiving fabricated skill estimates.
* **Backward-compatible cold start**: fewer than ``min_obs`` completed,
  NON-OVERLAPPING outcomes per model (``count_non_overlapping_outcomes``:
  daily rows of an h-day forecast share h-1 of their h days, so they are
  not independent) → equal weights for all models present in the window. The blending
  formula in ``ForecastingEngine`` degrades smoothly to the prior hardcoded
  static weights when no tracker is wired.

Recording vs. blending are two independent concerns (2026-09 fix)
-------------------------------------------------------------------
``record_forecasts``/``update_actuals`` (recording that a forecast happened,
and later completing it with the realized price) are **unconditional**
whenever a tracker is attached to a ``ForecastingEngine`` -- this is what
backs ``get_covered_symbols()``, and therefore ``forecast_available`` in
``GET /data/sync-report`` / ``data.portfolio_sync.build_sync_report``.
``settings.FORECAST_SKILL_WEIGHTING_ENABLED`` gates ONLY the read-back used
for skill-weighted ensemble BLENDING (``get_skill_weights`` and its
downstream use in ``ForecastingEngine._blend_with_skill`` -- see that
method's own call site in ``generate_forecast()``). Before this fix, the one
flag also silently gated recording itself (no ``ForecastTracker`` was ever
attached when the flag was off), so ``forecast_errors`` stayed empty and
``forecast_available`` reported ``False`` for every symbol on any
deployment that never enabled skill weighting, even though forecasting
genuinely ran every cycle. See
``docs/known_issues/forecast_available_coupled_to_skill_weighting_flag.md``.

Database table: ``forecast_errors``
-------------------------------------
+----------------+------------+--------------------------------------------------+
| Column         | Type       | Notes                                            |
+----------------+------------+--------------------------------------------------+
| id             | INTEGER PK | Auto-increment.                                  |
| symbol         | TEXT       | Ticker (e.g. "AAPL").                           |
| model_name     | TEXT       | One of: arima, monte_carlo, holt_winters,        |
|                |            | cnn_lstm, prophet, naive (a zero-cost            |
|                |            | flat/random-walk baseline, never blend-eligible), |
|                |            | blend (the PUBLISHED Forecast_{h}, F1; never      |
|                |            | blend-eligible), monte_carlo_median (the GBM      |
|                |            | median: the Monte Carlo blend input since the     |
|                |            | 2026-12 review; monte_carlo, the mean, is         |
|                |            | measurement-only since then), monte_carlo_t (the  |
|                |            | Student-t Monte Carlo shadow, measurement only).  |
| horizon_days   | INTEGER    | Forecast horizon (e.g. 10, 30, 60, 90).          |
| forecast_ts    | TEXT       | UTC ISO-8601 when the forecast was made.         |
| forecast_price | REAL       | Predicted terminal price.                        |
| actual_price   | REAL       | NULL until the horizon elapses.                  |
| squared_error  | REAL       | (actual_price - forecast_price)^2; NULL while    |
|                |            | actual_price is still NULL.                      |
| forecast_lower | REAL       | Published prediction-interval lower bound (only  |
|                |            | monte_carlo and monte_carlo_t rows carry one --   |
|                |            | the 5th percentile of the simulated paths).       |
|                |            | NULL for every model without a genuine interval.  |
| forecast_upper | REAL       | Published prediction-interval upper bound (95th   |
|                |            | percentile for monte_carlo / monte_carlo_t).      |
|                |            | NULL otherwise.                                   |
| recorded_at    | TEXT       | UTC ISO-8601 when the row was last written.      |
| forecast_day   | TEXT       | US/Eastern date of forecast_ts (F1 upsert key).  |
|                |            | NULL on rows written before F1.                  |
| origin_price   | REAL       | Price at forecast time (the naive price), 2026-11.|
|                |            | NULL on older rows until a scoring pass finds the |
|                |            | same-cycle naive row.                             |
| unscorable_    | TEXT       | Why the row can never be scored (today only      |
|   reason       |            | 'origin_price_below_min': origin < $1). NULL =   |
|                |            | scorable. Unscorable rows carry no error and are |
|                |            | excluded from the reporting aggregates (2026-11; |
|                |            | the blend-weight/gate reads keep them).           |
+----------------+------------+--------------------------------------------------+

One row per symbol x model x horizon x US/Eastern trading day (forecasting
rebuild F1, 2026-09): ``record_forecasts`` UPDATEs the still-pending row with
the same ``(symbol, model_name, horizon_days, forecast_day)`` key and INSERTs
only when there is none, so hourly cycles overwrite instead of appending ~20
correlated rows a day. Matured rows and pre-F1 (NULL-day) rows are never
rewritten. ``skill_vs_naive`` scores each model against ``naive`` on log
error; ``scripts/forecast_skill_report.py`` prints it and
``scripts/clean_forecast_ledger.py`` (dry run by default) removes the pre-F1
duplicates plus known-bad rows.

``forecast_lower``/``forecast_upper`` (2026-09, WP6 of the forecast-math audit --
see ``docs/known_issues/forecast_ito_double_correction_and_horizon_units.md``)
are an ADDITIVE ``ALTER TABLE ADD COLUMN`` migration (``_migrate_add_bound_columns``,
guarded by ``PRAGMA table_info`` so it is idempotent and safe against every
pre-existing DB, matching ``data/historical_store.py``'s established
convention) backing ``coverage_report()``/``interval_score_stats()`` below --
the empirical-coverage and proper-scoring-rule measurements the original
audit asked for and that this codebase had no baseline for until now.
"""

import functools
import logging
import math
import re
import sqlite3
import statistics
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, Iterator, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

# Module-top-level (not deferred inside __init__) so tests can isolate this
# class's default DB resolution the same way sibling stores are isolated
# (see conftest.py's _isolate_forecast_tracker_db_in_tests, which patches
# this exact name) without reaching into db_config's own module attribute
# and risking a wider blast radius on every other deferred consumer of
# db_config.resolve_database_url (data/historical_store.py,
# investyo_mcp_server.py, scripts/preflight_check.py). No circular-import
# risk: db_config.py only imports settings/sqlalchemy/stdlib.
from db_config import resolve_database_url
from forecasting.overlap_robust_test import lower_loss_p_value

logger = logging.getLogger(__name__)

# DataFrame.attrs key data_engine sets on frames served by
# HistoricalStore.get_bars_bulk (the store path). Only such frames may stand in
# for update_actuals' own store read (_cycle_bars_for_window).
CYCLE_BARS_FROM_STORE_ATTR = "cycle_bars_from_store"

# Canonical model name constants used throughout the codebase.
MODEL_ARIMA = "arima"
MODEL_MONTE_CARLO = "monte_carlo"
MODEL_HOLT_WINTERS = "holt_winters"
MODEL_CNN_LSTM = "cnn_lstm"
# Zero-cost persistence-forecast baseline ("price stays flat"): recorded
# alongside every real model's forecast at every horizon, purely for
# measurement -- forecasting_engine.py never includes it in model_forecasts,
# so it can never enter the blend. Answers "does any model beat a naive
# random walk?" for the first time; it is also MASE's correct denominator.
# Always recordable (a symbol always has a current price), so unlike the
# other models it needs no "did this model produce output" gate.
MODEL_NAIVE = "naive"
# The PUBLISHED blended forecast (the ``Forecast_{h}`` value that drives
# decisions), recorded as its own pseudo-model so the number the platform
# actually acts on is scored like every component model (forecasting rebuild
# F1). Recorded only when the blend is real (at least one component model
# produced output), never for the current-price fallback. Measurement only:
# never blend-eligible.
MODEL_BLEND = "blend"
# The NAIVE-GATED blend (forecasting rebuild F3): only the models that beat
# naive on rolling median |log error| (see ``compute_naive_gate``), weighted
# by inverse median |log error|, or naive itself when the gate admits
# nothing. Recorded every cycle next to ``blend`` as a SHADOW (it drives
# nothing while ``FORECAST_NAIVE_GATE_ENABLED`` is False). Its row also
# carries ``gate_fallback`` / ``gate_admitted``. Measurement only: never
# blend-eligible and never in the skill-weight arithmetic.
MODEL_GATED_BLEND = "gated_blend"
# The MEDIAN of the Monte Carlo (GBM) terminal price (closed form since
# 2026-12, formerly a simulation). Recorded since 2026-11;
# since the 2026-12 forecast review it is the PUBLISHED Monte Carlo point
# forecast and the blend-eligible Monte Carlo model. With the daily log drift
# shrunk to 0 for most symbols, the lognormal MEAN sits above the median by
# exp(sigma^2 T / 2) -- a pure variance-driven upward bias (+4.5% at h=90 for
# a 50%-vol name) -- and the ledger's skill metric, median |ln(forecast /
# actual)|, is minimised by the predictive median. ``monte_carlo`` (the
# MEAN, below) keeps being recorded, with its p5/p95 band, but is
# measurement-only from that change on. The names were NOT reused: years of
# old mean rows sit under ``monte_carlo`` and the naive gate reads rows per
# model_name, so mean and median rows must never share a name.
MODEL_MONTE_CARLO_MEDIAN = "monte_carlo_median"
# Student-t Monte Carlo SHADOW (2026-12): the same simulation as monte_carlo
# with unit-variance Student-t daily shocks at the GJR-GARCH-t fit's own nu,
# recorded with its own p5/p95 band (never band-scaled) so coverage_report /
# interval_score_stats can compare it with the Gaussian band. Its point is
# the median S0*exp(mu*T). Measurement only: never blend-eligible, never in
# the skill-weight arithmetic, never published. Recorded only when a
# converged fit measured nu (ForecastingEngine._mc_student_t_band).
MODEL_MONTE_CARLO_T = "monte_carlo_t"
ALL_MODEL_NAMES = (
    MODEL_ARIMA, MODEL_MONTE_CARLO, MODEL_HOLT_WINTERS, MODEL_CNN_LSTM,
    MODEL_NAIVE, MODEL_BLEND, MODEL_GATED_BLEND, MODEL_MONTE_CARLO_MEDIAN,
    MODEL_MONTE_CARLO_T,
)

# Models archived 2026-12 (docs/known_issues/cnn_lstm_unvalidated_in_published_blend_2026_11.md):
# no longer run, no new ledger rows. Kept in ALL_MODEL_NAMES so readers of the
# historical rows still work; ``compute_naive_gate`` rejects them first, so old
# stats can never admit one.
RETIRED_MODEL_NAMES = frozenset({MODEL_CNN_LSTM})

# Names that are recorded to ``forecast_errors`` for measurement but can
# NEVER be a blend input (``ForecastingEngine._blend_with_skill`` only ever
# blends models present in ``model_forecasts``, which never holds these).
# They must also never decide whether the skill weighting has left its cold
# start: before F1, a mature ``naive`` with no mature REAL model made the
# graduated-degrade branch return ``{naive: 1.0}``, which _blend_with_skill
# intersected with the real models to an empty set, silently switching the
# published forecast from the equal-weight cold start to the static sector
# blend. (Zero (symbol, horizon) pairs were in that state on the live ledger
# on 2026-09-27, so closing it changed no published value.)
# ``monte_carlo`` (the GBM MEAN) has been here since the 2026-12 forecast
# review: it is still recorded (with the band every coverage/calibration
# reader uses) but its point value is measurement-only; ``monte_carlo_median``
# is the Monte Carlo blend input instead.
NON_BLEND_MODEL_NAMES = frozenset({
    MODEL_NAIVE, MODEL_BLEND, MODEL_GATED_BLEND, MODEL_MONTE_CARLO,
    MODEL_MONTE_CARLO_T,
})

# The subset dropped from the skill-weight ARITHMETIC altogether. ``naive``
# is deliberately NOT in it: pre-F1, naive's completed rows already sat in
# the normalization (a common scale factor _blend_with_skill renormalizes
# away), and removing it would move published Forecast_* values by a
# floating-point ulp. F1 is measurement only, so the pre-F1 arithmetic is
# kept exactly; ``blend`` (new in F1) is dropped, which leaves every pre-F1
# result unchanged. (The never-run BERT-LLA ablation names that used to sit
# here and in NON_BLEND_MODEL_NAMES were removed with BERT-LLA itself in
# forecasting rebuild F4 part 1; the ledger never held a row for them.)
# ``monte_carlo`` (the mean, measurement-only since the 2026-12 forecast
# review) is excluded too, so its rows never scale the skill weights of the
# models that are blended; ``monte_carlo_median`` took its place in the
# arithmetic.
_SKILL_ARITHMETIC_EXCLUDED = frozenset({
    MODEL_BLEND, MODEL_GATED_BLEND, MODEL_MONTE_CARLO, MODEL_MONTE_CARLO_T,
})

# --- Minimum scorable price (2026-11, forecast-ledger honesty) ---------------
# A forecast whose price AT ORIGIN (the price when it was made -- the naive
# row's price) is below this many dollars is UNSCORABLE: it is still recorded
# (coverage telemetry) and keeps its realized close, but it gets no error --
# ``squared_error`` stays/becomes NULL and ``unscorable_reason`` says why --
# and every REPORTING aggregate excludes it (``scorable_rows_sql``). The
# reads that feed published values (get_skill_weights, naive_gate_stats)
# keep it, so the rule changes no published forecast. Never a zero error, never
# deleted. Eleven sub-penny / OTC names were dominating the dollar-MSE
# statistics; the log-error paths (``compute_skill_vs_naive``'s
# ``min_price``) already dropped them, the dollar paths did not. Same $1 as
# ``compute_skill_vs_naive``'s default. A fixed measurement rule, not a
# tunable setting.
MIN_SCORABLE_ORIGIN_PRICE = 1.0
# ``unscorable_reason`` value for a row whose origin price is below
# MIN_SCORABLE_ORIGIN_PRICE.
UNSCORABLE_ORIGIN_BELOW_MIN = "origin_price_below_min"

# The stored-close stand-in for an unknown origin price is the last stored
# close STRICTLY BEFORE the forecast's US/Eastern day, and only when that bar
# is at most this many calendar days older (~5 sessions). Older -> unknown.
ORIGIN_PROXY_MAX_AGE_DAYS = 7

# Backlog-scoring scale check (``plan_actuals(check_scale=True)``, used by
# scripts/score_pending_forecasts.py): ``price_bars`` is rescaled in place when
# the vendor re-adjusts a symbol's history (split / dividend), while a ledger
# row's prices stay in the forecast day's scale. When a row's exact origin
# price (own column or naive) and a stored close around the forecast day both
# exist, they must agree within this relative tolerance; otherwise the row is
# left PENDING ("scale_mismatch"): never scored, never marked.
ORIGIN_BAR_SCALE_TOLERANCE = 0.05

# ``plan_rescore``: an already-scored row is re-scored only when today's rule
# moves its actual by more than this relative amount (float/rounding noise and
# 2-decimal vendor prices stay as they are).
RESCORE_REL_TOLERANCE = 1e-4

# Origin sources that are the price actually used at forecast time (not a
# stored-bar stand-in), i.e. the ones the scale check can compare to bars.
_EXACT_ORIGIN_SOURCES = frozenset({"origin_price", "naive_same_cycle", "naive_same_day"})

# US/Eastern calendar date is the "trading day" key for the one-row-per-day
# upsert (forecasting rebuild F1). An hourly cycle at 21:00 ET on day D is
# still day D even though its UTC timestamp is already day D+1.
_EASTERN_TZ_NAME = "America/New_York"

# Minimum positive MSE to prevent division-by-zero when a model is extremely
# accurate over a stretch.
_MIN_MSE = 0.0001

# run_monte_carlo publishes the 5th/95th simulated-path percentiles as
# MC_Lower/MC_Upper (forecasting_engine.py) -- a 90% prediction interval,
# alpha = 1 - 0.90 = 0.10. Only monte_carlo rows (and, since 2026-12, the
# measurement-only monte_carlo_t shadow's own 5th/95th band) populate
# forecast_lower/forecast_upper; every other model is a point forecast with
# no interval.
MC_NOMINAL_COVERAGE = 0.90
MC_INTERVAL_ALPHA = 1.0 - MC_NOMINAL_COVERAGE

# --- Monte Carlo band calibration (2026-11-25) --------------------------------
# run_monte_carlo's band is a Gaussian GBM interval. On the live ledger it held
# 79% (h=10) and 68% (h=30) of outcomes instead of 90%, and 72%/62% on
# high-dividend names, whose errors spread ~1.7-2.1x wider than the band
# implied (docs/known_issues/forecast_mc_band_undercoverage_2026_11.md).
# mc_band_calibration() turns that measured miss rate into a per-symbol,
# per-horizon widening factor ("split-conformal" calibration): the
# ``MC_NOMINAL_COVERAGE`` quantile of the symbol's past standardized errors,
# divided by the Gaussian z for that coverage. Only outcomes that matured
# before the forecast are read (no lookahead). The factor never narrows the
# model's own band (floor 1.0) and is capped, so one crash cannot blow every
# band up without limit.
MC_BAND_CALIBRATION_WINDOW_DAYS = 180
MC_BAND_CALIBRATION_MIN_ROWS = 40
MC_BAND_CALIBRATION_MIN_INDEPENDENT = 3
MC_BAND_CALIBRATION_MAX_SCALE = 3.0

# --- Effective (independent) observation counting (2026-11-19 review,
# finding 12) -----------------------------------------------------------------
# The ledger holds one row per model per US/Eastern trading day, but an
# h-day forecast's outcome spans h trading days, so the outcomes of
# forecasts made on consecutive days share h-1 of their h daily returns.
# n such rows carry roughly n/h independent observations, not n (for the
# MEAN of overlapping h-day errors the variance inflation is exactly ~h; for
# squared errors under Gaussian returns the Bartlett sum is ~2h/3, so n/h is
# slightly conservative). Thirty daily rows of a 90-day forecast are about
# ONE market move, not thirty. Maturity thresholds (FORECAST_SKILL_MIN_OBS,
# FORECAST_NAIVE_GATE_MIN_OBS) are therefore judged on
# :func:`count_non_overlapping_outcomes`, and the lookback is widened per
# horizon (:func:`effective_lookback_days`) so it can hold that many
# outcomes at all. The error statistics themselves (MSE, median |log
# error|) still use every daily row: overlapping rows don't bias a mean or
# median, they only make it look more precise than it is.
#
# Consequence on a young ledger: equal weights (cold start) at every horizon
# until a model has FORECAST_SKILL_MIN_OBS (30) independent outcomes -- ~300
# trading days of daily forecasts at h=10. That is the intended outcome, not
# a gap: with 30 independent squared errors an MSE still has ~26% relative
# standard error (sqrt(2/30) under Gaussian errors, more with fat tails), and
# estimated combination weights routinely lose to equal weights when the
# estimation sample is small (the "forecast combination puzzle": Stock &
# Watson 2004; Smith & Wallis 2009). Weighting on fewer outcomes would be
# weighting on noise.
#
# Calendar days per trading day: 365.25 calendar days hold ~252 NYSE
# sessions (261 weekdays minus ~9 holidays).
_CALENDAR_DAYS_PER_TRADING_DAY = 365.25 / 252.0


def count_non_overlapping_outcomes(days: Iterable, horizon_days: int) -> int:
    """Number of NON-overlapping ``horizon_days``-day outcomes among the
    forecast days ``days`` -- the effective count of independent
    observations.

    Greedy from the earliest day: a day is counted when it is on or after
    the previous counted day's due date (``day + BDay(h)``, the same
    business-day convention as the tracker's due date and the F3 gate
    cutoff). Two forecasts spaced that far apart share no daily return
    (the first ends at the close the second starts from). For equal-length
    windows this earliest-first greedy choice is the maximum possible set.

    ``days`` are date-likes (``YYYY-MM-DD`` strings, dates or Timestamps);
    duplicates and unparsable values are ignored. ``horizon_days < 1`` is
    treated as 1 (every distinct day is its own outcome). Returns 0 for no
    days. Pure; never raises on well-formed input.
    """
    idx = pd.DatetimeIndex(pd.to_datetime(pd.Series(list(days), dtype=object), errors="coerce"))
    idx = idx.dropna()
    if len(idx) == 0:
        return 0
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    idx = idx.normalize().unique().sort_values()
    h = max(1, int(horizon_days))
    due = idx + pd.offsets.BDay(h)
    count = 0
    i = 0
    n = len(idx)
    while i < n:
        count += 1
        # BDay(h >= 1) always lands strictly after the day, so i advances.
        i = int(idx.searchsorted(due[i], side="left"))
    return count


def effective_lookback_days(window_days: int, horizon_days: int, min_obs: int) -> int:
    """Calendar-day lookback for a ``horizon_days`` maturity check: the
    configured ``window_days``, widened when it is too short to ever hold
    ``min_obs`` non-overlapping completed outcomes.

    ``min_obs`` non-overlapping h-day outcomes span ``min_obs * h`` trading
    days of forecasts, and the newest one needs another ``h`` to complete,
    so the lookback must reach back ``(min_obs + 1) * h`` trading days
    (converted at 365.25/252 calendar days per session). With the 365-day
    window and ``min_obs = 30`` that is ~450 days at h=10 and ~4,000 at
    h=90. ``window_days`` is a floor, never shortened. The query is
    naturally bounded by what the ledger holds: a widened window over a
    young ledger just reads all of it, and the effective count -- not the
    window -- decides maturity.
    """
    h = max(1, int(horizon_days))
    needed = int(math.ceil((max(0, int(min_obs)) + 1) * h * _CALENDAR_DAYS_PER_TRADING_DAY))
    return max(int(window_days), needed)


def band_calibration_lookback_days(
    window_days: int, horizon_days: int, min_rows: int, min_independent: int
) -> int:
    """Calendar-day lookback for the Monte Carlo band calibration of one
    horizon: the configured ``window_days``, widened when it is too short to
    ever hold ``min_rows`` matured rows or ``min_independent`` non-overlapping
    outcomes (the same reasoning as :func:`effective_lookback_days`).

    ``min_independent`` non-overlapping h-day outcomes span
    ``min_independent * h`` trading days of forecasts and the newest needs
    another ``h`` to mature: ``(min_independent + 1) * h`` sessions. A row
    matures ``h`` sessions after it is made, so ``min_rows`` matured rows
    need ``min_rows + h`` sessions. Sessions convert to calendar days at
    365.25/252. ``window_days`` is a floor, never shortened.
    """
    h = max(1, int(horizon_days))
    by_independent = int(math.ceil(
        (max(0, int(min_independent)) + 1) * h * _CALENDAR_DAYS_PER_TRADING_DAY))
    by_rows = int(math.ceil((max(0, int(min_rows)) + h) * _CALENDAR_DAYS_PER_TRADING_DAY))
    return max(int(window_days), by_independent, by_rows)


def compute_skill_weights_from_stats(
    model_stats: Dict[str, Tuple[int, float]],
    min_obs: int,
) -> Dict[str, float]:
    """Pure function: normalized inverse-MSE weights from per-model (n, mse).

    Single source of truth for the cold-start / inverse-MSE / graduated-
    degrade formula, shared by ForecastTracker.get_skill_weights and
    pilots/observability.py's two bulk-SQL siblings (_portfolio_forecast_stats,
    _forecast_stats_by_symbol) -- eliminating the "three copies must stay in
    sync" risk that let this bug exist in triplicate undetected.

    1. If NO model has n >= min_obs (nobody is mature yet): equal weights
       across EVERY model in model_stats -- the genuine full-cold-start case,
       UNCHANGED from prior behavior.
    2. If ANY model is mature: inverse-MSE weights computed over the MATURE
       SUBSET ONLY, normalized to sum to 1.0. Immature models are ABSENT
       from the returned dict (not weight 0.0) -- one cold model no longer
       drags N-1 warm models back to uniform.

    Measurement-only names (forecasting rebuild F1/F3, and the Monte Carlo
    mean since the 2026-12 review): ``blend``, ``gated_blend`` and
    ``monte_carlo`` are dropped from ``model_stats`` entirely, and no
    NON_BLEND_MODEL_NAMES entry (``naive`` included) can end the cold start
    on its own -- case 1 applies unless at least one blend-eligible model is
    mature. ``naive`` otherwise stays in the arithmetic exactly as before F1
    (see ``_SKILL_ARITHMETIC_EXCLUDED``).

    Returns {} when model_stats is empty. Never raises -- callers own their
    own try/except (this function is pure math over already-fetched stats).
    """
    model_stats = {
        name: stats for name, stats in (model_stats or {}).items()
        if name not in _SKILL_ARITHMETIC_EXCLUDED
    }
    if not model_stats:
        return {}

    mature = {name: stats for name, stats in model_stats.items() if stats[0] >= min_obs}

    if not any(name not in NON_BLEND_MODEL_NAMES for name in mature):
        n_models = len(model_stats)
        return {name: 1.0 / n_models for name in model_stats}

    inv_mse: Dict[str, float] = {}
    for name, (_, mse) in mature.items():
        mse = max(0.0, mse)
        inv_mse[name] = 1.0 / max(mse, _MIN_MSE)

    total = sum(inv_mse.values())
    if total <= 0:
        n_mature = len(inv_mse)
        return {name: 1.0 / n_mature for name in inv_mse}

    return {name: w / total for name, w in inv_mse.items()}


def compute_coverage_and_interval_score(
    rows: "Sequence[Tuple[float, float, float]]",
    alpha: float,
) -> Tuple[Optional[float], Optional[float]]:
    """Pure function: ``(empirical_coverage, mean_interval_score)`` from a
    sequence of ``(actual_price, forecast_lower, forecast_upper)`` rows.

    Single source of truth for the coverage-fraction / Gneiting-Raftery
    (2007) interval-score formulas, shared by
    ``ForecastTracker.coverage_report``/``interval_score_stats`` (single-
    symbol) and ``pilots/observability.py``'s bulk-SQL sibling — the same
    "one formula, not three independently-drifting copies" precedent
    ``compute_skill_weights_from_stats`` above already established for skill
    weights (see that function's own docstring for the incident this pattern
    exists to prevent)::

        IS_alpha(l, u, y) = (u - l)
                            + (2/alpha) * (l - y) * 1{y < l}
                            + (2/alpha) * (y - u) * 1{y > u}

    Returns ``(None, None)`` for an empty sequence or a non-positive
    ``alpha`` — never divides by zero, never fabricates a measurement from
    nothing (CONSTRAINT #4). Callers own their own min-observation gating
    (this function does no cold-start check itself, matching
    ``compute_skill_weights_from_stats``'s own "pure math over already-
    fetched stats" scope) and their own try/except (CONSTRAINT #6) — never
    raises on well-formed numeric input.
    """
    if not rows or alpha <= 0:
        return None, None

    covered = 0
    scores = []
    for actual, lo, hi in rows:
        if lo <= actual <= hi:
            covered += 1
        score = hi - lo
        if actual < lo:
            score += (2.0 / alpha) * (lo - actual)
        elif actual > hi:
            score += (2.0 / alpha) * (actual - hi)
        scores.append(score)

    n = len(rows)
    return covered / n, float(sum(scores) / n)


def standardized_abs_band_error(row, z: float) -> Optional[float]:
    """``|e|`` for one matured ``(actual_price, forecast_lower, forecast_upper,
    band_scale)`` row, measured against the RAW model band (see
    :func:`compute_band_scale`): ``|band_scale * z * (ln actual - c) / w|``
    with ``c``/``w`` the log-space centre/half-width of the recorded band and
    ``band_scale`` ``None`` -> 1.0. The row's raw band covers the outcome iff
    ``|e| <= z``; a band widened by ``k`` around the same centre covers it iff
    ``|e| <= k * z``. ``None`` for an unusable row (non-finite or
    non-positive price/bound/scale, ``upper <= lower``, half-width < 1e-12).
    Shared by :func:`compute_band_scale` and
    ``forecasting/forecast_band_aci.py``. Never raises."""
    try:
        actual, lo, hi, scale = row
        actual, lo, hi = float(actual), float(lo), float(hi)
        k_row = 1.0 if scale is None else float(scale)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) and v > 0 for v in (actual, lo, hi, k_row)):
        return None
    if hi <= lo:
        return None
    w = (math.log(hi) - math.log(lo)) / 2.0
    if w < 1e-12:
        return None
    c = (math.log(hi) + math.log(lo)) / 2.0
    return abs(k_row * z * (math.log(actual) - c) / w)


def compute_band_scale(
    rows: "Iterable[Tuple[float, float, float, Optional[float]]]",
    nominal_coverage: float = MC_NOMINAL_COVERAGE,
    max_scale: float = MC_BAND_CALIBRATION_MAX_SCALE,
) -> Tuple[Optional[float], int]:
    """Pure function: ``(scale, n_used)`` -- how much a symmetric log-space
    prediction band must widen for ``nominal_coverage`` of past outcomes to
    have landed inside it.

    ``rows`` are matured ``(actual_price, forecast_lower, forecast_upper,
    band_scale)`` tuples. Each row's band is read as a Gaussian interval in
    log price: centre ``c = (ln lower + ln upper) / 2`` (the simulated
    median) and half-width ``w = (ln upper - ln lower) / 2 = z * sigma_h``,
    where ``z`` is the standard-normal quantile for ``nominal_coverage``
    (1.645 for 90%). The standardized error is then
    ``e = band_scale * z * (ln actual - c) / w``. Multiplying by the row's
    own recorded ``band_scale`` (``None`` -> 1.0: a row written before
    calibration existed) undoes any widening already applied, so ``e`` is
    always measured against the RAW model band. Without that, a calibrated
    band would look well calibrated, the next factor would fall back to 1.0
    and the bands would oscillate.

    ``scale = quantile(|e|, nominal_coverage) / z``, clipped to
    ``[1.0, max_scale]`` (never narrower than the model's own band). With
    Gaussian errors of the right size ``scale`` is ~1.0.

    Rows with a non-finite or non-positive price/bound, or a degenerate band
    (``w < 1e-12``), are skipped. Returns ``(None, 0)`` when nothing usable
    is left -- never a made-up factor (CONSTRAINT #4). Never raises on
    well-formed input.
    """
    try:
        z = statistics.NormalDist().inv_cdf(0.5 + float(nominal_coverage) / 2.0)
    except (ValueError, statistics.StatisticsError):
        return None, 0
    errs = []
    for row in rows or ():
        e = standardized_abs_band_error(row, z)
        if e is not None:
            errs.append(e)
    if not errs:
        return None, 0
    errs.sort()
    # Linear-interpolated quantile (numpy's default "linear" method).
    pos = (len(errs) - 1) * float(nominal_coverage)
    i = int(math.floor(pos))
    j = min(i + 1, len(errs) - 1)
    q = errs[i] + (errs[j] - errs[i]) * (pos - i)
    scale_out = min(float(max_scale), max(1.0, q / z))
    return scale_out, len(errs)


def eastern_trading_day(ts) -> Optional[str]:
    """US/Eastern calendar date (``YYYY-MM-DD``) of a forecast timestamp.

    ``ts`` may be a ``datetime``, ``pd.Timestamp`` or ISO-8601 string. A
    timezone-naive value is taken to be UTC (every writer in this codebase
    records ``datetime.now(timezone.utc)``). Returns ``None`` when ``ts``
    cannot be parsed -- a row with no day key is simply not deduplicated,
    never given a fabricated one.
    """
    try:
        t = pd.Timestamp(ts)
        if pd.isna(t):
            return None
        if t.tzinfo is None:
            t = t.tz_localize("UTC")
        return t.tz_convert(_EASTERN_TZ_NAME).strftime("%Y-%m-%d")
    except Exception:
        return None


def _due_date_et(forecast_ts, horizon_days: int) -> Optional[pd.Timestamp]:
    """Due date of a forecast: its US/Eastern calendar day plus
    ``horizon_days`` business days (tz-naive, midnight). The same convention
    as :meth:`ForecastTracker.naive_gate_stats`. ``None`` when ``forecast_ts``
    cannot be parsed."""
    day = eastern_trading_day(forecast_ts)
    if day is None:
        return None
    return pd.Timestamp(day) + pd.offsets.BDay(max(0, int(horizon_days)))


@functools.lru_cache(maxsize=131072)
def _et_day_of_ts_str(ts: str) -> Optional[str]:
    """Memoized :func:`eastern_trading_day` for a ledger ``forecast_ts``
    string. Pre-F1 cycles stamped every model x horizon of a cycle with one
    timestamp, so a backlog of ~10^6 rows has only ~10^4 distinct values."""
    return eastern_trading_day(ts)


@functools.lru_cache(maxsize=131072)
def _due_of_ts_str(ts: str, horizon_days: int) -> Optional[pd.Timestamp]:
    """Memoized :func:`_due_date_et` for a ledger ``forecast_ts`` string
    (identical result)."""
    day = _et_day_of_ts_str(ts)
    if day is None:
        return None
    return pd.Timestamp(day) + pd.offsets.BDay(max(0, int(horizon_days)))


def _only_holidays_between(prior_bar: pd.Timestamp, due: pd.Timestamp) -> bool:
    """True when every weekday in ``(prior_bar, due]`` is an NYSE holiday,
    i.e. no trading session was skipped and ``prior_bar`` is the last
    completed session at or before ``due``. An unavailable holiday calendar
    reads as False (fail closed: the row stays pending)."""
    try:
        import holidays
        nyse = holidays.NYSE()
        days = pd.bdate_range(prior_bar + pd.Timedelta(days=1), due)
        return all(d.date() in nyse for d in days)
    except Exception:
        return False

def _binomial_two_sided_p(k: int, n: int) -> Optional[float]:
    """Two-sided exact sign-test p-value for ``k`` successes in ``n`` trials
    at p = 0.5. ``None`` when ``n == 0``. Uses ``scipy.stats.binomtest`` when
    available, else an exact sum over ``math.comb`` (identical for p = 0.5,
    where the distribution is symmetric)."""
    if n <= 0:
        return None
    try:
        from scipy.stats import binomtest
        return float(binomtest(k, n, 0.5, alternative="two-sided").pvalue)
    except Exception:
        pass
    # Symmetric at p=0.5: P(X <= min(k, n-k)) doubled, capped at 1.
    lo = min(k, n - k)
    tail = sum(math.comb(n, i) for i in range(lo + 1)) / (2.0 ** n)
    return float(min(1.0, 2.0 * tail))


def compute_skill_vs_naive(
    pairs: "Sequence[Tuple]",
    min_price: float = 1.0,
    horizon_days: Optional[int] = None,
) -> Dict[str, Dict[str, object]]:
    """Pure function: per-model log-error skill against the naive baseline.

    ``pairs`` rows are ``(model_name, forecast_price, actual_price,
    naive_price, naive_actual_price)`` where the naive row is the one
    recorded for the SAME (symbol, horizon, US/Eastern forecast day).
    ``naive_price`` is the price at forecast time (naive = "price stays
    flat"), so it is also the direction reference.

    Per model, over pairs with every price > 0 and ``naive_price >=
    min_price`` (sub-$1 names are excluded -- a log error on a $0.02 stock is
    dominated by tick noise and ARIMA/CNN-LSTM blow-ups there):

    * ``n`` -- scored pairs.
    * ``median_abs_log_error`` -- median ``|ln(forecast / actual)|``.
    * ``naive_median_abs_log_error`` -- naive's median ``|ln(naive / naive_actual)|``
      on exactly the same pairs.
    * ``pct_beating_naive`` -- share of pairs whose model error is strictly
      below naive's (a tie counts as not beating).
    * ``wins`` / ``losses`` / ``ties``.
    * ``sign_test_p`` -- two-sided exact binomial p-value on wins vs losses
      (ties dropped); ``None`` when there are no untied pairs.
    * ``direction_hit_rate`` -- share of pairs where
      ``sign(forecast - naive_price) == sign(actual - naive_price)``, over
      pairs where both signs are non-zero (``direction_n``); ``None`` when
      ``direction_n == 0``.

    * ``n_eff`` -- only when ``horizon_days`` is given and each pair carries
      a sixth element, its forecast day: the number of NON-overlapping
      ``horizon_days``-day outcomes among the scored pairs
      (:func:`count_non_overlapping_outcomes`). ``n`` counts daily pairs,
      whose h-day outcomes overlap; ``n_eff`` is the independent count the
      F3 gate's ``min_obs`` is judged on.
    * ``skill_p`` -- alongside ``n_eff``: one-sided p-value that the model's
      mean ``|log error|`` is below naive's on the same pairs, in day order
      (:func:`forecasting.overlap_robust_test.lower_loss_p_value`); ``None``
      when it cannot be tested.

    A model with zero scored pairs is omitted. ``naive`` itself is never
    scored against itself. Never raises on well-formed numeric input.
    """
    buckets: Dict[str, list] = {}
    days_by_model: Dict[str, list] = {}
    for row in pairs:
        model_name, f, a, p0, a0 = row[:5]
        if model_name == MODEL_NAIVE:
            continue
        try:
            f, a, p0, a0 = float(f), float(a), float(p0), float(a0)
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(x) and x > 0 for x in (f, a, p0, a0)):
            continue
        if p0 < min_price:
            continue
        buckets.setdefault(model_name, []).append((f, a, p0, a0))
        if len(row) > 5:
            days_by_model.setdefault(model_name, []).append(row[5])

    out: Dict[str, Dict[str, object]] = {}
    for model_name, rows in buckets.items():
        m_err = []
        n_err = []
        wins = losses = ties = 0
        hits = dir_n = 0
        for f, a, p0, a0 in rows:
            em = abs(math.log(f / a))
            en = abs(math.log(p0 / a0))
            m_err.append(em)
            n_err.append(en)
            if em < en:
                wins += 1
            elif em > en:
                losses += 1
            else:
                ties += 1
            sf = (f > p0) - (f < p0)
            sa = (a > p0) - (a < p0)
            if sf != 0 and sa != 0:
                dir_n += 1
                if sf == sa:
                    hits += 1
        n = len(rows)
        out[model_name] = {
            "n": n,
            "median_abs_log_error": float(statistics.median(m_err)),
            "naive_median_abs_log_error": float(statistics.median(n_err)),
            "pct_beating_naive": wins / n,
            "wins": wins,
            "losses": losses,
            "ties": ties,
            "sign_test_p": _binomial_two_sided_p(wins, wins + losses),
            "direction_hit_rate": (hits / dir_n) if dir_n else None,
            "direction_n": dir_n,
        }
        if horizon_days is not None and len(days_by_model.get(model_name, ())) == n:
            out[model_name]["n_eff"] = count_non_overlapping_outcomes(
                days_by_model[model_name], horizon_days,
            )
            order = np.argsort(np.asarray([str(d)[:10] for d in days_by_model[model_name]]), kind="stable")
            out[model_name]["skill_p"] = lower_loss_p_value(
                (np.asarray(m_err) - np.asarray(n_err))[order], horizon_days,
            )
    return out


# Floor on a median |log error| before inverting it into a gate weight, so a
# (vanishingly unlikely) exact-zero median can't divide by zero.
_MIN_LOG_ERROR = 1e-6

# Gate rejection reasons (compute_naive_gate), surfaced for logging/tests.
GATE_REASON_NO_STATS = "no scored pairs"
GATE_REASON_TOO_FEW = "too few scored pairs"
GATE_REASON_NOT_BETTER = "does not beat naive by the required margin"
GATE_REASON_NOT_SIGNIFICANT = "its edge over naive could be luck (significance test not passed)"
GATE_REASON_NOT_PRODUCED = "admitted but produced no forecast this cycle"
GATE_REASON_RETIRED = "retired (archived 2026-12)"


def compute_naive_gate(
    skill_stats: Mapping[str, Mapping[str, object]],
    candidates: Iterable[str],
    min_improvement: float,
    min_obs: int,
    equal_weight_shrink: float = 0.0,
    max_p_value: float = 1.0,
) -> Dict[str, object]:
    """Pure function: the forecasting rebuild F3 naive gate for one
    (symbol, horizon).

    ``skill_stats`` is :func:`compute_skill_vs_naive`'s output for that
    (symbol, horizon): each model's median ``|ln(forecast / actual)|`` and
    naive's median on exactly the same (symbol, US/Eastern day) pairs, plus
    ``n``. The caller restricts it to rows whose outcome had matured before
    the forecast being gated (see ``ForecastTracker.naive_gate_stats``).
    ``candidates`` are the models that actually produced a (guard-surviving)
    forecast this cycle.

    A model is ADMITTED when all of these hold:

    * it is blend-eligible (not in ``NON_BLEND_MODEL_NAMES``);
    * ``n_eff >= min_obs`` NON-overlapping scored outcomes (2026-11-19
      review, finding 12: daily pairs of an h-day forecast overlap, so the
      daily count ``n`` overstates the evidence about h-fold). Stats without
      ``n_eff`` fail closed (rejected as too few): ``naive_gate_stats``
      always supplies it;
    * ``median_model <= median_naive * (1 - min_improvement)``;
    * its edge is unlikely to be luck (2026-12): the one-sided ``skill_p`` is
      ``<= max_p_value / m``, where ``m`` counts the eligible models with
      ``n_eff >= min_obs`` here (Bonferroni; ``m`` never depends on how well
      they did). A missing ``skill_p`` fails closed. ``max_p_value >= 1``
      skips this condition: the margin-only rule used before 2026-12. A
      non-finite ``max_p_value`` admits nothing. Rule, simulation and limits:
      ``.claude/naive_gate_significance_implementation_plan.md``.

    Weights over the admitted models that are also in ``candidates`` are
    ``1 / median_model``, normalized to sum to 1. An admitted model that did
    not produce a forecast this cycle is left out and the rest renormalize
    (graduated degrade). When nothing is left, ``fallback_to_naive`` is True
    and ``weights`` is empty: the caller publishes naive (the price at
    forecast time), never a blend of models that failed the gate.

    ``equal_weight_shrink`` (``lam``) shrinks those inverse-error weights
    toward equal weights (the forecast combination puzzle: estimated
    weights are noisy, equal weights are hard to beat). It is applied AFTER
    the final admitted-and-produced set of ``k`` survivors is known:
    ``w_i = lam / k + (1 - lam) * inv_i / sum(inv)``. Non-finite ``lam``
    counts as 0.0 (checked before the clamp, because a NaN passes a
    ``min``/``max`` clamp), and ``lam`` is clamped to [0, 1]. ``0.0`` (the
    default here) is bit-identical to the unshrunk weights; ``k == 1`` is
    unchanged for any ``lam``.

    Returns ``{"weights": {model: w}, "admitted": [...sorted],
    "rejected": {model: reason}, "fallback_to_naive": bool}``. ``admitted``
    lists only the models that carry weight. Never raises on well-formed
    input.
    """
    cand = {c for c in candidates if c not in NON_BLEND_MODEL_NAMES}
    rejected: Dict[str, str] = {}
    inv: Dict[str, float] = {}
    try:
        alpha = float(max_p_value)
    except (TypeError, ValueError):
        alpha = float("nan")
    test_on = not alpha >= 1.0  # NaN: the test stays on and nothing passes it
    n_tested = 0
    if test_on:
        for name, st in skill_stats.items():
            if name in NON_BLEND_MODEL_NAMES or name in RETIRED_MODEL_NAMES or not st:
                continue
            n_eff = st.get("n_eff")
            n_tested += int(n_eff is not None and int(n_eff) >= int(min_obs))
    for name in sorted(cand | {m for m in skill_stats if m not in NON_BLEND_MODEL_NAMES}):
        if name in RETIRED_MODEL_NAMES:
            # Retired: never admitted, whatever its old stats say.
            rejected[name] = GATE_REASON_RETIRED
            continue
        stats = skill_stats.get(name)
        if not stats:
            rejected[name] = GATE_REASON_NO_STATS
            continue
        try:
            n_eff = stats.get("n_eff")
            n = int(n_eff) if n_eff is not None else 0
            med = float(stats["median_abs_log_error"])
            naive_med = float(stats["naive_median_abs_log_error"])
        except (KeyError, TypeError, ValueError):
            rejected[name] = GATE_REASON_NO_STATS
            continue
        if n < int(min_obs):
            rejected[name] = GATE_REASON_TOO_FEW
            continue
        if not (math.isfinite(med) and math.isfinite(naive_med)
                and med <= naive_med * (1.0 - float(min_improvement))):
            rejected[name] = GATE_REASON_NOT_BETTER
            continue
        if test_on:
            p = stats.get("skill_p")
            if p is None or not float(p) <= alpha / max(1, n_tested):
                rejected[name] = GATE_REASON_NOT_SIGNIFICANT
                continue
        if name not in cand:
            rejected[name] = GATE_REASON_NOT_PRODUCED
            continue
        inv[name] = 1.0 / max(med, _MIN_LOG_ERROR)

    total = sum(inv.values())
    weights = {name: v / total for name, v in inv.items()} if total > 0 else {}
    try:
        lam = float(equal_weight_shrink)
    except (TypeError, ValueError):
        lam = 0.0
    if not math.isfinite(lam):
        lam = 0.0
    lam = min(1.0, max(0.0, lam))
    if lam > 0.0 and len(weights) > 1:
        k = len(weights)
        weights = {name: lam / k + (1.0 - lam) * w for name, w in weights.items()}
    return {
        "weights": weights,
        "admitted": sorted(weights),
        "rejected": rejected,
        "fallback_to_naive": not weights,
    }


def _latest_row_per_day(df: "pd.DataFrame") -> "pd.DataFrame":
    """Collapse a ``forecast_errors`` frame to the LAST row per
    ``(symbol, model_name, [horizon_days,] day)``.

    Day key: ``forecast_day`` when present; for legacy rows (``NULL``) the
    US/Eastern date of ``forecast_ts``. Adds ``day`` and ``_ts`` columns and
    drops rows whose timestamp can't be parsed. Shared by ``skill_vs_naive``
    and ``naive_gate_stats`` so both score the same one-row-per-day ledger.
    """
    ts = pd.to_datetime(df["forecast_ts"], utc=True, format="ISO8601", errors="coerce")
    # ``YYYY-MM-DD`` of the US/Eastern wall-clock time, via numpy's day
    # truncation (the same strings ``.dt.strftime("%Y-%m-%d")`` gives, at a
    # fraction of its cost on the 10^3-10^4 pre-F1 hourly rows a symbol can
    # have per horizon); NaT stays missing.
    et_naive = ts.dt.tz_convert(_EASTERN_TZ_NAME).dt.tz_localize(None)
    legacy_day = pd.Series(
        et_naive.to_numpy(dtype="datetime64[ns]").astype("datetime64[D]").astype(str),
        index=df.index, dtype=object,
    ).where(ts.notna(), None)
    df = df.copy()
    df["day"] = df["forecast_day"].where(df["forecast_day"].notna(), legacy_day)
    df["_ts"] = ts
    df = df.dropna(subset=["day", "_ts"])
    keys = ["symbol", "model_name", "day"]
    if "horizon_days" in df.columns:
        keys.insert(2, "horizon_days")
    return df.sort_values(["_ts", "id"]).drop_duplicates(subset=keys, keep="last")


# ── Bulk-read speed helpers (2026-12 prefetch fix) ───────────────────────────
# The forecast-ledger prefetch (gate, band calibration, four skill-weight
# horizons) used to parse timestamps, run ``BDay`` arithmetic and build a
# DataFrame once per symbol / per model / per call. These helpers hold the
# once-per-frame versions. Every result is bit-identical to the per-symbol
# code (pinned by ``tests/test_forecast_tracker_prefetch_speed_2026_12.py``,
# which keeps the old implementations as its oracle); whatever a helper cannot
# prove identical it declines with ``None``/``_FastPathUnavailable`` and the
# caller runs the per-symbol code unchanged. A decline that is about ONE
# symbol's rows (a degenerate price ratio) sends only that symbol to the
# per-symbol code (batch review 22, br007); one that is about the frame's
# shape (non-ISO day text, unexpected dtypes) still sends the whole frame.

_ISO_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


class _FastPathUnavailable(Exception):
    """The vectorised path cannot reproduce the per-symbol result exactly
    (for the rows it was handed: one symbol's, in the gate's bulk path)."""


class _DayCalendar:
    """Sorted unique ISO ``YYYY-MM-DD`` day strings of one frame, parsed ONCE
    (the same ``pd.to_datetime`` call ``count_non_overlapping_outcomes``
    makes) with the ``BDay(h)`` due date of every day cached per horizon."""

    __slots__ = ("ns", "pos", "_due")

    def __init__(self, ns: "np.ndarray", pos: Dict[str, int]) -> None:
        self.ns = ns
        self.pos = pos
        self._due: Dict[int, "np.ndarray"] = {}

    def due_ns(self, horizon_days: int) -> "np.ndarray":
        """``day + BDay(h)`` (int64 ns) per calendar day -- the same offset
        ``count_non_overlapping_outcomes`` and the gate cutoff use."""
        h = max(1, int(horizon_days))
        due = self._due.get(h)
        if due is None:
            idx = pd.DatetimeIndex(self.ns.view("M8[ns]"))
            due = (idx + pd.offsets.BDay(h)).as_unit("ns").asi8
            self._due[h] = due
        return due

    def codes(self, days) -> "np.ndarray":
        pos = self.pos
        return np.fromiter((pos[d] for d in days), dtype=np.int64)


def _build_day_calendar(day_values: Iterable) -> "Optional[_DayCalendar]":
    """Calendar over the distinct ISO day strings in ``day_values``; ``None``
    when any is not plain ``YYYY-MM-DD`` text that parses (the caller then
    keeps the per-call parse, whose format inference could differ)."""
    uniq = sorted(set(day_values))
    if not uniq:
        return None
    for d in uniq:
        if not isinstance(d, str) or _ISO_DAY_RE.fullmatch(d) is None:
            return None
    parsed = pd.to_datetime(pd.Series(uniq, dtype=object), errors="coerce")
    if parsed.isna().any() or getattr(parsed.dt, "tz", None) is not None:
        return None
    ns = pd.DatetimeIndex(parsed).as_unit("ns").asi8
    if len(ns) > 1 and not bool(np.all(ns[1:] > ns[:-1])):
        return None
    return _DayCalendar(ns, {d: i for i, d in enumerate(uniq)})


def _count_non_overlapping_codes(codes: "np.ndarray", cal: _DayCalendar, horizon_days: int) -> int:
    """:func:`count_non_overlapping_outcomes` on day positions into ``cal``
    (same greedy walk: the next counted day is the first on or after the
    previous counted day's due date)."""
    if len(codes) == 0:
        return 0
    u = np.unique(codes)
    idx = cal.ns[u]
    nxt = np.searchsorted(idx, cal.due_ns(horizon_days)[u], side="left").tolist()
    n = len(nxt)
    count = 0
    i = 0
    while i < n:
        count += 1
        i = nxt[i]
    return count


def _skill_stats_from_columns(
    models: "np.ndarray", f: "np.ndarray", a: "np.ndarray", p0: "np.ndarray",
    a0: "np.ndarray", day_codes: "np.ndarray", cal: _DayCalendar,
    min_price: float, horizon_days: int,
) -> Dict[str, Dict[str, object]]:
    """:func:`compute_skill_vs_naive` (with ``horizon_days`` and the forecast
    day, as the F3 gate calls it) on parallel float64 columns, row order as
    the per-pair loop sees it. Same filters, same ``math.log`` per value, same
    ``statistics.median``, same key order; raises ``_FastPathUnavailable``
    when a price ratio is not a finite positive float (the scalar code would
    raise or yield inf there)."""
    keep = (
        (models != MODEL_NAIVE)
        & np.isfinite(f) & np.isfinite(a) & np.isfinite(p0) & np.isfinite(a0)
        & (f > 0) & (a > 0) & (p0 > 0) & (a0 > 0)
        & ~(p0 < min_price)
    )
    if not keep.any():
        return {}
    models, f, a, p0, a0, day_codes = (
        models[keep], f[keep], a[keep], p0[keep], a0[keep], day_codes[keep],
    )
    with np.errstate(all="ignore"):
        r_m = f / a
        r_n = p0 / a0
    if not (np.all(np.isfinite(r_m)) and np.all(np.isfinite(r_n))
            and np.all(r_m > 0) and np.all(r_n > 0)):
        raise _FastPathUnavailable("degenerate price ratio")
    em = np.abs(np.fromiter(map(math.log, r_m.tolist()), dtype=np.float64, count=len(r_m)))
    en = np.abs(np.fromiter(map(math.log, r_n.tolist()), dtype=np.float64, count=len(r_n)))
    win = em < en
    loss = em > en
    sf = (f > p0).astype(np.int8) - (f < p0).astype(np.int8)
    sa = (a > p0).astype(np.int8) - (a < p0).astype(np.int8)
    dir_ok = (sf != 0) & (sa != 0)
    hit = dir_ok & (sf == sa)
    mcodes, uniques = pd.factorize(models, sort=False)
    out: Dict[str, Dict[str, object]] = {}
    for k, model_name in enumerate(uniques):
        sel = np.flatnonzero(mcodes == k)
        n = int(len(sel))
        wins = int(win[sel].sum())
        losses = int(loss[sel].sum())
        dir_n = int(dir_ok[sel].sum())
        hits = int(hit[sel].sum())
        out[model_name] = {
            "n": n,
            "median_abs_log_error": float(statistics.median(em[sel].tolist())),
            "naive_median_abs_log_error": float(statistics.median(en[sel].tolist())),
            "pct_beating_naive": wins / n,
            "wins": wins,
            "losses": losses,
            "ties": n - wins - losses,
            "sign_test_p": _binomial_two_sided_p(wins, wins + losses),
            "direction_hit_rate": (hits / dir_n) if dir_n else None,
            "direction_n": dir_n,
            "n_eff": _count_non_overlapping_codes(day_codes[sel], cal, horizon_days),
            "skill_p": lower_loss_p_value(
                (em[sel] - en[sel])[np.argsort(day_codes[sel], kind="stable")], horizon_days,
            ),
        }
    return out


_GATE_ROW_COLUMNS = ["id", "symbol", "model_name", "horizon_days", "forecast_ts",
                     "forecast_day", "forecast_price", "actual_price"]


def _naive_gate_one_symbol(
    srows: list, horizons: Sequence[int], since_by_h: Mapping[int, "pd.Timestamp"],
    cutoff: "pd.Timestamp", min_price: float, blank,
) -> Dict[str, object]:
    """``naive_gate_stats_many``'s body for ONE symbol's ledger rows, exactly as
    it ran before the bulk path (#1656): its own frame, its own collapse, day
    parse and ``BDay`` cut per horizon, and ``compute_skill_vs_naive`` per
    horizon. This is the reference the bulk path must reproduce bit for bit,
    and what it falls back to for a symbol whose rows it cannot prove
    identical (a degenerate price ratio) and, for the whole frame, when the
    frame's shape is unusual. May raise (``math.log(0.0)`` on an underflowing
    ratio does): the caller turns that into the error shape. ``srows`` must be
    in ledger-read order (the collapse breaks ties on ``(_ts, id)``)."""
    result = blank(None)
    df = _latest_row_per_day(pd.DataFrame(srows, columns=_GATE_ROW_COLUMNS))
    by_h = result["by_horizon"]
    for h in horizons:
        sub = df[(df["horizon_days"] == h) & (df["_ts"] >= since_by_h[h])]
        if sub.empty:
            continue
        due = pd.to_datetime(sub["day"], errors="coerce") + pd.offsets.BDay(h)
        sub = sub[due < cutoff]
        if sub.empty:
            continue
        by_h[h] = compute_skill_vs_naive(
            _pairs_with_naive(sub, with_day=True), min_price=min_price, horizon_days=h,
        )
    return result


def _naive_gate_bulk(
    rows: list, syms: Sequence[str], horizons: Sequence[int],
    since_by_h: Mapping[int, "pd.Timestamp"], cutoff: "pd.Timestamp", min_price: float,
    blank, log_failure,
) -> "Optional[Dict[str, Dict[str, object]]]":
    """The per-symbol body of ``naive_gate_stats_many`` over ONE frame: the
    one-row-per-day collapse, the day parse, the ``BDay`` maturity cut and the
    naive pairing run once for every symbol (rows of different symbols never
    interact: every key and join includes the symbol). Same per-symbol result;
    a symbol whose own scoring raises gets the error shape. A symbol whose
    rows hold a degenerate price ratio (``_FastPathUnavailable``) is rescued
    on its own: its result comes from :func:`_naive_gate_one_symbol`, the code
    the bulk path replaces, and every other symbol keeps its bulk result
    (batch review 22, br007: one bad row used to send all ~260 symbols down
    the per-symbol path). ``None`` when the FRAME is not the plain shape this
    reproduces exactly -- the caller then runs the per-symbol loop unchanged."""
    df0 = pd.DataFrame(rows, columns=_GATE_ROW_COLUMNS)
    have = set(df0["symbol"].unique()) if len(df0) else set()
    out: Dict[str, Dict[str, object]] = {}
    for s_ in syms:
        out[s_] = blank(None) if s_ in have else blank("no completed forecasts in window")
    if not have:
        return out
    df = _latest_row_per_day(df0)
    if df.empty:
        return out
    if not (df["forecast_price"].dtype == np.float64 and df["actual_price"].dtype == np.float64):
        return None
    cal = _build_day_calendar(df["day"].unique())
    if cal is None:
        return None
    codes = cal.codes(df["day"])
    hz = df["horizon_days"].to_numpy()
    ts = df["_ts"]
    cutoff_ns = cutoff.to_datetime64().astype("M8[ns]").astype(np.int64)
    is_naive = (df["model_name"] == MODEL_NAIVE).to_numpy()
    sym_col = df["symbol"]
    model_col = df["model_name"].to_numpy(dtype=object)
    f_col = df["forecast_price"].to_numpy()
    a_col = df["actual_price"].to_numpy()
    wanted = set(syms)
    rescue: Dict[str, None] = {}  # symbols handed to the per-symbol code, in the order they tripped
    for h in horizons:
        in_h = (hz == h) & (ts >= since_by_h[h]).to_numpy() & (cal.due_ns(h)[codes] < cutoff_ns)
        if not in_h.any():
            continue
        nv = np.flatnonzero(in_h & is_naive)
        md = np.flatnonzero(in_h & ~is_naive)
        if len(nv) == 0 or len(md) == 0:
            continue
        naive = pd.DataFrame({
            "symbol": sym_col.to_numpy()[nv], "day": df["day"].to_numpy()[nv],
            "naive_price": f_col[nv], "naive_actual": a_col[nv],
        })
        models = pd.DataFrame({
            "symbol": sym_col.to_numpy()[md], "day": df["day"].to_numpy()[md],
            "model_name": model_col[md], "forecast_price": f_col[md],
            "actual_price": a_col[md], "_code": codes[md],
        })
        merged = models.merge(naive, on=["symbol", "day"], how="inner")
        if merged.empty:
            continue
        sym_codes, sym_uniq = pd.factorize(merged["symbol"], sort=False)
        order = np.argsort(sym_codes, kind="stable")
        sorted_codes = sym_codes[order]
        bounds = np.flatnonzero(np.diff(sorted_codes)) + 1
        starts = np.concatenate(([0], bounds)).tolist()
        ends = np.concatenate((bounds, [len(order)])).tolist()
        mm = merged["model_name"].to_numpy(dtype=object)
        mf = merged["forecast_price"].to_numpy()
        ma = merged["actual_price"].to_numpy()
        mp0 = merged["naive_price"].to_numpy()
        ma0 = merged["naive_actual"].to_numpy()
        mc = merged["_code"].to_numpy()
        for a, b in zip(starts, ends, strict=True):
            s_ = sym_uniq[int(sorted_codes[a])]
            if s_ not in wanted or s_ in rescue or out[s_]["reason"] == "error":
                continue
            ix = order[a:b]
            try:
                out[s_]["by_horizon"][h] = _skill_stats_from_columns(
                    mm[ix], mf[ix], ma[ix], mp0[ix], ma0[ix], mc[ix], cal, min_price, h,
                )
            except _FastPathUnavailable:
                # This symbol only: skip it from here on (horizons already
                # scored in bulk are replaced below, never kept half-done).
                rescue[s_] = None
            except Exception as exc:
                log_failure(s_, exc)
                out[s_] = blank("error")
    if rescue:
        # Only the rescued symbols' original rows, in ledger-read order (the
        # old per-symbol grouping), one pass over ``rows``.
        by_sym: Dict[str, list] = {}
        for r in rows:
            if r[1] in rescue:
                by_sym.setdefault(r[1], []).append(r)
        names = list(rescue)
        logger.warning(
            "ForecastTracker.naive_gate_stats_many: %d of %d symbol(s) hold a degenerate price ratio and "
            "took the per-symbol path (the rest stayed on the bulk path): %s%s",
            len(names), len(syms), ", ".join(names[:10]), " ..." if len(names) > 10 else "",
        )
        for s_ in names:
            try:
                out[s_] = _naive_gate_one_symbol(by_sym[s_], horizons, since_by_h, cutoff, min_price, blank)
            except Exception as exc:  # the old loop's behaviour: this symbol is the error shape
                log_failure(s_, exc)
                out[s_] = blank("error")
    return out


def skill_model_stats_from_rows(
    df: "pd.DataFrame", horizon_days: int
) -> Dict[str, Dict[str, tuple]]:
    """``{symbol: {model_name: (n_eff, mse)}}`` from completed
    ``forecast_errors`` rows (columns ``id, symbol, model_name, forecast_ts,
    forecast_day, squared_error``) -- the inputs
    ``compute_skill_weights_from_stats`` expects.

    One row per (symbol, model, US/Eastern day) via ``_latest_row_per_day``;
    ``n_eff`` is the count of NON-overlapping ``horizon_days`` outcomes
    (``count_non_overlapping_outcomes``), ``mse`` the per-day mean squared
    error. Shared by ``ForecastTracker.get_skill_weights`` and the
    read-only ``pilots/observability.py`` aggregates so every reader judges
    maturity the same way (2026-11-19 review, finding 12). Empty dict for
    an empty frame.
    """
    if df is None or df.empty:
        return {}
    df = _latest_row_per_day(df)
    out: Dict[str, Dict[str, tuple]] = {}
    fast = _skill_model_stats_fast(df, horizon_days)
    if fast is not None:
        return fast
    for (sym, name), grp in df.groupby(["symbol", "model_name"], sort=True):
        out.setdefault(str(sym), {})[str(name)] = (
            count_non_overlapping_outcomes(grp["day"], horizon_days),
            float(grp["squared_error"].astype(float).mean()),
        )
    return out


def _skill_model_stats_fast(df: "pd.DataFrame", horizon_days: int) -> "Optional[Dict[str, Dict[str, tuple]]]":
    """``skill_model_stats_from_rows``' per-(symbol, model) loop with the day
    text parsed once for the whole collapsed frame (no ``groupby`` frames, no
    per-group ``to_datetime``/``BDay``). Same group order (sorted symbol, then
    model), same per-group ``Series.mean``; ``None`` when the frame is not the
    plain shape this reproduces exactly (the caller then runs the loop)."""
    try:
        if df.empty or df["symbol"].isna().any() or df["model_name"].isna().any():
            return None
        cal = _build_day_calendar(df["day"].unique())
        if cal is None:
            return None
        codes = cal.codes(df["day"])
        sym_codes, sym_uniq = pd.factorize(df["symbol"], sort=True)
        mod_codes, mod_uniq = pd.factorize(df["model_name"], sort=True)
        key = sym_codes.astype(np.int64) * len(mod_uniq) + mod_codes
        order = np.argsort(key, kind="stable")
        skey = key[order]
        bounds = np.flatnonzero(np.diff(skey)) + 1
        starts = np.concatenate(([0], bounds)).tolist()
        ends = np.concatenate((bounds, [len(skey)])).tolist()
        se = df["squared_error"].astype(float).to_numpy()
        out: Dict[str, Dict[str, tuple]] = {}
        for a, b in zip(starts, ends, strict=True):
            idx = order[a:b]
            k = int(skey[a])
            sym = sym_uniq[k // len(mod_uniq)]
            name = mod_uniq[k % len(mod_uniq)]
            out.setdefault(str(sym), {})[str(name)] = (
                _count_non_overlapping_codes(codes[idx], cal, horizon_days),
                float(pd.Series(se[idx]).mean()),
            )
        return out
    except Exception:
        return None


def _pairs_with_naive(df: "pd.DataFrame", with_day: bool = False) -> list:
    """``(model, forecast, actual, naive_price, naive_actual)`` tuples for
    :func:`compute_skill_vs_naive`: every non-naive row joined to the naive
    row of the same ``(symbol, day)``. ``df`` must already be ONE horizon,
    collapsed by :func:`_latest_row_per_day`. Empty when there is no naive
    row to pair with. ``with_day=True`` appends the forecast day as a sixth
    element (for the effective-count ``n_eff``).
    """
    naive = df[df["model_name"] == MODEL_NAIVE][
        ["symbol", "day", "forecast_price", "actual_price"]
    ].rename(columns={"forecast_price": "naive_price", "actual_price": "naive_actual"})
    if naive.empty:
        return []
    models = df[df["model_name"] != MODEL_NAIVE]
    merged = models.merge(naive, on=["symbol", "day"], how="inner")
    cols = [
        merged["model_name"], merged["forecast_price"], merged["actual_price"],
        merged["naive_price"], merged["naive_actual"],
    ]
    if with_day:
        cols.append(merged["day"])
    return list(zip(*cols, strict=True))


def _positive_or_none(value) -> Optional[float]:
    """``float(value)`` when it is a finite, strictly positive number, else
    ``None``."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v > 0 else None


def closes_from_bars(bars) -> "Optional[pd.Series]":
    """Positive closes indexed by tz-naive, date-normalized day (last value
    per day, sorted) from a bars DataFrame with a ``Close`` column or a
    Series of closes. ``None`` for anything unusable. Never raises."""
    try:
        if bars is None:
            return None
        if isinstance(bars, pd.DataFrame):
            if bars.empty or "Close" not in bars.columns:
                return None
            closes = bars["Close"].copy()
        else:
            closes = pd.Series(bars).copy()
        if closes.empty:
            return None
        idx = pd.to_datetime(closes.index)
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_localize(None)
        closes.index = idx.normalize()
        closes = pd.to_numeric(closes, errors="coerce")
        closes = closes[~closes.index.duplicated(keep="last")].sort_index()
        closes = closes[closes.notna() & (closes > 0)]
        return closes if not closes.empty else None
    except Exception:  # noqa: BLE001
        return None


def _naive_origin_maps(naive_rows: "Iterable[tuple]") -> "Tuple[dict, dict]":
    """``(by_ts, by_day)`` naive prices from ``(forecast_ts, forecast_day,
    forecast_price)`` rows ordered oldest first: the price recorded in the
    same cycle (identical ``forecast_ts`` -- ``record_forecasts`` stamps every
    model of a call with one timestamp) and the LAST price of each
    US/Eastern day (legacy NULL-day rows keyed on their ET day)."""
    by_ts: Dict[str, float] = {}
    by_day: Dict[str, float] = {}
    for ts, day, price in naive_rows:
        p = _positive_or_none(price)
        if p is None:
            continue
        by_ts[str(ts)] = p
        d = day or _et_day_of_ts_str(str(ts))
        if d:
            by_day[str(d)] = p
    return by_ts, by_day


def _prior_close(closes, day) -> Optional[float]:
    """Last stored close STRICTLY BEFORE ``day`` (a ``YYYY-MM-DD`` US/Eastern
    date), only when it is at most ``ORIGIN_PROXY_MAX_AGE_DAYS`` calendar
    days older; else ``None``. Never a bar from the forecast day or later
    (that close happened after an intraday forecast)."""
    if closes is None or not day:
        return None
    try:
        d = pd.Timestamp(day)
        pos = int(closes.index.searchsorted(d, side="left")) - 1  # closes is sorted
        if pos < 0:
            return None
        if (d - closes.index[pos]).days > ORIGIN_PROXY_MAX_AGE_DAYS:
            return None
        return float(closes.iloc[pos])
    except Exception:  # noqa: BLE001
        return None


def _scale_agrees(origin: float, day, closes) -> Optional[bool]:
    """Does an exact origin price agree with the stored bars' scale around
    the forecast day? References: the recent close strictly before the day
    (:func:`_prior_close`) and the forecast day's own close. ``True`` when
    any reference is within ``ORIGIN_BAR_SCALE_TOLERANCE`` (relative),
    ``False`` when references exist and none is, ``None`` when there is no
    reference to compare with."""
    if closes is None or not day:
        return None
    refs = []
    prior = _prior_close(closes, day)
    if prior is not None:
        refs.append(prior)
    try:
        d = pd.Timestamp(day)
        if d in closes.index:
            refs.append(float(closes.loc[d]))
    except Exception:  # noqa: BLE001
        pass
    if not refs:
        return None
    return any(abs(r / float(origin) - 1.0) <= ORIGIN_BAR_SCALE_TOLERANCE for r in refs)


def _resolve_origin(origin_col, forecast_ts, day, by_ts, by_day, closes):
    """``(origin_price, source)`` for one ledger row, in order of exactness:
    the row's own ``origin_price``; the naive price of the same cycle; the
    naive price of the same US/Eastern day; the last stored close strictly
    before the forecast day, if at most ``ORIGIN_PROXY_MAX_AGE_DAYS`` old
    (a classification stand-in for rows that predate naive recording --
    never written back into ``origin_price``). ``(None, None)`` when nothing
    is known."""
    own = _positive_or_none(origin_col)
    if own is not None:
        return own, "origin_price"
    if str(forecast_ts) in by_ts:
        return by_ts[str(forecast_ts)], "naive_same_cycle"
    if day and str(day) in by_day:
        return by_day[str(day)], "naive_same_day"
    proxy = _prior_close(closes, day)
    if proxy is not None:
        return proxy, "bar_close"
    return None, None


# US/Eastern session bounds for :func:`_reference_close`. A cycle at or after
# the close, or before the open, prices the symbol at a completed session's
# close; a cycle in between prices it mid-session.
_SESSION_OPEN_ET = (9, 30)
_SESSION_CLOSE_ET = (16, 0)


def _reference_close(closes, forecast_ts, day) -> Optional[float]:
    """The stored close that a row's live origin price corresponds to, read
    from the SAME (current) bar series as the due-date close:

    * a cycle at or after the 16:00 ET close: the forecast day's own bar;
    * a pre-market cycle, or a weekend / holiday stamp: the last close
      strictly before the forecast day (:func:`_prior_close`, same
      ``ORIGIN_PROXY_MAX_AGE_DAYS`` limit);
    * a cycle during the session (09:30-16:00 ET): ``None``. Its origin is a
      mid-session price that matches no stored close, so no scale can be
      measured; the row keeps the plain due-date close.

    ``None`` too when the needed bar does not exist. Never a bar after the
    forecast day. Never raises."""
    if closes is None or not day:
        return None
    try:
        d = pd.Timestamp(day)
        t = pd.Timestamp(forecast_ts)
        if t.tzinfo is None:
            t = t.tz_localize("UTC")
        t_et = t.tz_convert(_EASTERN_TZ_NAME)
        hm = (t_et.hour, t_et.minute)
        same_et_day = t_et.strftime("%Y-%m-%d") == d.strftime("%Y-%m-%d")
        if not same_et_day:
            return None
        is_session_day = d in closes.index
        if is_session_day and hm >= _SESSION_CLOSE_ET:
            ref = float(closes.loc[d])
            return ref if math.isfinite(ref) and ref > 0 else None
        if is_session_day and hm >= _SESSION_OPEN_ET:
            return None
    except Exception:  # noqa: BLE001
        return None
    return _prior_close(closes, day)


def _raw_due_price(due, by_day: "Mapping[str, float]", plain_close) -> Optional[float]:
    """The plain share price on a row's due date: the ``naive`` row recorded
    that US/Eastern day (the live price the pipeline saw, never rescaled
    for a later dividend), else the stored due-date close ``plain_close``.

    The stored close is the price itself when it is read soon after the due
    date, as the live scorer does. Read after a later ex-date (a backlog, a
    re-score) it is lower by the dividends paid since, which is why the
    naive row comes first. ``None`` when neither is a positive number.
    """
    try:
        key = pd.Timestamp(due).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        key = None
    p = _positive_or_none(by_day.get(key)) if key else None
    return p if p is not None else _positive_or_none(plain_close)


def _consistent_due_price(due_close: float, origin: Optional[float], source: Optional[str],
                          ref_close: Optional[float]) -> float:
    """Due-date price expressed in the forecast day's price scale.

    ``price_bars`` holds the vendor's split- AND dividend-adjusted closes
    (``settings.FMP_BARS_ADJUSTMENT='dividend-adjusted'``) and is rescaled in
    place after every ex-date and split, while a row's origin and forecast
    stay in the raw price the model saw. Comparing a raw origin with a bar
    that was rescaled after the forecast understates the realized move by
    every dividend paid since (MFA ~5%, PSEC 2-8% on the 2026-11 ledger).
    So the realized move is measured INSIDE one series and applied to the
    origin: ``origin * due_close / ref_close`` -- the total-return
    equivalent price, which no later re-adjustment can change.

    Only for an exact origin (``_EXACT_ORIGIN_SOURCES``) with a reference
    close. A ``bar_close`` proxy origin IS the reference close (factor 1), and
    a row without a reference (a mid-session cycle, see :func:`_reference_close`)
    keeps the plain due-date close, as before. Never raises."""
    try:
        if source not in _EXACT_ORIGIN_SOURCES:
            return float(due_close)
        o = _positive_or_none(origin)
        r = _positive_or_none(ref_close)
        if o is None or r is None or not math.isfinite(o) or not math.isfinite(r):
            return float(due_close)
        return float(due_close) * o / r
    except Exception:  # noqa: BLE001
        return float(due_close)


def _restrict_to_common_days(done: "pd.DataFrame", need: "Iterable[str]") -> "pd.DataFrame":
    """Keep only the ``(symbol, day)`` groups of ``done`` (completed rows of
    ONE horizon, collapsed by :func:`_latest_row_per_day`) on which EVERY
    model in ``need`` has a row -- the matched subset on which models can be
    compared with each other. Rows of models outside ``need`` on those days
    are dropped too. Empty frame when no day qualifies."""
    need = set(need)
    if done.empty or not need:
        return done.iloc[0:0]
    sub = done[done["model_name"].isin(need)]
    per_day = sub.groupby(["symbol", "day"])["model_name"].agg(set)
    common = per_day[per_day.apply(lambda s: need <= s)].index
    if len(common) == 0:
        return done.iloc[0:0]
    return sub.set_index(["symbol", "day"]).loc[common].reset_index()


def ledger_columns(conn: sqlite3.Connection) -> "set[str]":
    """Column names of ``forecast_errors`` on ``conn`` (empty set when the
    table is missing or the PRAGMA fails). Never raises."""
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(forecast_errors)").fetchall()}
    except Exception:  # noqa: BLE001
        return set()


#: ``actual_price_raw / actual_price`` outside this is a different share scale (a
#: split between the forecast and its due date), not an outcome. Same bounds as
#: ``forecast_band_shadow.SCALE_RATIO_BOUNDS``.
_BAND_SCALE_RATIO_BOUNDS = (0.80, 1.25)


def band_actual_sql(columns: "Iterable[str]", alias: str = "") -> str:
    """SQL expression for the realized outcome a PREDICTION BAND is checked
    against: the plain share price ``actual_price_raw`` when the ledger has
    it, else ``actual_price``.

    ``actual_price`` is the total-return outcome (price plus dividends,
    :func:`_consistent_due_price`), which every point-forecast skill measure,
    the blend weights and the naive gate use. The Monte Carlo band forecasts
    the PRICE (its drift has the dividend yield taken out,
    ``forecasting_engine.MC_DIVIDEND_DRIFT_ENABLED``), so checking it against
    total return would count every dividend as a miss and widen the
    calibrated band for no reason. Rows scored before the price column
    existed fall back to ``actual_price``, which the scoring rule of that
    time recorded as the plain due-date close.

    After a split the plain price is in new shares while the forecast is in old
    ones ($16.53 against a $168 forecast, 10:1), and every such row reads as a
    miss that widens the band up to its cap. ``actual_price`` is measured in the
    forecast day's scale, so it is used when the two disagree by more than
    ``_BAND_SCALE_RATIO_BOUNDS``. Only fixed column names and constants are
    interpolated -- never caller data.
    """
    pre = f"{alias}." if alias else ""
    if "actual_price_raw" in set(columns or ()):
        raw, total = f"{pre}actual_price_raw", f"{pre}actual_price"
        lo, hi = _BAND_SCALE_RATIO_BOUNDS
        # A NULL raw price makes the WHEN unknown, so it reaches the COALESCE.
        return (f"CASE WHEN {total} > 0 AND ({raw} / {total} < {lo} OR {raw} / {total} > {hi}) "
                f"THEN {total} ELSE COALESCE({raw}, {total}) END")
    return f"{pre}actual_price"


#: Scoring conventions (2026-11-25, operator: "show both"). ``total_return``
#: scores against ``actual_price`` (price plus dividends, the outcome every
#: weight and gate uses); ``price_return`` against ``actual_price_raw`` (the
#: plain share price, which the Monte Carlo band forecasts).
CONVENTION_TOTAL_RETURN = "total_return"
CONVENTION_PRICE_RETURN = "price_return"
SCORING_CONVENTIONS = (CONVENTION_PRICE_RETURN, CONVENTION_TOTAL_RETURN)
NO_PRICE_RETURN_COLUMN = "price-return outcome not recorded in this ledger"


def convention_actual_sql(convention: Optional[str], columns: "Iterable[str]",
                          alias: str = "") -> Optional[str]:
    """SQL column holding the realized outcome for one scoring convention,
    with NO cross-fill: ``price_return`` is ``actual_price_raw`` only (a row
    without it is left out, never scored on the total-return outcome) and
    ``total_return`` is ``actual_price``. ``None`` for ``price_return`` on a
    ledger without the column. ``ValueError`` on an unknown convention.
    Only fixed column names are interpolated."""
    pre = f"{alias}." if alias else ""
    if convention == CONVENTION_TOTAL_RETURN:
        return f"{pre}actual_price"
    if convention == CONVENTION_PRICE_RETURN:
        return f"{pre}actual_price_raw" if "actual_price_raw" in set(columns or ()) else None
    raise ValueError(f"unknown scoring convention: {convention!r}")


def scorable_rows_sql(columns: "Iterable[str]", alias: str = "") -> str:
    """SQL predicate fragment, with a leading ``" AND "``, that keeps only
    SCORABLE ``forecast_errors`` rows: not marked ``unscorable_reason`` and
    not known to have an origin price below ``MIN_SCORABLE_ORIGIN_PRICE``.

    Every skill aggregate over the ledger appends it (the tracker's own
    readers and ``pilots/observability.py``'s bulk siblings). A ledger the
    tracker has not migrated yet (a read-only reader opening an older DB) has
    neither column; the fragment is then ``""`` so the query still runs.
    ``alias`` qualifies the columns (``"fe"`` -> ``fe.unscorable_reason``).
    Only fixed column names and the module constant are interpolated --
    never caller data.
    """
    cols = set(columns or ())
    pre = f"{alias}." if alias else ""
    parts = []
    if "unscorable_reason" in cols:
        parts.append(f"{pre}unscorable_reason IS NULL")
    if "origin_price" in cols:
        parts.append(
            f"({pre}origin_price IS NULL OR {pre}origin_price >= {float(MIN_SCORABLE_ORIGIN_PRICE)!r})"
        )
    return "".join(f" AND {p}" for p in parts)


def _origin_is_unscorable(origin: Optional[float]) -> bool:
    """True when ``origin`` is a real (finite, positive) price below
    ``MIN_SCORABLE_ORIGIN_PRICE``. An unknown origin (None/NaN/non-positive)
    is NOT unscorable: nothing is known about it, so it keeps today's
    treatment rather than being excluded on a guess."""
    try:
        o = float(origin)
    except (TypeError, ValueError):
        return False
    return math.isfinite(o) and 0.0 < o < MIN_SCORABLE_ORIGIN_PRICE


class _TimedRLock:
    """Re-entrant lock that adds up the time callers spent WAITING for it.

    Measurement only (2026-11-24 ForecastingStep bottleneck work): the
    uncontended path is one non-blocking ``acquire``; only a contended
    acquire is timed. Re-entrant because :meth:`ForecastTracker.batch` keeps
    the lock across one symbol's writes while that same thread's read
    methods take it again.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stat_lock = threading.Lock()
        self._wait_s = 0.0
        self._contended = 0

    def acquire(self) -> bool:
        if self._lock.acquire(blocking=False):
            return True
        t0 = time.perf_counter()
        self._lock.acquire()
        waited = time.perf_counter() - t0
        with self._stat_lock:
            self._wait_s += waited
            self._contended += 1
        return True

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()

    def pop_wait(self) -> Tuple[float, int]:
        """``(seconds waited, contended acquires)`` since the last pop."""
        with self._stat_lock:
            out = (self._wait_s, self._contended)
            self._wait_s = 0.0
            self._contended = 0
        return out


class _BatchState:
    """Per-thread state of an open :meth:`ForecastTracker.batch`."""

    __slots__ = ("depth", "holding")

    def __init__(self) -> None:
        self.depth = 0
        self.holding = False


class ForecastTracker:
    """Per-model RMSE-based forecast skill tracker backed by SQLite.

    Typical lifecycle per ``ForecastingEngine.generate_forecast()`` call
    -------------------------------------------------------------------
    1. ``update_actuals(symbol, horizon, current_price, now)`` — fills in
       ``actual_price`` for any past forecasts whose horizon has elapsed.
       Runs whenever a tracker is attached, independent of
       ``settings.FORECAST_SKILL_WEIGHTING_ENABLED``.
    2. ``get_skill_weights(symbol, horizon)`` — returns normalized inverse-RMSE
       weights for the models seen in the rolling window. Only called when
       ``settings.FORECAST_SKILL_WEIGHTING_ENABLED`` is True; otherwise
       ``generate_forecast()`` skips this step entirely and blends with an
       empty ``skill_weights`` dict (the same cold-start static blend used
       before any history exists).
    3. Blend model outputs using those weights (or the static blend when
       step 2 was skipped/cold-started).
    4. ``record_forecasts(symbol, horizon, {model: price, …}, now)`` — stores
       the new forecasts for future validation. Runs whenever a tracker is
       attached, independent of the flag -- this is what backs
       ``get_covered_symbols()``/``forecast_available`` telemetry, so it must
       never depend on whether skill-weighted blending itself is enabled.

    Parameters
    ----------
    db_path : str
        Path to the SQLite database file (default ``"quant_platform.db"``).
    readonly : bool
        When True, the cached connection is opened DATABASE-LEVEL read-only
        (``db_config.sqlite_readonly_uri``, ``?mode=ro``) and ``_ensure_table()``
        is skipped at construction (DDL is itself a write). A readonly instance
        assumes ``forecast_errors`` already exists — true once any write-mode
        tracker has run, which happens before any read-only consumer is
        reachable in practice; if it genuinely doesn't exist yet, reads degrade
        to their normal empty-sentinel behavior (CONSTRAINT #6). A write call
        (``record_forecasts``/``update_actuals``) on a readonly instance is
        rejected at the DB level rather than silently no-op'd (CONSTRAINT #4).
    """

    _TABLE_DDL = """
    CREATE TABLE IF NOT EXISTS forecast_errors (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol         TEXT    NOT NULL,
        model_name     TEXT    NOT NULL,
        horizon_days   INTEGER NOT NULL,
        forecast_ts    TEXT    NOT NULL,
        forecast_price REAL    NOT NULL,
        actual_price   REAL,
        squared_error  REAL,
        forecast_lower REAL,
        forecast_upper REAL,
        recorded_at    TEXT    NOT NULL,
        forecast_day   TEXT,
        gate_fallback  INTEGER,
        gate_admitted  TEXT,
        blend_models   TEXT,
        origin_price   REAL,
        unscorable_reason TEXT,
        band_scale     REAL,
        actual_price_raw REAL,
        squared_error_raw REAL
    )
    """

    _INDEX_DDL = """
    CREATE INDEX IF NOT EXISTS idx_fe_symbol_model_horizon
        ON forecast_errors (symbol, model_name, horizon_days, forecast_ts)
    """

    # Upsert key index (forecasting rebuild F1). PARTIAL (forecast_day IS NOT
    # NULL): legacy rows predating the column have no day key and are never
    # upsert targets, so leaving them out keeps the first-time index build on
    # a multi-million-row ledger cheap. SQLite uses a partial index for any
    # ``forecast_day = ?`` term, since equality implies NOT NULL.
    _DAY_INDEX_DDL = """
    CREATE INDEX IF NOT EXISTS idx_fe_symbol_model_horizon_day
        ON forecast_errors (symbol, model_name, horizon_days, forecast_day)
        WHERE forecast_day IS NOT NULL
    """

    # Pending-row index (perf, 2026-11-25). PARTIAL (actual_price IS NULL):
    # plan_actuals runs once per symbol per cycle under self._lock and looks
    # for that symbol's PENDING rows. The general index above leads with
    # model_name after symbol, so that query could only seek on symbol and
    # walked the symbol's whole history (~30k rows) to find ~2k pending ones.
    # A row leaves this index when update_actuals stamps its actual_price, so
    # it stays the size of the pending backlog. It changes which rows SQLite
    # visits, never which rows match; plan_actuals sorts its candidates back
    # into the old (model_name, horizon_days, forecast_ts, id) order.
    _PENDING_INDEX_DDL = """
    CREATE INDEX IF NOT EXISTS idx_fe_pending_symbol_horizon
        ON forecast_errors (symbol, horizon_days)
        WHERE actual_price IS NULL
    """

    def __init__(self, db_path: Optional[str] = None, *, readonly: bool = False) -> None:
        if db_path is None:
            # This class talks to sqlite directly (sqlite3.connect(), not
            # SQLAlchemy), so it needs a bare filesystem path -- not the
            # sqlite:///<path> URL db_config.resolve_database_url() returns.
            # Only ever resolves to something other than settings.LOCAL_DATA_ROOT
            # / "quant_platform.db" if the operator has explicitly set a custom
            # DATABASE_URL; a non-sqlite (e.g. postgresql://) override falls
            # back to the historical CWD-relative literal, since this class has
            # never supported any backend other than sqlite.
            resolved = resolve_database_url()
            
            try:
                from settings import settings
                fallback = str(settings.LOCAL_DATA_ROOT / "quant_platform.db")
            except Exception:
                import os
                fallback = os.path.join(os.path.expanduser("~"), ".stockpy_local", "quant_platform.db")

            if resolved.startswith("sqlite"):
                from sqlalchemy.engine import make_url
                db_path = make_url(resolved).database or fallback
            else:
                db_path = fallback
        self._db_path = db_path
        self._readonly = readonly
        # ONE reused sqlite connection (opened lazily on first data-method use)
        # replaces the previous per-call open+PRAGMA. A per-ticker×per-horizon
        # caller used to open ~12 short-lived connections per ticker per cycle;
        # now they all share this one, cutting connection/PRAGMA overhead.
        #
        # Thread-safety (option a): the tracker is used inside
        # ``ForecastingEngine.generate_forecast`` which runs inside the
        # forecasting ThreadPoolExecutor, and a single tracker/engine instance
        # can be shared across those worker threads. A single sqlite connection
        # is NOT safe across threads by default, so the connection is opened
        # with ``check_same_thread=False`` and EVERY query is serialized by
        # ``self._lock``. sqlite serializes writes internally anyway, so the
        # lock adds no meaningful contention while guaranteeing correctness.
        #
        # The lock is re-entrant and times contended waits (_TimedRLock) so
        # batch() can hold it across one symbol's writes (2026-11-24).
        self._lock = _TimedRLock()
        self._conn: Optional[sqlite3.Connection] = None
        # batch(): per-thread state, plus measurement-only commit timings.
        self._batch_local = threading.local()
        self._timing_lock = threading.Lock()
        self._commit_s = 0.0
        self._commits = 0
        if not readonly:
            self._ensure_table()

    # -------------------------------------------------------------------------
    # Private helpers
    # -------------------------------------------------------------------------
    def _new_connection(self) -> sqlite3.Connection:
        """Open a fresh sqlite connection with the standard PRAGMAs.

        ``check_same_thread=False`` because the cached connection may be used
        from more than one ThreadPoolExecutor worker; correctness is provided
        by ``self._lock`` guarding every query.
        """
        if self._readonly:
            from db_config import sqlite_readonly_uri
            conn = sqlite3.connect(
                sqlite_readonly_uri(self._db_path), uri=True, check_same_thread=False
            )
            # busy_timeout ONLY — journal_mode=WAL is itself a write and would
            # raise on a non-WAL db read-only (see db_config.create_readonly_db_
            # engine's identical sqlite hook for the full explanation).
            conn.execute("PRAGMA busy_timeout=5000")
            return conn
        conn = sqlite3.connect(self._db_path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")  # concurrent read-write safe
        conn.execute("PRAGMA busy_timeout=5000")  # wait out cross-process locks
        return conn

    def _get_conn(self) -> sqlite3.Connection:
        """Return the cached connection, opening it lazily on first use.

        Callers MUST hold ``self._lock``. Opening lazily (rather than in
        ``__init__``) preserves the dead-letter contract: a ``_db_path`` that
        points at an unwritable location still raises here — inside a method's
        try/except — instead of at construction time.
        """
        if self._conn is None:
            self._conn = self._new_connection()
        return self._conn

    def _safe_rollback(self) -> None:
        """Best-effort rollback of the shared connection after a failed write.

        With a per-call connection the old ``with self._connect()`` context
        manager rolled back on error before discarding the connection; the
        shared connection is long-lived, so a failed write must be rolled back
        explicitly to avoid leaving a dangling transaction. Never raises.
        """
        if self._active_batch() is not None:
            # Inside batch(): the failed call's own savepoint was already
            # rolled back by _write_txn; rolling back the whole connection
            # here would also discard the batch's earlier, successful calls.
            return
        try:
            # Under the lock: another thread's open batch() holds the lock for
            # its whole transaction, so this can never roll back its writes.
            with self._lock:
                if self._conn is not None:
                    self._conn.rollback()
        except Exception:
            pass

    # -------------------------------------------------------------------------
    # Write transactions and batch() (2026-11-24)
    # -------------------------------------------------------------------------
    def _active_batch(self) -> "Optional[_BatchState]":
        state = getattr(self._batch_local, "state", None)
        return state if state is not None and state.depth > 0 else None

    def _timed_commit(self, conn: sqlite3.Connection) -> None:
        t0 = time.perf_counter()
        conn.commit()
        elapsed = time.perf_counter() - t0
        with self._timing_lock:
            self._commit_s += elapsed
            self._commits += 1

    @contextmanager
    def _write_txn(self) -> Iterator[sqlite3.Connection]:
        """The connection for ONE write call, committed when the call ends.

        Outside :meth:`batch`: take the lock, run, commit (exactly the old
        ``with self._lock: ... conn.commit()``). Inside a batch on this
        thread: the first write takes the lock and opens the batch's
        transaction, which then stays open (and the lock held) until the
        batch ends; each call runs in its own SAVEPOINT, so a failing call
        undoes only its own statements -- as a failed call's rollback did
        when every call committed on its own. Raises like the old block did;
        the callers' own try/except log and swallow it.
        """
        state = self._active_batch()
        if state is None:
            with self._lock:
                conn = self._get_conn()
                try:
                    yield conn
                    self._timed_commit(conn)
                except BaseException:
                    # Roll back while still holding the lock (the caller's
                    # _safe_rollback then finds nothing open).
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise
            return
        if not state.holding:
            self._lock.acquire()
            state.holding = True
        conn = self._get_conn()
        if not conn.in_transaction:
            conn.execute("BEGIN")
        conn.execute("SAVEPOINT ft_batch_call")
        try:
            yield conn
        except BaseException:
            try:
                conn.execute("ROLLBACK TO SAVEPOINT ft_batch_call")
                conn.execute("RELEASE SAVEPOINT ft_batch_call")
            except Exception:
                pass
            raise
        conn.execute("RELEASE SAVEPOINT ft_batch_call")

    @contextmanager
    def batch(self) -> Iterator["ForecastTracker"]:
        """Defer the ledger commits of the calls made inside this block, on
        this thread, into ONE commit at the end (one symbol's
        ``update_actuals`` plus its per-horizon ``record_forecasts``).

        * The rows written are exactly those the same calls write without a
          batch; reads made inside it on this thread (``naive_gate_stats``,
          ``get_skill_weights``) see this batch's own writes, as they saw the
          committed ones before.
        * The connection is shared by every thread, so from the batch's
          first write to its commit this thread holds the tracker lock: no
          other thread's statement can land inside (or commit) this
          transaction. The lock is taken lazily at the first write, so
          ``plan_actuals``'s bar loading still happens outside it.
        * A failing call inside the batch is rolled back to its own savepoint
          and logged by that call, as before; the batch's other calls still
          commit. An exception escaping the block rolls the whole batch back,
          is logged, and propagates. A failed final commit is rolled back and
          logged, never raised (CONSTRAINT #6).
        * Whether the outermost block's writes landed is readable after it
          ends, on the same thread, from :meth:`last_batch_committed`: False
          when the final commit failed or the block raised (everything the
          block wrote was rolled back), True otherwise. A caller that must
          not lose the writes retries them outside a batch.
        * Nested ``batch()`` blocks on one thread join the outer one. Other
          threads are unaffected (per-thread state).
        """
        state = getattr(self._batch_local, "state", None)
        if state is None:
            state = _BatchState()
            self._batch_local.state = state
        state.depth += 1
        if state.depth > 1:
            try:
                yield self
            finally:
                state.depth -= 1
            return
        failed = False
        self._batch_local.committed = None
        committed = True
        try:
            yield self
        except BaseException:
            failed = True
            committed = False
            raise
        finally:
            state.depth -= 1
            if state.holding:
                try:
                    conn = self._conn
                    if conn is not None and conn.in_transaction:
                        if failed:
                            conn.rollback()
                            logger.warning(
                                "ForecastTracker.batch: block raised; this batch's "
                                "ledger writes were rolled back."
                            )
                        else:
                            self._timed_commit(conn)
                except Exception as exc:
                    committed = False
                    try:
                        if self._conn is not None:
                            self._conn.rollback()
                    except Exception:
                        pass
                    logger.warning("ForecastTracker.batch commit failed (rolled back): %s", exc)
                finally:
                    state.holding = False
                    self._lock.release()
            # Set in the finally so a block that raised reports False too.
            self._batch_local.committed = committed

    def last_batch_committed(self) -> Optional[bool]:
        """Whether the last outermost :meth:`batch` block that ended on THIS
        thread kept its writes: True (committed, or nothing to commit), False
        (its final commit failed or the block raised, so it was rolled back),
        None (no batch has ended on this thread). Never raises."""
        return getattr(self._batch_local, "committed", None)

    def pop_timings(self) -> Dict[str, float]:
        """Measurement only: ``{"lock_wait_s", "lock_contended", "commit_s",
        "commits"}`` accumulated since the last pop (every thread). Never
        raises."""
        try:
            wait_s, contended = self._lock.pop_wait()
            with self._timing_lock:
                commit_s, commits = self._commit_s, self._commits
                self._commit_s, self._commits = 0.0, 0
            return {"lock_wait_s": float(wait_s), "lock_contended": int(contended),
                    "commit_s": float(commit_s), "commits": int(commits)}
        except Exception:  # noqa: BLE001 - measurement only
            return {}

    def _ensure_table(self) -> None:
        """Create the forecast_errors table and index if they don't exist.

        Uses a short-lived connection (closed immediately) rather than the
        cached one so construction never leaves a live connection pinned to a
        (possibly soon-to-be-swapped) ``_db_path`` — the cached connection is
        opened lazily by the first real data-method call.
        """
        try:
            conn = self._new_connection()
            try:
                conn.execute(self._TABLE_DDL)
                conn.execute(self._INDEX_DDL)
                self._migrate_add_bound_columns(conn)
                # Only after the migration above: on a pre-F1 table the
                # forecast_day column must exist before it can be indexed.
                conn.execute(self._DAY_INDEX_DDL)
                conn.execute(self._PENDING_INDEX_DDL)
                conn.commit()
            finally:
                conn.close()
        except Exception as exc:  # pragma: no cover
            logger.warning("ForecastTracker._ensure_table failed: %s", exc)

    def _migrate_add_bound_columns(self, conn: sqlite3.Connection) -> None:
        """Additive migration: add ``forecast_lower``/``forecast_upper`` to a
        pre-existing ``forecast_errors`` table that predates them.

        ``_TABLE_DDL``'s ``CREATE TABLE IF NOT EXISTS`` already includes both
        columns for a brand-new DB, so this only ever fires against an older
        one. Guarded by ``PRAGMA table_info`` (not a bare ``try/except`` on
        the ``ALTER TABLE`` itself) so it is idempotent and safe to run on
        every startup, matching ``data/historical_store.py``'s established
        additive-migration convention. Never raises -- a failure here is
        caught by ``_ensure_table``'s own try/except and only WARNS
        (CONSTRAINT #6); the table remains usable for every pre-existing
        column either way.
        """
        cols = {row[1] for row in conn.execute("PRAGMA table_info(forecast_errors)").fetchall()}
        if "forecast_lower" not in cols:
            conn.execute("ALTER TABLE forecast_errors ADD COLUMN forecast_lower REAL")
        if "forecast_upper" not in cols:
            conn.execute("ALTER TABLE forecast_errors ADD COLUMN forecast_upper REAL")
        # forecasting rebuild F1: the US/Eastern trading-day upsert key.
        # Nullable; pre-existing rows keep NULL and are never rewritten.
        if "forecast_day" not in cols:
            conn.execute("ALTER TABLE forecast_errors ADD COLUMN forecast_day TEXT")
        # forecasting rebuild F3: naive-gate metadata, set ONLY on
        # gated_blend rows (NULL on every other model and on older rows).
        # gate_fallback: 1 = the gate admitted no model and the row is naive,
        # 0 = a real gated blend. gate_admitted: comma-separated names of the
        # models that carried weight ('' on a fallback).
        if "gate_fallback" not in cols:
            conn.execute("ALTER TABLE forecast_errors ADD COLUMN gate_fallback INTEGER")
        if "gate_admitted" not in cols:
            conn.execute("ALTER TABLE forecast_errors ADD COLUMN gate_admitted TEXT")
        # Published-blend composition (2026-11; the CNN-LSTM was kept out of
        # the blend until F3-admitted, and is retired since 2026-12): set ONLY on `blend` rows, the sorted
        # comma-separated models that carried weight. NULL on every other
        # model and on every row written before the column existed (never
        # backfilled: their composition was not recorded).
        if "blend_models" not in cols:
            conn.execute("ALTER TABLE forecast_errors ADD COLUMN blend_models TEXT")
        # Forecast-ledger honesty (2026-11): the price at forecast ORIGIN
        # (the naive row's price; NULL on rows written before the column,
        # filled in by update_actuals / scripts/score_pending_forecasts.py
        # when the same-cycle naive row is found) and why a row can never be
        # scored (MIN_SCORABLE_ORIGIN_PRICE). NULL reason = scorable.
        if "origin_price" not in cols:
            conn.execute("ALTER TABLE forecast_errors ADD COLUMN origin_price REAL")
        if "unscorable_reason" not in cols:
            conn.execute("ALTER TABLE forecast_errors ADD COLUMN unscorable_reason TEXT")
        # Monte Carlo band calibration (2026-11-25): the widening factor that
        # was applied to this row's published band (monte_carlo rows only;
        # NULL = no calibration, i.e. the raw model band, which is what every
        # row written before the column existed carries).
        if "band_scale" not in cols:
            conn.execute("ALTER TABLE forecast_errors ADD COLUMN band_scale REAL")
        # Price score (2026-11-25): the plain SHARE PRICE on the due date, beside
        # the total-return ``actual_price`` (see :func:`_raw_due_price`). The
        # Monte Carlo band forecasts the price (MC_DIVIDEND_DRIFT_ENABLED), so
        # its calibration and coverage read this (:func:`band_actual_sql`).
        # NULL on rows scored before the column existed;
        # ``scripts/rescore_forecast_ledger.py`` fills it.
        if "actual_price_raw" not in cols:
            conn.execute("ALTER TABLE forecast_errors ADD COLUMN actual_price_raw REAL")
        # Price-return score (2026-11-25): ``(actual_price_raw -
        # forecast_price)^2``, the same error as ``squared_error`` but against
        # the plain share price instead of the total-return outcome, so every
        # forecaster is scored under BOTH conventions. NULL whenever
        # ``actual_price_raw`` is NULL (never filled from ``squared_error``,
        # CONSTRAINT #4) and on unscorable rows.
        if "squared_error_raw" not in cols:
            conn.execute("ALTER TABLE forecast_errors ADD COLUMN squared_error_raw REAL")
        # Backfill from columns already stored on the row (pure arithmetic, no
        # bars, no guess): rows that carry ``actual_price_raw`` but no price
        # error -- scored before this column existed, or by an older process
        # still running during a deploy. Idempotent and a no-op in steady
        # state. Rows without a price stay NULL until
        # ``scripts/rescore_forecast_ledger.py --write`` fills it
        # (``apply_raw_rescore`` writes the error with it).
        reason = " AND unscorable_reason IS NULL" if "unscorable_reason" in cols else ""
        pending = f"""squared_error_raw IS NULL
                 AND actual_price_raw IS NOT NULL
                 AND actual_price IS NOT NULL{reason}"""  # nosec B608 -- fixed SQL text only
        # Read first: an UPDATE takes the ledger's write lock even when it
        # matches no row, and some callers construct a write-mode tracker per
        # request (api/data_api.py) while the forecasting step's workers
        # already contend on that lock. Steady state is a read, no write lock.
        if conn.execute(
            f"SELECT 1 FROM forecast_errors WHERE {pending} LIMIT 1"  # nosec B608 -- fixed SQL text only
        ).fetchone() is not None:
            conn.execute(
                f"""UPDATE forecast_errors
                   SET squared_error_raw = (actual_price_raw - forecast_price)
                                         * (actual_price_raw - forecast_price)
                   WHERE {pending}"""  # nosec B608 -- fixed SQL text only
            )

    # -------------------------------------------------------------------------
    # Public API
    # -------------------------------------------------------------------------
    def record_forecasts(
        self,
        symbol: str,
        horizon_days: int,
        model_prices: Dict[str, float],
        forecast_ts: datetime,
        model_bounds: Optional[Dict[str, Tuple[float, float]]] = None,
        gate_meta: Optional[Dict[str, Tuple[bool, Sequence[str]]]] = None,
        blend_meta: Optional[Dict[str, Sequence[str]]] = None,
        origin_price: Optional[float] = None,
        model_band_scales: Optional[Dict[str, float]] = None,
    ) -> bool:
        """Record per-model forecast prices for future validation.

        **One row per symbol x model x horizon x US/Eastern trading day**
        (forecasting rebuild F1). For each model, inside ``self._lock``:

        1. ``UPDATE`` the existing row with the same
           ``(symbol, model_name, horizon_days, forecast_day)`` key that is
           still PENDING (``actual_price IS NULL``), overwriting
           ``forecast_price``, ``forecast_lower``/``forecast_upper``,
           ``forecast_ts`` and ``recorded_at`` with this call's values;
        2. ``INSERT`` a new row only when step 1 touched nothing.

        A matured row (``actual_price`` set) is never modified. Rows written
        before the ``forecast_day`` column existed carry ``NULL`` and never
        match the key, so they are left exactly as they are. Before F1 every
        hourly cycle appended ~20 correlated rows per symbol per day, which
        made skill weights "mature" after one or two days of one market move.

        Skips models with a price of 0.0 or below (model did not produce output).
        A per-call try/except ensures a DB failure never aborts the caller.

        Returns True when the write succeeded (or there was nothing to
        write), False when it failed and was rolled back (logged). Inside
        :meth:`batch` True means the call's own savepoint was released; the
        batch's final commit is reported by :meth:`last_batch_committed`.

        Parameters
        ----------
        symbol : str
            Ticker symbol (e.g. ``"AAPL"``).
        horizon_days : int
            Forecast horizon in calendar days (e.g. 30).
        model_prices : dict[str, float]
            Mapping of model name → predicted terminal price.
        forecast_ts : datetime
            UTC timestamp when the forecast was computed.
        model_bounds : dict[str, tuple[float, float]], optional
            Mapping of model name → ``(lower, upper)`` published prediction-
            interval bounds, for models that publish one (today, only
            ``monte_carlo`` -- run_monte_carlo's 5th/95th simulated-path
            percentiles). A model absent from this dict, or whose bound pair
            is missing/non-finite, gets ``NULL``/``NULL`` -- never a
            fabricated interval (CONSTRAINT #4). Backs
            ``coverage_report()``/``interval_score_stats()`` below.
        gate_meta : dict[str, tuple[bool, Sequence[str]]], optional
            Forecasting rebuild F3: model name -> ``(fell_back_to_naive,
            admitted_models)``, written to ``gate_fallback`` /
            ``gate_admitted`` on that model's row (in practice only
            ``gated_blend``). Every other row gets ``NULL``/``NULL``. The
            upsert overwrites both along with the price, so a day's row
            always carries the gate decision that produced its price.
        blend_meta : dict[str, Sequence[str]], optional
            Model name -> the models that carried weight in it, written
            sorted and comma-separated to ``blend_models`` (in practice only
            on the published ``blend`` row). Every other row gets ``NULL``;
            the upsert overwrites it with the price.
        origin_price : float, optional
            The price at forecast time, written to ``origin_price`` on every
            row of this call. Defaults to ``model_prices["naive"]`` (naive IS
            the price at forecast time); ``NULL`` when neither is a finite
            positive number. When it is below ``MIN_SCORABLE_ORIGIN_PRICE``
            every row of the call is marked ``unscorable_reason`` at write
            time: still recorded (coverage), never scored.
        model_band_scales : dict[str, float], optional
            Model name -> the calibration factor applied to that model's
            published band (``mc_band_calibration``), written to
            ``band_scale``. Only stored for a model whose bounds are stored
            too; a missing, non-finite or non-positive factor stores
            ``NULL`` (no calibration). Lets ``compute_band_scale`` measure
            later errors against the raw model band.
        """
        model_bounds = model_bounds or {}
        model_band_scales = model_band_scales or {}
        gate_meta = gate_meta or {}
        blend_meta = blend_meta or {}
        try:
            origin: Optional[float] = None
            for cand in (origin_price, model_prices.get(MODEL_NAIVE)):
                try:
                    if cand is not None and math.isfinite(float(cand)) and float(cand) > 0:
                        origin = float(cand)
                        break
                except (TypeError, ValueError):
                    continue
            reason = UNSCORABLE_ORIGIN_BELOW_MIN if _origin_is_unscorable(origin) else None
            now_iso = datetime.now(timezone.utc).isoformat()
            ts_iso = forecast_ts.isoformat() if isinstance(forecast_ts, datetime) else str(forecast_ts)
            day = eastern_trading_day(forecast_ts)
            rows = []
            for name, price in model_prices.items():
                if not (price and price > 0.0):
                    continue
                lower: Optional[float] = None
                upper: Optional[float] = None
                bounds = model_bounds.get(name)
                if bounds is not None:
                    try:
                        lo, hi = bounds
                        if lo is not None and hi is not None and math.isfinite(lo) and math.isfinite(hi):
                            lower, upper = float(lo), float(hi)
                    except (TypeError, ValueError):
                        pass
                g_fallback: Optional[int] = None
                g_admitted: Optional[str] = None
                meta = gate_meta.get(name)
                if meta is not None:
                    fell_back, admitted = meta
                    g_fallback = 1 if fell_back else 0
                    g_admitted = ",".join(sorted(str(m) for m in (admitted or ())))
                b_models: Optional[str] = None
                composition = blend_meta.get(name)
                if composition is not None:
                    b_models = ",".join(sorted({str(m) for m in composition}))
                b_scale: Optional[float] = None
                if lower is not None and upper is not None and name in model_band_scales:
                    try:
                        k = float(model_band_scales[name])
                        if math.isfinite(k) and k > 0:
                            b_scale = k
                    except (TypeError, ValueError):
                        b_scale = None
                rows.append((symbol.upper(), name, horizon_days, ts_iso, price, lower, upper,
                             now_iso, g_fallback, g_admitted, b_models, b_scale))
            if not rows:
                return True
            with self._write_txn() as conn:
                for sym, name, h, ts, price, lower, upper, rec, g_fb, g_adm, b_mod, b_sc in rows:
                    updated = 0
                    if day is not None:
                        cur = conn.execute(
                            """UPDATE forecast_errors
                               SET forecast_price = ?,
                                   forecast_lower = ?,
                                   forecast_upper = ?,
                                   forecast_ts    = ?,
                                   recorded_at    = ?,
                                   gate_fallback  = ?,
                                   gate_admitted  = ?,
                                   blend_models   = ?,
                                   origin_price   = ?,
                                   unscorable_reason = ?,
                                   band_scale     = ?
                               WHERE symbol       = ?
                                 AND model_name   = ?
                                 AND horizon_days = ?
                                 AND forecast_day = ?
                                 AND actual_price IS NULL""",
                            (price, lower, upper, ts, rec, g_fb, g_adm, b_mod, origin, reason,
                             b_sc, sym, name, h, day),
                        )
                        updated = cur.rowcount or 0
                    if updated == 0:
                        conn.execute(
                            """INSERT INTO forecast_errors
                               (symbol, model_name, horizon_days, forecast_ts,
                                forecast_price, forecast_lower, forecast_upper,
                                recorded_at, forecast_day, gate_fallback, gate_admitted,
                                blend_models, origin_price, unscorable_reason, band_scale)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (sym, name, h, ts, price, lower, upper, rec, day, g_fb, g_adm, b_mod,
                             origin, reason, b_sc),
                        )
            return True
        except Exception as exc:
            self._safe_rollback()
            logger.warning("ForecastTracker.record_forecasts(%s, h=%d) failed: %s", symbol, horizon_days, exc)
            return False

    def update_actuals(
        self,
        symbol: str,
        horizon_days: "int | Sequence[int]",
        actual_price: Optional[float],
        as_of: datetime,
        *,
        bars: "Optional[pd.DataFrame | pd.Series]" = None,
        check_scale: bool = False,
        cycle_bars: "Optional[pd.DataFrame]" = None,
    ) -> int:
        """Match past forecasts with their realized due-date closes.

        ``horizon_days`` may be one horizon or a sequence of horizons; every
        horizon given is resolved in ONE pass, with ONE historical-bar read
        for the symbol (``generate_forecast`` passes all its horizons at
        once rather than calling this once per horizon).

        **Due date** (the same convention as :meth:`naive_gate_stats`): the
        US/Eastern calendar day of ``forecast_ts`` plus ``h`` business days,
        ``eastern_day(forecast_ts) + BDay(h)``. A row is eligible only when
        that due date is strictly BEFORE ``as_of``'s US/Eastern day, so the
        due session's bar is final. A row due today stays pending even
        after the close (the next cycle on a later ET day scores it): a row
        is stamped exactly once and never re-scored, so stamping it against
        an in-progress bar would be permanent.

        Each eligible row is scored against the close ON ITS OWN due date,
        never ``actual_price`` (today's price) -- see F5 in
        ``docs/known_issues/forecast_ito_double_correction_and_horizon_units.md``.
        The bar used is the one dated exactly the due date; when that date
        has no bar, the last bar before it is used only if every weekday in
        between is an NYSE holiday (no session was skipped). Otherwise --
        no bar store, a stale store, any lookup failure -- the row is left
        pending and retried next cycle, never stamped with a later bar's
        price (CONSTRAINT #4: a wrong outcome is worse than a pending one).

        **Unscorable rows** (2026-11): a row whose price at forecast ORIGIN
        is below ``MIN_SCORABLE_ORIGIN_PRICE`` is marked ``unscorable_reason``
        and gets NO error: when it matures, its real due-date close is still
        stored in ``actual_price`` but ``squared_error`` stays NULL (never
        0.0, never deleted). The reporting aggregates exclude such rows
        (``scorable_rows_sql``); the blend-weight read (``get_skill_weights``)
        deliberately keeps them, so published values do not change. The
        origin price is the row's ``origin_price``, else the ``naive`` row
        recorded in the same cycle (same ``forecast_ts``) or on the same
        US/Eastern day, else the last stored close strictly before the
        forecast day if at most ``ORIGIN_PROXY_MAX_AGE_DAYS`` old (only when
        bars were loaded). An unknown origin keeps today's treatment. A
        same-cycle naive price is also written back into ``origin_price``.

        ``check_scale=True`` (backlog scoring, see :meth:`plan_actuals`)
        additionally leaves a row pending when its exact origin price and
        the stored bars around its forecast day disagree (a vendor
        re-adjustment) or when its origin price is unknown.

        ``cycle_bars`` (2026-11-24) is the pipeline cycle's own bars frame for
        ``symbol`` (``ForecastingStep`` passes ``ctx.tech_raw[symbol]``, which
        ``HistoricalStore.get_bars_bulk`` served this cycle). Unlike ``bars``
        it changes nothing about WHETHER due-date scoring runs; it only
        replaces the ``HistoricalStore().get_bars`` read that scoring would
        otherwise make, and only when the frame is a stand-in for that read:
        not a substituted fallback frame (``SUBSTITUTED_BARS_ATTR``), and
        covering the same calendar window that read would serve (it is then
        trimmed to exactly that window). Otherwise it is ignored and the
        store is read as before. See :meth:`_cycle_bars_for_window`.

        With ``settings.FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED`` off (the
        test suite's default, an operator opt-out) eligible rows get the
        legacy ``actual_price`` instead; the eligibility rule is the same.
        ``bars`` given explicitly always means due-date scoring from those
        bars (``scripts/score_pending_forecasts.py`` passes the STORED bars
        of a symbol that has left the universe), whatever the flag says.

        Returns
        -------
        int
            Number of rows scored (with an error) by this call. Rows that are
            only marked, or unscorable rows given their realized close, are
            not counted; :meth:`update_actuals_detail` reports every count.
        """
        return int(self.update_actuals_detail(
            symbol, horizon_days, actual_price, as_of, bars=bars, check_scale=check_scale,
            cycle_bars=cycle_bars,
        )["scored"])

    def update_actuals_detail(
        self,
        symbol: str,
        horizon_days: "int | Sequence[int]",
        actual_price: Optional[float],
        as_of: datetime,
        *,
        bars: "Optional[pd.DataFrame | pd.Series]" = None,
        check_scale: bool = False,
        cycle_bars: "Optional[pd.DataFrame]" = None,
    ) -> Dict[str, object]:
        """:meth:`update_actuals` with every count: ``{"scored", "marked",
        "unscorable_actuals"}`` rows actually written, the matching
        ``planned_*`` counts from the plan made in this same call, and
        ``"error"`` (``None``, or the failure text -- e.g. a lock timeout --
        in which case nothing was written: the transaction is rolled back).
        Never raises."""
        out: Dict[str, object] = {
            "scored": 0, "marked": 0, "unscorable_actuals": 0,
            "planned_scored": 0, "planned_marked": 0, "planned_unscorable_actuals": 0,
            "error": None,
        }
        try:
            plan = self.plan_actuals(symbol, horizon_days, as_of, actual_price=actual_price,
                                     bars=bars, check_scale=check_scale,
                                     cycle_bars=cycle_bars)
            score = plan["score"]
            unscorable = plan["unscorable"]
            unsc_actuals = plan["unscorable_actuals"]
            out["planned_scored"] = len(score)
            out["planned_marked"] = len(unscorable)
            out["planned_unscorable_actuals"] = len(unsc_actuals)
            if not score and not unscorable and not unsc_actuals:
                return out
            origins = plan["origin_writeback"]
            raw = plan.get("raw") or {}
            with self._write_txn() as conn:
                # A ledger opened before the price column existed is migrated
                # on open, so this is normally set; checked for safety.
                lcols = ledger_columns(conn)
                raw_set = (",\n                               actual_price_raw = ?"
                           if "actual_price_raw" in lcols else "")
                # The price-return error is computed from the price written in
                # the same statement (NULL raw -> NULL error, never the
                # total-return error).
                raw_err_set = (",\n                               squared_error_raw = (? - forecast_price) * (? - forecast_price)"
                               if raw_set and "squared_error_raw" in lcols else "")
                unsc_raw_err_set = (",\n                               squared_error_raw = NULL"
                                    if raw_err_set else "")
                counts = {}
                before = conn.total_changes
                if unscorable:
                    conn.executemany(
                        """UPDATE forecast_errors
                           SET unscorable_reason = ?
                           WHERE id = ? AND actual_price IS NULL
                             AND unscorable_reason IS NULL""",
                        [(UNSCORABLE_ORIGIN_BELOW_MIN, row_id) for row_id in unscorable],
                    )
                counts["marked"] = conn.total_changes - before
                before = conn.total_changes
                if unsc_actuals:
                    # The realized close is a real observation; the row still
                    # gets no error (squared_error stays NULL).
                    conn.executemany(
                        f"""UPDATE forecast_errors
                           SET actual_price  = ?,
                               squared_error = NULL,
                               origin_price  = COALESCE(origin_price, ?){raw_set}{unsc_raw_err_set}
                           WHERE id = ? AND actual_price IS NULL""",  # nosec B608 -- fixed SQL text only
                        [(price, origins.get(row_id), *((raw.get(row_id),) if raw_set else ()), row_id)
                         for row_id, price in unsc_actuals.items()],
                    )
                counts["unscorable_actuals"] = conn.total_changes - before
                before = conn.total_changes
                if score:
                    conn.executemany(
                        f"""UPDATE forecast_errors
                           SET actual_price  = ?,
                               squared_error = (? - forecast_price) * (? - forecast_price),
                               origin_price  = COALESCE(origin_price, ?){raw_set}{raw_err_set}
                           WHERE id = ? AND actual_price IS NULL""",  # nosec B608 -- fixed SQL text only
                        [(price, price, price, origins.get(row_id),
                          *((raw.get(row_id),) if raw_set else ()),
                          *((raw.get(row_id), raw.get(row_id)) if raw_err_set else ()), row_id)
                         for row_id, price in score.items()],
                    )
                counts["scored"] = conn.total_changes - before
            out.update({k: int(v) for k, v in counts.items()})
            return out
        except Exception as exc:
            self._safe_rollback()
            logger.warning(
                "ForecastTracker.update_actuals(%s, h=%s) failed: %s", symbol, horizon_days, exc
            )
            out.update({"scored": 0, "marked": 0, "unscorable_actuals": 0, "error": str(exc)})
            return out

    def plan_actuals(
        self,
        symbol: str,
        horizon_days: "int | Sequence[int]",
        as_of: datetime,
        *,
        actual_price: Optional[float] = None,
        bars: "Optional[pd.DataFrame | pd.Series]" = None,
        check_scale: bool = False,
        cycle_bars: "Optional[pd.DataFrame]" = None,
    ) -> Dict[str, object]:
        """READ-ONLY: what :meth:`update_actuals` would write for ``symbol``
        right now (same rules; it is what ``update_actuals`` itself runs).

        Each pending row lands in exactly one of:

        * ``score`` ``{row_id: price}`` -- due, scorable, close resolved;
        * ``unscorable_actuals`` ``{row_id: price}`` -- due, unscorable
          (already marked or newly found below the minimum), close resolved:
          gets ``actual_price``, no error;
        * ``waiting`` ``[row_id]`` -- due, close not resolvable (stays pending);
        * ``not_due`` (count) -- not yet due;
        * ``scale_mismatch`` / ``origin_unknown`` ``[row_id]`` -- only with
          ``check_scale``: the exact origin price disagrees with the stored
          bars around the forecast day by more than
          ``ORIGIN_BAR_SCALE_TOLERANCE`` (the bars were re-adjusted after the
          forecast), or no origin price is known at all. Such rows are left
          pending: never scored, never marked.

        ``unscorable`` ``{row_id: (origin, source)}`` lists the rows to mark
        newly (it overlaps ``unscorable_actuals``/``waiting``/``not_due``).
        Also returns ``origin_writeback``, ``models`` ``{row_id: (model_name,
        horizon_days)}``, ``raw`` ``{row_id: price}`` (the plain share price
        on the due date for every row in ``score``/``unscorable_actuals``,
        :func:`_raw_due_price`; written to ``actual_price_raw``) and
        ``bars_loaded``. Raises only on a DB error (``update_actuals``
        catches it).
        """
        empty: Dict[str, object] = {
            "score": {}, "unscorable": {}, "unscorable_actuals": {}, "origin_writeback": {},
            "waiting": [], "not_due": 0, "scale_mismatch": [], "origin_unknown": [],
            "models": {}, "raw": {}, "bars_loaded": False,
        }
        if isinstance(horizon_days, Iterable):
            horizons = sorted({int(h) for h in horizon_days})
        else:
            horizons = [int(horizon_days)]
        if not horizons:
            return empty
        as_of_ts = pd.Timestamp(as_of)
        if as_of_ts.tzinfo is None:
            as_of_ts = as_of_ts.tz_localize("UTC")
        as_of_day = eastern_trading_day(as_of_ts)
        if as_of_day is None:
            return empty
        today_et = pd.Timestamp(as_of_day)

        # Only "?" placeholders and fixed column text are interpolated below.
        placeholders = ",".join("?" for _ in horizons)
        with self._lock:
            conn = self._get_conn()
            cols = ledger_columns(conn)
            origin_expr = "origin_price" if "origin_price" in cols else "NULL"
            day_expr = "forecast_day" if "forecast_day" in cols else "NULL"
            reason_expr = "unscorable_reason" if "unscorable_reason" in cols else "NULL"
            # Rows already marked unscorable are candidates too: when they
            # mature they still get their realized close (never an error).
            candidates = conn.execute(
                f"""SELECT id, model_name, forecast_ts, {day_expr}, horizon_days,
                           {origin_expr}, {reason_expr}
                    FROM forecast_errors
                    WHERE symbol       = ?
                      AND horizon_days IN ({placeholders})
                      AND forecast_ts  <= ?
                      AND actual_price IS NULL""",  # nosec B608
                [symbol.upper(), *horizons, as_of_ts.isoformat()],
            ).fetchall()
            # The pending-row index returns rows in (horizon_days, id) order;
            # restore the order the general index always gave (model_name,
            # horizon_days, forecast_ts, id) so the plan's dicts/lists are
            # identical. Sorting ~2k tuples is cheap next to the scan saved.
            candidates.sort(key=lambda r: (r[1], r[4], r[2], r[0]))
            # Always read: the naive row of a row's DUE day is its plain-price
            # outcome (_raw_due_price), as well as the origin of a row with
            # no origin_price.
            naive_rows = conn.execute(
                f"""SELECT forecast_ts, {day_expr}, forecast_price FROM forecast_errors
                   WHERE symbol = ? AND model_name = ? ORDER BY forecast_ts, id""",  # nosec B608
                (symbol.upper(), MODEL_NAIVE),
            ).fetchall() if candidates else []

        if not candidates:
            return empty
        by_ts, by_day = _naive_origin_maps(naive_rows)

        models: Dict[int, Tuple[str, int]] = {}
        rows = []  # (row_id, forecast_ts, day, origin_col, reason, due_or_None)
        for row_id, model, forecast_ts, forecast_day, h, origin_col, reason in candidates:
            models[row_id] = (model, int(h))
            day = forecast_day or _et_day_of_ts_str(str(forecast_ts))
            due = _due_of_ts_str(str(forecast_ts), int(h))
            rows.append((row_id, forecast_ts, day, origin_col, reason,
                         due if (due is not None and due < today_et) else None))

        from settings import settings as _settings
        lookup = bars is not None or getattr(_settings, "FORECAST_TRACKER_DUE_DATE_LOOKUP_ENABLED", True)
        due_rows = [r for r in rows if r[5] is not None]
        closes = None
        if lookup and (due_rows or check_scale):
            # Loaded OUTSIDE the lock -- it may hit HistoricalStore's own
            # DB/network path, which must never hold this tracker's lock.
            oldest = min((r[5] for r in due_rows), default=today_et)
            for r in rows:
                if r[2]:
                    oldest = min(oldest, pd.Timestamp(r[2]))
            oldest_day = oldest - pd.Timedelta(days=ORIGIN_PROXY_MAX_AGE_DAYS)
            source_bars = bars
            if source_bars is None and cycle_bars is not None:
                source_bars = self._cycle_bars_for_window(symbol, cycle_bars, oldest_day)
            closes = self._load_closes(symbol, oldest_day, source_bars)

        unscorable: Dict[int, Tuple[float, str]] = {}
        origin_writeback: Dict[int, float] = {}
        scale_mismatch: list = []
        origin_unknown: list = []
        due_scorable: list = []
        due_unscorable: list = []
        not_due = 0
        resolved: Dict[int, Tuple[Optional[float], Optional[str], object, object]] = {}
        for row_id, forecast_ts, day, origin_col, reason, due in rows:
            origin, source = _resolve_origin(origin_col, forecast_ts, day, by_ts, by_day, closes)
            resolved[row_id] = (origin, source, forecast_ts, day)
            if check_scale:
                if source is None:
                    origin_unknown.append(row_id)
                    continue
                if source in _EXACT_ORIGIN_SOURCES and _scale_agrees(origin, day, closes) is False:
                    scale_mismatch.append(row_id)
                    continue
            newly = reason is None and _origin_is_unscorable(origin)
            if newly:
                unscorable[row_id] = (float(origin), str(source))
            if source == "naive_same_cycle":
                origin_writeback[row_id] = float(origin)
            if due is None:
                if not newly:
                    not_due += 1
            elif reason is not None or newly:
                due_unscorable.append((row_id, due))
            else:
                due_scorable.append((row_id, due))

        raw: Dict[int, float] = {}
        if lookup:
            prices = (
                self._resolve_due_date_prices(symbol, due_scorable + due_unscorable, closes=closes)
                if closes is not None else {}
            )
            due_of = dict(due_scorable + due_unscorable)
            # Same-series realized move (dividend / split re-adjustment safe):
            # see _consistent_due_price. The plain price goes beside it.
            for rid in list(prices):
                r = _raw_due_price(due_of.get(rid), by_day, prices[rid])
                if r is not None:
                    raw[rid] = r
                origin, source, forecast_ts, day = resolved.get(rid, (None, None, None, None))
                ref = _reference_close(closes, forecast_ts, day)
                prices[rid] = _consistent_due_price(prices[rid], origin, source, ref)
        else:
            fallback = _positive_or_none(actual_price)
            prices = (
                {rid: fallback for rid, _ in due_scorable + due_unscorable}
                if fallback is not None else {}
            )
            raw = dict(prices)
        score = {rid: prices[rid] for rid, _ in due_scorable if rid in prices}
        unsc_actuals = {rid: prices[rid] for rid, _ in due_unscorable if rid in prices}
        waiting = [rid for rid, _ in due_scorable if rid not in prices]
        return {
            "score": score,
            "unscorable": unscorable,
            "unscorable_actuals": unsc_actuals,
            "origin_writeback": {
                rid: o for rid, o in origin_writeback.items() if rid in score or rid in unsc_actuals
            },
            "waiting": waiting,
            "not_due": not_due,
            "scale_mismatch": scale_mismatch,
            "origin_unknown": origin_unknown,
            "models": models,
            "raw": {rid: p for rid, p in raw.items() if rid in score or rid in unsc_actuals},
            "bars_loaded": closes is not None,
        }

    def _load_closes(
        self,
        symbol: str,
        oldest_day: pd.Timestamp,
        bars: "Optional[pd.DataFrame | pd.Series]" = None,
    ) -> "Optional[pd.Series]":
        """Positive, date-normalized, de-duplicated closes for ``symbol``:
        from ``bars`` when given, else ``HistoricalStore().get_bars`` over a
        lookback reaching ``oldest_day``. ``None`` when unavailable. Never
        raises."""
        try:
            if bars is None:
                lookback_days = self._store_lookback_days(oldest_day)
                from data.historical_store import HistoricalStore
                bars = HistoricalStore().get_bars(symbol, lookback_days=lookback_days)
            closes = closes_from_bars(bars)
        except Exception as exc:
            logger.debug("ForecastTracker: due-date close lookup failed for %s: %s", symbol, exc)
            return None
        return closes if closes is not None and not closes.empty else None

    @staticmethod
    def _store_lookback_days(oldest_day: pd.Timestamp) -> int:
        """Calendar-day window ``_load_closes`` asks ``HistoricalStore`` for."""
        span_days = max(0, (pd.Timestamp.now().normalize() - pd.Timestamp(oldest_day)).days)
        # Generous enough to cover a long-stalled backlog without an
        # unbounded fetch -- a due date older than ~10 years is simply
        # not covered and that row stays pending.
        return int(min(max(504, span_days + 30), 3650))

    #: A cycle frame whose first bar is more than this many calendar days
    #: after the store window's first day is taken NOT to cover the window
    #: (weekends + a holiday at the window start fit inside it).
    _CYCLE_BARS_START_SLACK_DAYS = 7

    def _cycle_bars_for_window(
        self,
        symbol: str,
        cycle_bars,
        oldest_day: pd.Timestamp,
    ) -> "Optional[pd.DataFrame]":
        """The cycle's bars frame trimmed to the exact calendar window
        ``_load_closes`` would read from ``HistoricalStore`` (same lookback,
        same ``date >= cutoff`` rule as ``HistoricalStore._read_from_db``),
        or ``None`` -- fall back to the store read -- when the frame cannot
        stand in for that read:

        * it is a substituted fallback frame (``SUBSTITUTED_BARS_ATTR``,
          another vendor's adjustment scale, never stored);
        * the window is wider than the cycle fetches
          (``settings.BARS_BACKFILL_DAYS``) -- a long backlog;
        * its first bar starts more than ``_CYCLE_BARS_START_SLACK_DAYS``
          after the window's first day (a short frame);
        * it is empty, has no ``Close``, or anything about it fails.

        Never raises."""
        try:
            if not isinstance(cycle_bars, pd.DataFrame) or cycle_bars.empty:
                return None
            if "Close" not in cycle_bars.columns:
                return None
            from data.historical_store import SUBSTITUTED_BARS_ATTR
            attrs = getattr(cycle_bars, "attrs", None) or {}
            if not isinstance(attrs, dict):
                return None
            if attrs.get(SUBSTITUTED_BARS_ATTR):
                return None
            # Only a frame data_engine served from HistoricalStore.get_bars_bulk
            # can stand in for the store read: a direct-provider or
            # catastrophic-fallback frame may be on another vendor's
            # adjustment scale without being tagged substituted.
            if not attrs.get(CYCLE_BARS_FROM_STORE_ATTR):
                return None
            from settings import settings as _settings
            lookback_days = self._store_lookback_days(oldest_day)
            from data.bars_window import serving_lookback_days

            # The cycle's frames cover serving_lookback_days() (the
            # BARS_BACKFILL_DAYS window, floored at 450 since 2026-12-21).
            if lookback_days > serving_lookback_days():
                return None
            # Same cutoff as data/historical_store.py::_bars_lookback_cutoff.
            cutoff = pd.Timestamp(
                (pd.Timestamp.now(tz=None) - pd.Timedelta(days=lookback_days)).strftime("%Y-%m-%d")
            )
            idx = pd.to_datetime(cycle_bars.index)
            if getattr(idx, "tz", None) is not None:
                idx = idx.tz_localize(None)
            if len(idx) == 0 or idx.min() > cutoff + pd.Timedelta(days=self._CYCLE_BARS_START_SLACK_DAYS):
                return None
            trimmed = cycle_bars.loc[idx >= cutoff]
            return trimmed if not trimmed.empty else None
        except Exception as exc:  # noqa: BLE001 - fall back to the store read
            logger.debug("ForecastTracker: cycle bars unusable for %s: %s", symbol, exc)
            return None

    def _resolve_due_date_prices(
        self,
        symbol: str,
        pending: "list",
        closes: "Optional[pd.Series]" = None,
    ) -> Dict[int, float]:
        """Look up each pending row's own due-date close.

        Parameters
        ----------
        pending : list[tuple[int, pd.Timestamp]]
            ``(row_id, due_date)`` pairs (US/Eastern due dates, all strictly
            before today's ET day), possibly across several horizons. The
            symbol's bars are read ONCE for all of them.
        closes : pd.Series, optional
            Already-loaded closes (``_load_closes``); read here when absent.

        Returns
        -------
        dict[int, float]
            ``{row_id: price}`` only for rows whose due-date close resolved;
            an unresolved row is absent (left pending, retried next cycle).
            Never raises.
        """
        if not pending:
            return {}
        if closes is None:
            closes = self._load_closes(symbol, min(due for _, due in pending))
        if closes is None or closes.empty:
            return {}

        result: Dict[int, float] = {}
        for row_id, due_ts in pending:
            try:
                if due_ts in closes.index:
                    result[row_id] = float(closes.loc[due_ts])
                    continue
                # No bar on the due date. The last bar before it stands in
                # only when the gap is all NYSE holidays (e.g. a due date on
                # Thanksgiving uses Wednesday's close); a gap containing a
                # real session means the store is missing data, so the row
                # stays pending. Never a bar after the due date.
                prior = closes.index[closes.index < due_ts]
                if len(prior) > 0 and _only_holidays_between(prior[-1], due_ts):
                    result[row_id] = float(closes.loc[prior[-1]])
            except Exception:
                continue
        return result

    def plan_unscorable_scored(
        self,
        symbol: str,
        *,
        bars: "Optional[pd.DataFrame | pd.Series]" = None,
    ) -> Dict[int, Tuple[str, int, float, str]]:
        """READ-ONLY: ALREADY-SCORED rows of ``symbol`` (``actual_price``
        set, not yet marked) whose origin price is below
        ``MIN_SCORABLE_ORIGIN_PRICE`` -- rows scored before the rule existed.

        Origin resolution as in :meth:`plan_actuals` (``origin_price``, the
        same-cycle / same-day ``naive`` row, else the last close in ``bars``
        on or before the forecast day). Returns ``{row_id: (model_name,
        horizon_days, origin, source)}``. On a ledger that predates the
        ``unscorable_reason`` column every scored row is a candidate (the
        read-only dry run can then report what a migrated ledger would
        mark). Raises only on a DB error.
        """
        with self._lock:
            conn = self._get_conn()
            cols = ledger_columns(conn)
            origin_expr = "origin_price" if "origin_price" in cols else "NULL"
            day_expr = "forecast_day" if "forecast_day" in cols else "NULL"
            reason_clause = " AND unscorable_reason IS NULL" if "unscorable_reason" in cols else ""
            rows = conn.execute(
                f"""SELECT id, model_name, horizon_days, forecast_ts, {day_expr}, {origin_expr}
                    FROM forecast_errors
                    WHERE symbol = ?
                      AND actual_price IS NOT NULL{reason_clause}""",  # nosec B608 -- fixed column text only
                (symbol.upper(),),
            ).fetchall()
            naive_rows = conn.execute(
                f"""SELECT forecast_ts, {day_expr}, forecast_price FROM forecast_errors
                   WHERE symbol = ? AND model_name = ? ORDER BY forecast_ts, id""",  # nosec B608
                (symbol.upper(), MODEL_NAIVE),
            ).fetchall() if rows else []
        if not rows:
            return {}
        by_ts, by_day = _naive_origin_maps(naive_rows)
        closes = closes_from_bars(bars) if bars is not None else None
        out: Dict[int, Tuple[str, int, float, str]] = {}
        for row_id, model, h, forecast_ts, forecast_day, origin_col in rows:
            day = forecast_day or _et_day_of_ts_str(str(forecast_ts))
            origin, source = _resolve_origin(origin_col, forecast_ts, day, by_ts, by_day, closes)
            if _origin_is_unscorable(origin):
                out[row_id] = (str(model), int(h), float(origin), str(source))
        return out

    def mark_unscorable(self, row_ids: Iterable[int]) -> int:
        """Mark ALREADY-SCORED rows unscorable (origin price below
        ``MIN_SCORABLE_ORIGIN_PRICE``): sets ``unscorable_reason`` and NULLs
        ``squared_error`` (an unscorable row has no error -- never 0.0).
        ``actual_price`` is kept (it is a real observed close) and the row is
        never deleted. Only rows not yet marked are touched. Returns the
        number of rows changed; 0 on any DB error (never raises)."""
        ids = [int(r) for r in row_ids]
        if not ids:
            return 0
        try:
            with self._write_txn() as conn:
                raw_err = (", squared_error_raw = NULL"
                           if "squared_error_raw" in ledger_columns(conn) else "")
                before = conn.total_changes
                conn.executemany(
                    f"""UPDATE forecast_errors
                       SET unscorable_reason = ?, squared_error = NULL{raw_err}
                       WHERE id = ? AND unscorable_reason IS NULL""",  # nosec B608 -- fixed SQL text only
                    [(UNSCORABLE_ORIGIN_BELOW_MIN, rid) for rid in ids],
                )
                changed = int(conn.total_changes - before)
            return changed
        except Exception as exc:
            self._safe_rollback()
            logger.warning("ForecastTracker.mark_unscorable failed: %s", exc)
            return 0

    def plan_rescore(
        self,
        symbol: str,
        *,
        bars: "Optional[pd.DataFrame | pd.Series]" = None,
        rel_tol: float = RESCORE_REL_TOLERANCE,
    ) -> Dict[str, object]:
        """READ-ONLY: ALREADY-SCORED, scorable rows of ``symbol`` whose stored
        ``actual_price`` disagrees with what today's scoring rule gives them.

        Older ledger rows were scored by rules since fixed: up to 5 days early
        (``forecast_tracker_early_actualization.md``), at whatever price was
        current when a backlog cleared (F5), or against a bar the vendor had
        rescaled for a dividend/split after the forecast
        (:func:`_consistent_due_price`). This recomputes each row the same way
        :meth:`plan_actuals` scores a pending row today: the close of its own
        due date (``ET day + BDay(h)``, NYSE-holiday gaps only), measured in
        the forecast day's price scale.

        Returns ``{"rescore": {row_id: new_price}, "changes": {row_id:
        (model_name, horizon_days, old_price, new_price)}, "rescore_raw":
        {row_id: price}, "unresolved": [row_id], "checked": int,
        "bars_loaded": bool}``. ``rescore_raw`` holds the plain due-date
        share price (:func:`_raw_due_price`) of each resolved row whose stored
        ``actual_price_raw`` is missing or off by more than ``rel_tol``;
        :meth:`apply_raw_rescore` writes it. A row whose due date
        has no stored bar is ``unresolved`` and never touched -- an old actual
        is never replaced by
        a guess (CONSTRAINT #4). A row counts as changed only when
        ``|new / old - 1| > rel_tol``. Unscorable rows are not candidates.
        Raises only on a DB error.
        """
        out: Dict[str, object] = {
            "rescore": {}, "changes": {}, "rescore_raw": {}, "unresolved": [], "checked": 0,
            "bars_loaded": False,
        }
        with self._lock:
            conn = self._get_conn()
            cols = ledger_columns(conn)
            origin_expr = "origin_price" if "origin_price" in cols else "NULL"
            day_expr = "forecast_day" if "forecast_day" in cols else "NULL"
            raw_expr = "actual_price_raw" if "actual_price_raw" in cols else "NULL"
            has_raw = "actual_price_raw" in cols
            reason_clause = " AND unscorable_reason IS NULL" if "unscorable_reason" in cols else ""
            rows = conn.execute(
                f"""SELECT id, model_name, horizon_days, forecast_ts, {day_expr}, {origin_expr},
                           actual_price, {raw_expr}
                    FROM forecast_errors
                    WHERE symbol = ? AND actual_price IS NOT NULL{reason_clause}""",  # nosec B608
                (symbol.upper(),),
            ).fetchall()
            naive_rows = conn.execute(
                f"""SELECT forecast_ts, {day_expr}, forecast_price FROM forecast_errors
                   WHERE symbol = ? AND model_name = ? ORDER BY forecast_ts, id""",  # nosec B608
                (symbol.upper(), MODEL_NAIVE),
            ).fetchall() if rows else []
        if not rows:
            return out
        by_ts, by_day = _naive_origin_maps(naive_rows)
        planned = []
        oldest = None
        old_raw: Dict[int, Optional[float]] = {}
        for row_id, model, h, forecast_ts, forecast_day, origin_col, old, stored_raw in rows:
            old_raw[row_id] = _positive_or_none(stored_raw)
            day = forecast_day or _et_day_of_ts_str(str(forecast_ts))
            due = _due_of_ts_str(str(forecast_ts), int(h))
            if day is None or due is None:
                out["unresolved"].append(row_id)
                continue
            planned.append((row_id, str(model), int(h), forecast_ts, day, origin_col, old, due))
            d = pd.Timestamp(day)
            oldest = d if oldest is None else min(oldest, d)
        out["checked"] = len(rows)
        if not planned:
            return out
        closes = self._load_closes(symbol, oldest - pd.Timedelta(days=ORIGIN_PROXY_MAX_AGE_DAYS), bars)
        out["bars_loaded"] = closes is not None
        if closes is None:
            out["unresolved"].extend(r[0] for r in planned)
            return out
        prices = self._resolve_due_date_prices(symbol, [(r[0], r[7]) for r in planned], closes=closes)
        for row_id, model, h, forecast_ts, day, origin_col, old, due in planned:
            if row_id not in prices:
                out["unresolved"].append(row_id)
                continue
            if has_raw:
                new_raw = _raw_due_price(due, by_day, prices[row_id])
                was = old_raw.get(row_id)
                if new_raw is not None and (was is None or abs(new_raw / was - 1.0) > float(rel_tol)):
                    out["rescore_raw"][row_id] = new_raw
            origin, source = _resolve_origin(origin_col, forecast_ts, day, by_ts, by_day, closes)
            ref = _reference_close(closes, forecast_ts, day)
            new = _consistent_due_price(prices[row_id], origin, source, ref)
            old_f = _positive_or_none(old)
            if old_f is None or abs(new / old_f - 1.0) > float(rel_tol):
                out["rescore"][row_id] = new
                out["changes"][row_id] = (model, h, old_f, new)
        return out

    def apply_rescore(self, rescore: Mapping[int, float]) -> int:
        """Write :meth:`plan_rescore`'s ``rescore`` map: ``actual_price`` and
        the matching ``squared_error`` for each ALREADY-SCORED, scorable row.
        Pending and unscorable rows are never touched, ``forecast_price`` and
        every other column are kept, and nothing is deleted. Returns the
        number of rows changed; 0 on any DB error (never raises)."""
        items = [(float(p), float(p), float(p), int(rid)) for rid, p in rescore.items()
                 if _positive_or_none(p) is not None]
        if not items:
            return 0
        try:
            with self._write_txn() as conn:
                cols = ledger_columns(conn)
                reason_clause = " AND unscorable_reason IS NULL" if "unscorable_reason" in cols else ""
                before = conn.total_changes
                conn.executemany(
                    f"""UPDATE forecast_errors
                       SET actual_price  = ?,
                           squared_error = (? - forecast_price) * (? - forecast_price)
                       WHERE id = ? AND actual_price IS NOT NULL{reason_clause}""",  # nosec B608
                    items,
                )
                return int(conn.total_changes - before)
        except Exception as exc:
            self._safe_rollback()
            logger.warning("ForecastTracker.apply_rescore failed: %s", exc)
            return 0

    def apply_raw_rescore(self, raw: Mapping[int, float]) -> int:
        """Write :meth:`plan_rescore`'s ``rescore_raw`` map into
        ``actual_price_raw`` (the plain due-date share price) of each
        ALREADY-SCORED, scorable row. ``actual_price``, ``squared_error`` and
        every other column are kept; pending and unscorable rows are never
        touched. Returns the number of rows changed; 0 when the ledger has no
        price column or on any DB error (never raises)."""
        prices = [(float(p), int(rid)) for rid, p in raw.items() if _positive_or_none(p) is not None]
        if not prices:
            return 0
        try:
            with self._write_txn() as conn:
                cols = ledger_columns(conn)
                if "actual_price_raw" not in cols:
                    return 0
                reason_clause = " AND unscorable_reason IS NULL" if "unscorable_reason" in cols else ""
                # The price-return error moves with the price it is computed from.
                if "squared_error_raw" in cols:
                    err_set = ",\n                           squared_error_raw = (? - forecast_price) * (? - forecast_price)"
                    items = [(p, p, p, rid) for p, rid in prices]
                else:
                    err_set = ""
                    items = prices
                before = conn.total_changes
                conn.executemany(
                    f"""UPDATE forecast_errors
                       SET actual_price_raw = ?{err_set}
                       WHERE id = ? AND actual_price IS NOT NULL{reason_clause}""",  # nosec B608
                    items,
                )
                return int(conn.total_changes - before)
        except Exception as exc:
            self._safe_rollback()
            logger.warning("ForecastTracker.apply_raw_rescore failed: %s", exc)
            return 0

    def get_skill_weights(
        self,
        symbol: str,
        horizon_days: int,
        window_days: int = 60,
        min_obs: int = 30,
    ) -> Dict[str, float]:
        """Return normalized inverse-MSE weights for ensemble blending.

        Algorithm (graduated degrade -- see ``compute_skill_weights_from_stats``)
        ---------------------------------------------------------------------
        1. Read completed (``actual_price IS NOT NULL``, scored) rows over the
           lookback :func:`effective_lookback_days` -- ``window_days``,
           widened at long horizons so it can hold ``min_obs``
           non-overlapping outcomes at all.
        2. Collapse to the LAST row per (model, US/Eastern day), as the F1/F3
           measurement paths do, so pre-F1 hourly duplicates count once.
        3. Per model: ``mse`` = mean squared error over those daily rows, and
           ``n`` = :func:`count_non_overlapping_outcomes` -- the number of
           INDEPENDENT h-day outcomes. Daily rows of an h-day forecast
           overlap (consecutive outcomes share h-1 of h days), so a raw row
           count overstates the evidence about h-fold (2026-11-19 review,
           finding 12).
        4. **Full cold-start**: if NO model has ``n >= min_obs``, return equal
           weights for all models seen in the lookback (symmetric treatment,
           unchanged from prior behavior).
        5. **Graduated degrade**: if ANY model is mature (``n >= min_obs``),
           compute inverse-MSE weights over the MATURE SUBSET ONLY, normalized
           to sum to 1.0 -- an immature model is simply absent from the
           returned dict rather than dragging every mature model back to
           uniform weighting.

        Returns an empty dict ``{}`` when no completed rows exist in the window.
        Callers interpret ``{}`` as "use equal weights" or "fall back to hardcoded
        blending" — never fabricate skill from missing data. Unscorable rows
        (origin price below ``MIN_SCORABLE_ORIGIN_PRICE``) are deliberately
        KEPT here, with their squared error recomputed from the stored
        prices, so the published blend is unchanged by the unscorable rule;
        only the reporting aggregates exclude them.

        Parameters
        ----------
        symbol : str
            Ticker symbol.
        horizon_days : int
            Forecast horizon to query (trading days).
        window_days : int
            Minimum rolling lookback in calendar days (default 60); widened
            per horizon by :func:`effective_lookback_days`.
        min_obs : int
            Minimum NON-OVERLAPPING completed outcomes per model before skill
            weighting activates (default 30).

        Returns
        -------
        dict[str, float]
            ``{model_name: normalized_weight}``.  Empty when no history.
        """
        sym = str(symbol).upper()
        return self.get_skill_weights_many(
            [sym], horizon_days, window_days=window_days, min_obs=min_obs,
        ).get(sym, {})

    # Backlog C1: the SQL takes a list of symbols, so ForecastingStep's
    # prefetch reads every symbol in one query per horizon
    # (get_skill_weights_many); get_skill_weights is the same query for one
    # symbol, and both compute from the rows with the same function.
    _BULK_SYMBOL_CHUNK = 200  # well under SQLite's bound-variable limit

    def _bulk_rows(self, symbols: Sequence[str], query, log_failure) -> Tuple[list, set]:
        """Run ``query(chunk)`` (returns rows, may raise) for each chunk of
        ``symbols``. A failed multi-symbol chunk is re-read one symbol at a
        time, so one transient failure ('database is locked') costs only the
        symbols whose OWN read fails, never the whole chunk; a one-symbol
        chunk is not re-run (the single-symbol reads keep one query).
        Returns ``(rows, failed_symbols)``; ``log_failure(symbol, exc)`` is
        called once per failed symbol. Never raises."""
        rows: list = []
        failed: set = set()
        for i in range(0, len(symbols), self._BULK_SYMBOL_CHUNK):
            chunk = list(symbols[i:i + self._BULK_SYMBOL_CHUNK])
            try:
                rows.extend(query(chunk))
                continue
            except Exception as exc:
                if len(set(chunk)) <= 1:
                    for s_ in set(chunk):
                        log_failure(s_, exc)
                        failed.add(s_)
                    continue
                logger.warning("ForecastTracker: a %d-symbol ledger read failed (%s); "
                               "re-reading it symbol by symbol", len(chunk), exc)
            for s_ in dict.fromkeys(chunk):
                try:
                    rows.extend(query([s_]))
                except Exception as exc:
                    log_failure(s_, exc)
                    failed.add(s_)
        return rows, failed

    def _skill_rows(self, symbols: Sequence[str], horizon_days: int, window_days: int,
                    min_obs: int, now: Optional[datetime] = None) -> Tuple[list, set]:
        """Skill-weight rows for ``symbols`` and the set of symbols whose read
        failed (see :meth:`_bulk_rows`)."""
        lookback = effective_lookback_days(window_days, horizon_days, min_obs)
        now = now or datetime.now(timezone.utc)
        # forecast_ts is stored as UTC ISO text: compare in UTC (naive = UTC).
        now = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
        since_iso = (now - timedelta(days=lookback)).isoformat()
        syms = [str(x).upper() for x in symbols]

        def _query(chunk: list) -> list:
            ph = ",".join("?" for _ in chunk)
            with self._lock:
                conn = self._get_conn()
                # Published-value invariance (2026-11 review): this read feeds
                # the live blend, so unscorable (sub-$1-origin) rows are NOT
                # excluded here -- per-symbol weights compare models on one
                # symbol's own price scale, and excluding them would only
                # switch sub-$1 symbols to cold-start weights. An unscorable
                # row has squared_error NULL; its squared error is recomputed
                # from the kept prices with the exact expression
                # update_actuals stores, so the weights are unchanged.
                keep_unscorable = (
                    " OR unscorable_reason IS NOT NULL"
                    if "unscorable_reason" in ledger_columns(conn) else ""
                )
                return conn.execute(
                    f"""SELECT id, symbol, model_name, forecast_ts, forecast_day,
                              COALESCE(squared_error,
                                       (actual_price - forecast_price) * (actual_price - forecast_price))
                       FROM forecast_errors
                       WHERE symbol        IN ({ph})
                         AND horizon_days  = ?
                         AND actual_price  IS NOT NULL
                         AND (squared_error IS NOT NULL{keep_unscorable})
                         AND forecast_ts   >= ?""",  # nosec B608 -- fixed SQL text and "?" only
                    (*chunk, horizon_days, since_iso),
                ).fetchall()

        def _log(s_: str, exc: Exception) -> None:
            logger.warning("ForecastTracker.get_skill_weights(%s, h=%d) failed: %s",
                           s_, horizon_days, exc)

        return self._bulk_rows(syms, _query, _log)

    @staticmethod
    def _skill_weights_from_rows(symbol: str, rows: list, horizon_days: int,
                                 min_obs: int) -> Dict[str, float]:
        sym = str(symbol).upper()
        rows = [r for r in rows if r[1] == sym]
        if not rows:
            return {}
        df = pd.DataFrame(
            rows,
            columns=["id", "symbol", "model_name", "forecast_ts", "forecast_day",
                     "squared_error"],
        )
        model_stats = skill_model_stats_from_rows(df, horizon_days).get(sym, {})
        if not model_stats:
            return {}
        return compute_skill_weights_from_stats(model_stats, min_obs)

    def get_skill_weights_many(self, symbols: Sequence[str], horizon_days: int,
                               window_days: int = 60, min_obs: int = 30,
                               as_of: Optional[datetime] = None,
                               ) -> Dict[str, Dict[str, float]]:
        """:meth:`get_skill_weights` for many symbols, from ONE query per
        chunk of symbols (backlog C1). ``{SYMBOL: weights}``. A failed chunk
        query is re-read symbol by symbol (:meth:`_bulk_rows`), so only a
        symbol whose own read fails gets ``{}``, as the single read returns.
        ``as_of`` anchors the lookback window (default: the wall clock, as
        :meth:`get_skill_weights`). Never raises."""
        syms = [str(x).upper() for x in symbols]
        try:
            rows, failed = self._skill_rows(syms, horizon_days, window_days, min_obs, now=as_of)
        except Exception as exc:
            logger.warning("ForecastTracker.get_skill_weights_many(h=%d) failed: %s", horizon_days, exc)
            return {s: {} for s in syms}
        by_sym: Dict[str, list] = {}
        for r in rows:
            by_sym.setdefault(r[1], []).append(r)
        # One collapsed frame and one day parse for every symbol (the per-
        # symbol path rebuilt and re-parsed it per symbol); a symbol's stats
        # are the same rows' stats either way. Any failure here falls back
        # to the per-symbol reads below.
        bulk_stats: Optional[Dict[str, Dict[str, tuple]]] = None
        if rows:
            try:
                bulk_stats = skill_model_stats_from_rows(
                    pd.DataFrame(
                        rows,
                        columns=["id", "symbol", "model_name", "forecast_ts",
                                 "forecast_day", "squared_error"],
                    ),
                    horizon_days,
                )
            except Exception as exc:
                logger.warning("ForecastTracker.get_skill_weights_many(h=%d) bulk stats failed "
                               "(%s); using per-symbol stats", horizon_days, exc)
                bulk_stats = None
        out: Dict[str, Dict[str, float]] = {}
        for s_ in syms:
            if s_ in failed:
                out[s_] = {}
                continue
            try:
                if bulk_stats is not None:
                    model_stats = bulk_stats.get(s_, {})
                    out[s_] = compute_skill_weights_from_stats(model_stats, min_obs) if model_stats else {}
                    continue
                out[s_] = self._skill_weights_from_rows(s_, by_sym.get(s_, []), horizon_days, min_obs)
            except Exception as exc:
                logger.warning("ForecastTracker.get_skill_weights(%s, h=%d) failed: %s",
                               s_, horizon_days, exc)
                out[s_] = {}
        return out

    def get_error_by_model(
        self,
        symbol: str,
        horizon_days: int,
        window_days: int = 60,
    ) -> "list[Dict[str, object]]":
        """Per-model RMSE and mean absolute error over completed forecasts.

        Unlike ``get_skill_weights`` (which returns a normalized ensemble
        weight), this returns the raw error magnitudes themselves — for
        displaying "how far off was each model, in price terms" rather than
        "how much should each model count." No schema change was needed:
        ``forecast_price``/``actual_price`` are both already stored per row,
        so MAE is computed the same way RMSE always has been (from
        ``squared_error``), just with ``AVG(ABS(...))`` alongside it.

        Same completed-rows-in-``window_days`` query shape as
        ``get_skill_weights`` (unscorable sub-$1-origin rows excluded the same
        way), but with no cold-start/min_obs behavior — a
        raw error figure is meaningful even from a single observation
        (unlike an ensemble weight, which cold-starts to avoid overfitting a
        blend to noise).

        Parameters
        ----------
        symbol : str
            Ticker symbol.
        horizon_days : int
            Forecast horizon to query.
        window_days : int
            Rolling window size in calendar days (default 60).

        Returns
        -------
        list[dict]
            ``[{"model_name": str, "n": int, "rmse": float | None,
            "mae": float | None, "n_price_return": int,
            "rmse_price_return": float | None,
            "mae_price_return": float | None}, ...]``. ``rmse``/``mae`` are
            scored on the total-return outcome (``actual_price``); the
            ``*_price_return`` fields on the plain share price
            (``actual_price_raw`` / ``squared_error_raw``) over the rows that
            carry it (``n_price_return``), ``None`` when none do -- never
            filled from the total-return figures. Sorted by ``rmse`` ascending (most
            accurate model first; a model with no finite rmse sorts last).
            Empty list when no completed rows exist in the window, or on any
            DB error (dead-letter resilient — CONSTRAINT #6, never raises).
        """
        try:
            since_iso = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
            with self._lock:
                conn = self._get_conn()
                cols = ledger_columns(conn)
                scorable = scorable_rows_sql(cols)
                if "actual_price_raw" in cols and "squared_error_raw" in cols:
                    raw_sel = """COUNT(actual_price_raw)                        AS n_raw,
                              AVG(CASE WHEN actual_price_raw IS NOT NULL
                                       THEN squared_error_raw END)           AS mse_raw,
                              AVG(ABS(actual_price_raw - forecast_price))    AS mae_raw"""
                else:
                    raw_sel = "0 AS n_raw, NULL AS mse_raw, NULL AS mae_raw"
                cursor = conn.execute(
                    f"""SELECT model_name,
                              COUNT(*)                                    AS n,
                              AVG(squared_error)                          AS mse,
                              AVG(ABS(actual_price - forecast_price))     AS mae,
                              {raw_sel}
                       FROM forecast_errors
                       WHERE symbol        = ?
                         AND horizon_days  = ?
                         AND actual_price  IS NOT NULL
                         AND forecast_ts   >= ?{scorable}
                       GROUP BY model_name""",  # nosec B608 -- fixed SQL text only
                    (symbol.upper(), horizon_days, since_iso),
                )
                rows = cursor.fetchall()

            results = []
            for model_name, n, mse, mae, n_raw, mse_raw, mae_raw in rows:
                rmse = math.sqrt(mse) if mse is not None and mse >= 0 else None
                rmse_raw = math.sqrt(mse_raw) if mse_raw is not None and mse_raw >= 0 else None
                results.append(
                    {
                        "model_name": model_name,
                        "n": int(n),
                        "rmse": rmse,
                        "mae": float(mae) if mae is not None else None,
                        "n_price_return": int(n_raw or 0),
                        "rmse_price_return": rmse_raw,
                        "mae_price_return": float(mae_raw) if mae_raw is not None else None,
                    }
                )
            # float("inf") sort key (not a (None, real) tuple) so two None-rmse
            # rows never compare None < None, which raises TypeError in Python 3.
            results.sort(key=lambda r: r["rmse"] if r["rmse"] is not None else float("inf"))
            return results

        except Exception as exc:
            logger.warning(
                "ForecastTracker.get_error_by_model(%s, h=%d) failed: %s", symbol, horizon_days, exc
            )
            return []

    def get_covered_symbols(
        self,
        horizon_days: Optional[int] = None,
        window_days: Optional[int] = 7,
    ) -> "list[str]":
        """Return symbols with at least one RECENT forecast recorded.

        "Recent" means ``forecast_ts >= now - window_days`` (default 7
        calendar days) rather than an all-time distinct scan over
        ``forecast_errors``: a symbol forecast once and never again (e.g.
        dropped from the universe months ago) must not read as "covered"
        forever — that would misrepresent the TRUE ACTIVE forecast universe
        to callers such as ``data.portfolio_sync.build_sync_report`` (which
        uses this to set ``SymbolStatus.forecast_available``). 7 days
        tolerates a missed daily cycle / weekend / holiday without
        indefinitely retaining a symbol nothing has forecast in a long time.
        Pass ``window_days=None`` to disable the recency filter and fall back
        to an all-time distinct scan (mainly useful for tests/debugging).

        Never raises (CONSTRAINT #6): any DB error degrades to ``[]``,
        matching every other read method on this class.

        Parameters
        ----------
        horizon_days : int, optional
            Restrict to forecasts recorded at this horizon (e.g. 30).
            ``None`` (default) considers every horizon.
        window_days : int, optional
            Only count a symbol as covered if it has a forecast whose
            ``forecast_ts`` falls within the last ``window_days`` calendar
            days (default 7). ``None`` disables the recency filter entirely.

        Returns
        -------
        list[str]
            Distinct, uppercased ticker symbols. Empty on any DB error or
            when nothing qualifies.
        """
        try:
            clauses = []
            params: list = []
            if horizon_days is not None:
                clauses.append("horizon_days = ?")
                params.append(horizon_days)
            if window_days is not None:
                since_iso = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
                clauses.append("forecast_ts >= ?")
                params.append(since_iso)

            query = "SELECT DISTINCT symbol FROM forecast_errors"
            if clauses:
                query += " WHERE " + " AND ".join(clauses)

            with self._lock:
                conn = self._get_conn()
                cur = conn.execute(query, tuple(params))
                rows = cur.fetchall()
            return [row[0] for row in rows]
        except Exception as exc:
            logger.warning(
                "ForecastTracker.get_covered_symbols(h=%s, window=%s) failed: %s",
                horizon_days, window_days, exc,
            )
            return []

    def pending_count(self, symbol: str, horizon_days: int) -> int:
        """Return the number of un-actualized forecast rows for a symbol+horizon.

        Useful for monitoring how many forecasts are awaiting ground-truth prices.
        Returns 0 on any DB error.
        """
        try:
            with self._lock:
                conn = self._get_conn()
                scorable = scorable_rows_sql(ledger_columns(conn))
                cursor = conn.execute(
                    f"""SELECT COUNT(*) FROM forecast_errors
                       WHERE symbol       = ?
                         AND horizon_days = ?
                         AND actual_price IS NULL{scorable}""",  # nosec B608 -- fixed SQL text only
                    (symbol.upper(), horizon_days),
                )
                row = cursor.fetchone()
                return int(row[0]) if row else 0
        except Exception as exc:
            logger.warning("ForecastTracker.pending_count(%s, h=%d) failed: %s", symbol, horizon_days, exc)
            return 0

    def completed_count(self, symbol: str, horizon_days: int, window_days: int = 60) -> int:
        """Return the number of actualized rows in the rolling window.

        Used by callers to decide whether cold-start equal weighting applies.
        Returns 0 on any DB error.
        """
        try:
            since_iso = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
            with self._lock:
                conn = self._get_conn()
                scorable = scorable_rows_sql(ledger_columns(conn))
                cursor = conn.execute(
                    f"""SELECT COUNT(*) FROM forecast_errors
                       WHERE symbol       = ?
                         AND horizon_days = ?
                         AND actual_price IS NOT NULL
                         AND forecast_ts  >= ?{scorable}""",  # nosec B608 -- fixed SQL text only
                    (symbol.upper(), horizon_days, since_iso),
                )
                row = cursor.fetchone()
                return int(row[0]) if row else 0
        except Exception as exc:
            logger.warning("ForecastTracker.completed_count(%s) failed: %s", symbol, exc)
            return 0

    def get_forecast_reliability_curve(
        self,
        symbol: Optional[str] = None,
        horizon_days: Optional[int] = None,
        n_bins: int = 10,
        min_per_bin: int = 3,
    ) -> "pd.DataFrame":
        """Reliability/calibration curve for forecast accuracy.

        Bins COMPLETED forecast_errors rows (``actual_price IS NOT NULL``) by
        the realized percent error ``(actual_price - forecast_price) /
        actual_price`` into ``n_bins`` fixed-width buckets spanning a stable
        ``[-0.5, 0.5]`` range, grouped by ``(model_name, horizon_days)`` --
        producing a per-model/per-horizon calibration diagnostic showing
        systematic over-/under-prediction bias.

        Distinct from ``evaluation_engine.py``'s ``calibration_curve()``
        (conviction-vs-win-rate from closed trades, not forecast accuracy --
        a different data source and a different question entirely).

        Args:
            symbol: Optional ticker filter (case-insensitive). ``None`` means
                all symbols.
            horizon_days: Optional horizon filter. ``None`` means all horizons.
            n_bins: Number of equal-width buckets spanning [-0.5, 0.5].
            min_per_bin: Bins with fewer than this many rows get
                ``mean_pct_error=NaN`` (insufficient sample, never fabricated
                -- CONSTRAINT #4).

        Returns:
            DataFrame with columns ``model_name``, ``horizon_days``,
            ``bin_low``, ``bin_high``, ``bin_center``, ``mean_pct_error``,
            ``count``. Empty DataFrame with the correct schema (zero rows)
            when no completed rows match the filter, or on any DB error
            (dead-letter resilient -- CONSTRAINT #6, never raises).
        """
        columns = ["model_name", "horizon_days", "bin_low", "bin_high", "bin_center", "mean_pct_error", "count"]
        empty_df = pd.DataFrame(columns=columns)

        try:
            query = """
                SELECT model_name, horizon_days, forecast_price, actual_price
                FROM forecast_errors
                WHERE actual_price IS NOT NULL
            """
            params: list = []
            if symbol is not None:
                query += " AND symbol = ?"
                params.append(symbol.upper())
            if horizon_days is not None:
                query += " AND horizon_days = ?"
                params.append(horizon_days)

            with self._lock:
                conn = self._get_conn()
                query += scorable_rows_sql(ledger_columns(conn))
                rows = conn.execute(query, params).fetchall()

            if not rows:
                return empty_df

            df = pd.DataFrame(rows, columns=["model_name", "horizon_days", "forecast_price", "actual_price"])
            df = df[df["actual_price"] != 0]
            if df.empty:
                return empty_df

            df["pct_error"] = (df["actual_price"] - df["forecast_price"]) / df["actual_price"]

            bins = [-0.5 + i * (1.0 / n_bins) for i in range(n_bins + 1)]
            df["_bin"] = pd.cut(df["pct_error"], bins=bins, include_lowest=True)

            records = []
            for (model_name, h_days), group in df.groupby(["model_name", "horizon_days"]):
                for interval in sorted(group["_bin"].dropna().unique()):
                    bucket = group[group["_bin"] == interval]
                    count = len(bucket)
                    bin_low = float(interval.left)
                    bin_high = float(interval.right)
                    bin_center = (bin_low + bin_high) / 2.0
                    mean_pct_error = (
                        float(bucket["pct_error"].mean()) if count >= min_per_bin else float("nan")
                    )
                    records.append({
                        "model_name": model_name,
                        "horizon_days": int(h_days),
                        "bin_low": bin_low,
                        "bin_high": bin_high,
                        "bin_center": bin_center,
                        "mean_pct_error": mean_pct_error,
                        "count": count,
                    })

            if not records:
                return empty_df

            result = pd.DataFrame(records)
            result["count"] = result["count"].astype(int)
            result["horizon_days"] = result["horizon_days"].astype(int)
            return result

        except Exception as exc:
            logger.warning(
                "ForecastTracker.get_forecast_reliability_curve(symbol=%s, horizon=%s) failed: %s",
                symbol, horizon_days, exc,
            )
            return empty_df

    def coverage_report(
        self,
        symbol: str,
        horizon_days: int,
        window_days: int = 60,
        min_obs: int = 5,
        model_name: str = MODEL_MONTE_CARLO,
        nominal_coverage: float = MC_NOMINAL_COVERAGE,
        convention: Optional[str] = None,
    ) -> Dict[str, object]:
        """Empirical coverage of a model's published prediction interval.

        ``convention`` (2026-11-25): ``None`` (default, unchanged) checks the
        band against :func:`band_actual_sql` (the price, falling back to
        ``actual_price`` on rows scored before the price column existed).
        ``"price_return"`` / ``"total_return"`` check it against exactly one
        outcome (:func:`convention_actual_sql`), with rows lacking that
        outcome left out -- never filled from the other convention.

        Compares the fraction of realized prices (the plain share price
        ``actual_price_raw``, else ``actual_price``: :func:`band_actual_sql`)
        falling within ``[forecast_lower, forecast_upper]`` against ``nominal_coverage``
        (0.90 for ``monte_carlo`` -- run_monte_carlo's own 5th/95th simulated
        -path percentile contract; the same 0.90 holds for the
        ``monte_carlo_t`` shadow). Only rows that carry BOTH bounds are
        counted -- every model besides ``monte_carlo`` / ``monte_carlo_t`` is a point forecast
        with no published interval and is silently excluded rather than
        treated as "0% covered" (that would conflate "no interval published"
        with "the interval missed").

        This is the "no coverage check ever existed" gap named by the
        forecast-math audit's WP6 (see
        ``docs/known_issues/forecast_ito_double_correction_and_horizon_units.md``).

        Parameters
        ----------
        symbol : str
            Ticker symbol.
        horizon_days : int
            Forecast horizon to query.
        window_days : int
            Rolling window size in calendar days (default 60).
        min_obs : int
            Minimum bounded, completed rows before reporting a real
            coverage figure (default 5) -- below this, ``empirical_coverage``
            is ``None`` rather than a noisy fraction from a handful of rows
            (CONSTRAINT #4: never fabricate a measurement from insufficient
            data).
        model_name : str
            Which model's rows to score (default ``monte_carlo``, the
            published band; ``monte_carlo_t`` scores the Student-t shadow's
            band, the only other model that records bounds).
        nominal_coverage : float
            The interval's advertised coverage (default 0.90).

        Returns
        -------
        dict
            ``{"symbol", "horizon_days", "model_name", "n", "empirical_coverage",
            "nominal_coverage", "reason"}``. ``empirical_coverage`` is
            ``None`` (never fabricated) when ``n < min_obs``; ``reason``
            names why in that case, else ``None``. Never raises
            (CONSTRAINT #6) -- a DB error degrades to the same
            insufficient-history shape with ``reason="error"``.
        """
        result: Dict[str, object] = {
            "symbol": symbol.upper(),
            "horizon_days": horizon_days,
            "model_name": model_name,
            "n": 0,
            "empirical_coverage": None,
            "nominal_coverage": nominal_coverage,
            "reason": None,
        }
        if convention is not None:
            result["convention"] = convention
        try:
            since_iso = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
            with self._lock:
                conn = self._get_conn()
                cols = ledger_columns(conn)
                scorable = scorable_rows_sql(cols)
                if convention is None:
                    outcome = band_actual_sql(cols)
                    outcome_filter = ""
                else:
                    outcome = convention_actual_sql(convention, cols)
                    if outcome is None:
                        result["reason"] = NO_PRICE_RETURN_COLUMN
                        return result
                    outcome_filter = f"\n                         AND {outcome} IS NOT NULL"
                rows = conn.execute(
                    f"""SELECT {outcome}, forecast_lower, forecast_upper
                       FROM forecast_errors
                       WHERE symbol        = ?
                         AND horizon_days  = ?
                         AND model_name    = ?
                         AND actual_price  IS NOT NULL{outcome_filter}
                         AND forecast_lower IS NOT NULL
                         AND forecast_upper IS NOT NULL
                         AND forecast_ts   >= ?{scorable}""",  # nosec B608 -- fixed SQL text only
                    (symbol.upper(), horizon_days, model_name, since_iso),
                ).fetchall()

            n = len(rows)
            result["n"] = n
            if n < min_obs:
                result["reason"] = f"insufficient_history (n={n} < min_obs={min_obs})"
                return result

            # nominal_coverage -> alpha only to feed the shared formula's
            # interval-score half, which this method doesn't report --
            # coverage_report only ever wants the empirical-coverage output.
            coverage, _ = compute_coverage_and_interval_score(rows, alpha=max(1e-9, 1.0 - nominal_coverage))
            result["empirical_coverage"] = coverage
            return result

        except Exception as exc:
            logger.warning(
                "ForecastTracker.coverage_report(%s, h=%d) failed: %s", symbol, horizon_days, exc
            )
            result["reason"] = "error"
            return result

    def mc_band_calibration(
        self,
        symbol: str,
        horizons: Sequence[int],
        as_of: datetime,
        window_days: int = MC_BAND_CALIBRATION_WINDOW_DAYS,
        min_rows: int = MC_BAND_CALIBRATION_MIN_ROWS,
        min_independent: int = MC_BAND_CALIBRATION_MIN_INDEPENDENT,
        max_scale: float = MC_BAND_CALIBRATION_MAX_SCALE,
        nominal_coverage: float = MC_NOMINAL_COVERAGE,
    ) -> Dict[str, object]:
        """Per-horizon widening factor for ONE symbol's Monte Carlo band,
        from how its past bands actually did (see :func:`compute_band_scale`
        and the ``MC_BAND_CALIBRATION_*`` constants).

        Reads matured ``monte_carlo`` rows that carry both bounds and an
        F1 ``forecast_day`` (pre-F1 rows are hourly duplicates and are left
        out), are scorable (:func:`scorable_rows_sql`) and were made in
        ``[as_of - window_days, as_of]``. **No lookahead**, the same cutoff
        as :meth:`naive_gate_stats`: a row counts only if its due date
        ``forecast_day + BDay(h)`` is strictly before ``as_of``'s US/Eastern
        trading day, so an outcome that was not final when the forecast was
        made can never move it.

        A horizon gets a factor only with at least ``min_rows`` such rows
        AND at least ``min_independent`` non-overlapping outcomes among them
        (:func:`count_non_overlapping_outcomes`: daily rows of an h-day
        forecast share h-1 days, so 40 rows of h=30 are barely 2 market
        moves). Otherwise its ``scale`` is ``1.0`` -- the model's own band,
        unchanged -- with ``reason`` saying why.

        Returns ``{"by_horizon": {h: {"scale", "n", "n_eff", "reason"}},
        "reason": None | str}``. On any failure every horizon is ``1.0`` and
        ``reason == "error"``. Never raises (CONSTRAINT #6).
        """
        sym = str(symbol).upper()
        return self.mc_band_calibration_many(
            {sym: horizons}, as_of, window_days=window_days, min_rows=min_rows,
            min_independent=min_independent, max_scale=max_scale,
            nominal_coverage=nominal_coverage,
        )[sym]

    def mc_band_calibration_many(
        self,
        horizons_by_symbol: Mapping[str, Sequence[int]],
        as_of: datetime,
        window_days: int = MC_BAND_CALIBRATION_WINDOW_DAYS,
        min_rows: int = MC_BAND_CALIBRATION_MIN_ROWS,
        min_independent: int = MC_BAND_CALIBRATION_MIN_INDEPENDENT,
        max_scale: float = MC_BAND_CALIBRATION_MAX_SCALE,
        nominal_coverage: float = MC_NOMINAL_COVERAGE,
    ) -> Dict[str, Dict[str, object]]:
        """:meth:`mc_band_calibration` for many symbols (each with its own
        horizons), from ONE query per chunk of symbols over the union of the
        horizons (backlog C1); each symbol keeps only its own horizons' rows,
        so the result equals the single-symbol read (which is this with one
        symbol). ``{SYMBOL: result}``. A failed chunk query is re-read symbol
        by symbol (:meth:`_bulk_rows`), so only a symbol whose own read (or
        computation) fails gets ``reason == "error"``. Never raises."""
        hz_by: Dict[str, list] = {
            str(k).upper(): [int(h) for h in v] for k, v in horizons_by_symbol.items()
        }
        syms = list(hz_by)

        def _blank(reason: Optional[str]) -> Dict[str, object]:
            return {"scale": 1.0, "n": 0, "n_eff": 0, "reason": reason}

        def _fresh(s_: str, reason: Optional[str], per_h: Optional[str] = "no rows") -> Dict[str, object]:
            return {"by_horizon": {h: _blank(per_h) for h in hz_by[s_]}, "reason": reason}

        try:
            as_of_ts = pd.Timestamp(as_of)
            if as_of_ts.tzinfo is None:
                as_of_ts = as_of_ts.tz_localize("UTC")
            as_of_day = eastern_trading_day(as_of_ts)
            if as_of_day is None:
                return {s_: _fresh(s_, "no as_of day") for s_ in syms}
            all_h = sorted({h for hs in hz_by.values() for h in hs})
            # Each horizon has its own lookback (a long horizon needs a wider
            # window to ever calibrate); one query from the widest, then a
            # per-horizon filter on forecast_ts below.
            since_by_h: Dict[int, str] = {
                h: (as_of_ts - pd.Timedelta(days=band_calibration_lookback_days(
                    window_days, h, min_rows, min_independent))).isoformat()
                for h in all_h
            }
            since_iso = min(since_by_h.values()) if since_by_h else as_of_ts.isoformat()
            rows: list = []
            failed: set = set()
            queried = [s_ for s_ in syms if hz_by[s_]]
            if all_h:
                placeholders = ",".join("?" for _ in all_h)

                def _query(chunk: list) -> list:
                    sph = ",".join("?" for _ in chunk)
                    with self._lock:
                        conn = self._get_conn()
                        cols = ledger_columns(conn)
                        scorable = scorable_rows_sql(cols)
                        # A read-only reader on an older ledger has no band_scale
                        # column: every row there is a raw band (NULL -> 1.0).
                        scale_col = "band_scale" if "band_scale" in cols else "NULL"
                        # The band forecasts the PRICE: check it against the price
                        # score, not the total-return actual (band_actual_sql).
                        outcome = band_actual_sql(cols)
                        return conn.execute(
                            f"""SELECT symbol, horizon_days, forecast_day, {outcome},
                                       forecast_lower, forecast_upper, {scale_col}, forecast_ts
                                FROM forecast_errors
                                WHERE symbol         IN ({sph})
                                  AND model_name     = ?
                                  AND actual_price   IS NOT NULL
                                  AND forecast_lower IS NOT NULL
                                  AND forecast_upper IS NOT NULL
                                  AND forecast_day   IS NOT NULL
                                  AND forecast_ts    >= ?
                                  AND forecast_ts    <= ?
                                  AND horizon_days IN ({placeholders}){scorable}""",  # nosec B608 -- fixed SQL text and "?" only
                            [*chunk, MODEL_MONTE_CARLO, since_iso, as_of_ts.isoformat(), *all_h],
                        ).fetchall()

                def _log(s_: str, exc: Exception) -> None:
                    logger.warning("ForecastTracker.mc_band_calibration(%s) failed: %s", s_, exc)

                # A failed chunk is re-read symbol by symbol: only a symbol
                # whose own read fails gets the error shape.
                rows, failed = self._bulk_rows(queried, _query, _log)
        except Exception as exc:
            out_err: Dict[str, Dict[str, object]] = {}
            for s_ in syms:
                logger.warning("ForecastTracker.mc_band_calibration(%s) failed: %s", s_, exc)
                out_err[s_] = _fresh(s_, "error", "error")
            return out_err

        by_sym: Dict[str, list] = {}
        for r in rows:
            by_sym.setdefault(r[0], []).append(r[1:])
        cutoff = pd.Timestamp(as_of_day)
        # ``day + BDay(h) < cutoff`` per DISTINCT (day, h), not per row: the
        # ledger repeats ~10^2 distinct days over 10^5 rows. ``None`` marks a
        # day text ``pd.Timestamp`` rejects (the row is skipped, as before).
        matured_by_day_h: Dict[Tuple[object, int], Optional[bool]] = {}

        def _is_matured(day, h: int) -> Optional[bool]:
            key = (day, h)
            try:
                return matured_by_day_h[key]
            except KeyError:
                pass
            try:
                flag: Optional[bool] = bool(pd.Timestamp(day) + pd.offsets.BDay(h) < cutoff)
            except (TypeError, ValueError):
                flag = None
            matured_by_day_h[key] = flag
            return flag

        # One calendar parse for the counts below (None: non-ISO day text, the
        # per-call parse stays).
        try:
            day_cal = _build_day_calendar({r[1] for rs in by_sym.values() for r in rs})
        except Exception:
            day_cal = None
        out: Dict[str, Dict[str, object]] = {}
        for s_ in syms:
            horizons = hz_by[s_]
            if not horizons:
                out[s_] = _fresh(s_, "no as_of day")
                continue
            if s_ in failed:
                out[s_] = _fresh(s_, "error", "error")
                continue
            result = _fresh(s_, None)
            try:
                srows = by_sym.get(s_, [])
                by_h = result["by_horizon"]
                rows_by_hz: Dict[int, list] = {}
                for r in srows:
                    rows_by_hz.setdefault(int(r[0]), []).append(r)
                for h in horizons:
                    matured = []
                    days = []
                    since_h = since_by_h.get(h)
                    for hz, day, actual, lo, hi, scale, fts in rows_by_hz.get(h, ()):
                        # Same string comparison the SQL used for the window.
                        if since_h is not None and not (str(fts) >= since_h):
                            continue
                        if _is_matured(day, h) is not True:
                            continue
                        matured.append((actual, lo, hi, scale))
                        days.append(day)
                    n = len(matured)
                    if not days:
                        n_eff = 0
                    elif day_cal is not None:
                        n_eff = _count_non_overlapping_codes(day_cal.codes(days), day_cal, h)
                    else:
                        n_eff = count_non_overlapping_outcomes(days, h)
                    if n < int(min_rows) or n_eff < int(min_independent):
                        by_h[h] = {"scale": 1.0, "n": n, "n_eff": n_eff,
                                   "reason": f"insufficient_history (n={n}, n_eff={n_eff})"}
                        continue
                    scale, used = compute_band_scale(matured, nominal_coverage, max_scale)
                    if scale is None or used < int(min_rows):
                        by_h[h] = {"scale": 1.0, "n": used, "n_eff": n_eff,
                                   "reason": f"insufficient_usable_rows (n={used})"}
                        continue
                    by_h[h] = {"scale": float(scale), "n": used, "n_eff": n_eff, "reason": None}
                out[s_] = result
            except Exception as exc:
                logger.warning("ForecastTracker.mc_band_calibration(%s) failed: %s", s_, exc)
                out[s_] = _fresh(s_, "error", "error")
        return out

    def interval_score_stats(
        self,
        symbol: str,
        horizon_days: int,
        window_days: int = 60,
        min_obs: int = 5,
        model_name: str = MODEL_MONTE_CARLO,
        alpha: float = MC_INTERVAL_ALPHA,
    ) -> Dict[str, object]:
        """Mean Gneiting & Raftery (2007) interval score for a model's
        published ``(1 - alpha)`` prediction interval.

        A genuine proper scoring rule for interval forecasts, computed
        directly from the stored ``[forecast_lower, forecast_upper]`` bounds
        and the realized ``actual_price`` -- rewards a narrow interval that
        still contains the outcome and penalizes both a miss and needless
        width::

            IS_alpha(l, u, y) = (u - l)
                                + (2/alpha) * (l - y) * 1{y < l}
                                + (2/alpha) * (y - u) * 1{y > u}

        Lower is better. This is deliberately NOT called "CRPS": a full CRPS
        needs the entire predictive distribution (every simulated Monte
        Carlo path), not just two published quantiles, and persisting every
        simulation path per forecast per cycle would multiply this table's
        row count by ``settings``'s simulation count for no genuinely new
        information this interval score doesn't already capture at the
        published-quantile level. See the WP6 measurement-layer notes in
        ``docs/known_issues/forecast_ito_double_correction_and_horizon_units.md``.

        Returns
        -------
        dict
            ``{"symbol", "horizon_days", "model_name", "n", "mean_interval_score",
            "alpha", "reason"}``. ``mean_interval_score`` is ``None`` (never
            fabricated) when ``n < min_obs``, matching ``coverage_report``'s
            contract. Never raises (CONSTRAINT #6).
        """
        result: Dict[str, object] = {
            "symbol": symbol.upper(),
            "horizon_days": horizon_days,
            "model_name": model_name,
            "n": 0,
            "mean_interval_score": None,
            "alpha": alpha,
            "reason": None,
        }
        try:
            since_iso = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
            with self._lock:
                conn = self._get_conn()
                cols = ledger_columns(conn)
                scorable = scorable_rows_sql(cols)
                rows = conn.execute(
                    f"""SELECT {band_actual_sql(cols)}, forecast_lower, forecast_upper
                       FROM forecast_errors
                       WHERE symbol        = ?
                         AND horizon_days  = ?
                         AND model_name    = ?
                         AND actual_price  IS NOT NULL
                         AND forecast_lower IS NOT NULL
                         AND forecast_upper IS NOT NULL
                         AND forecast_ts   >= ?{scorable}""",  # nosec B608 -- fixed SQL text only
                    (symbol.upper(), horizon_days, model_name, since_iso),
                ).fetchall()

            n = len(rows)
            result["n"] = n
            if alpha <= 0:
                result["reason"] = "invalid_alpha"
                return result
            if n < min_obs:
                result["reason"] = f"insufficient_history (n={n} < min_obs={min_obs})"
                return result

            _, mean_score = compute_coverage_and_interval_score(rows, alpha=alpha)
            result["mean_interval_score"] = mean_score
            return result

        except Exception as exc:
            logger.warning(
                "ForecastTracker.interval_score_stats(%s, h=%d) failed: %s", symbol, horizon_days, exc
            )
            result["reason"] = "error"
            return result

    def skill_vs_naive(
        self,
        horizon_days: int,
        window_days: int,
        min_price: float = 1.0,
        symbol: Optional[str] = None,
        convention: str = CONVENTION_TOTAL_RETURN,
    ) -> Dict[str, object]:
        """Per-model log-error skill against the naive baseline at one horizon.

        ``convention`` (2026-11-25) picks the realized outcome both the model
        and the naive row are scored on: ``"total_return"`` (default,
        ``actual_price``, unchanged) or ``"price_return"``
        (``actual_price_raw``, the plain share price). Under
        ``price_return`` a row without the price outcome is left out -- it is
        never scored on the total-return outcome instead (CONSTRAINT #4).

        Pairs every COMPLETED model row with the naive row of the same
        ``(symbol, horizon, US/Eastern forecast day)`` and scores both on
        ``|ln(forecast / actual)|`` -- a scale-free error, so one bad row on a
        high-priced name cannot dominate the comparison the way squared
        dollars do. The math lives in :func:`compute_skill_vs_naive`.

        Day key: ``forecast_day`` when present; for legacy rows (``NULL``)
        the US/Eastern date of ``forecast_ts``. Only the LAST row of each
        ``(symbol, model, day)`` is kept, so pre-F1 hourly duplicates count
        once. ``window_days`` filters on ``forecast_ts``.

        Returns ``{"horizon_days", "window_days", "min_price", "models":
        {model: {...}}, "reason"}``. ``models`` is empty (with ``reason``
        set) when there is no completed history or no naive rows to pair
        with -- never fabricated. Never raises (CONSTRAINT #6).
        """
        result: Dict[str, object] = {
            "horizon_days": int(horizon_days),
            "window_days": int(window_days),
            "min_price": float(min_price),
            "convention": convention,
            "models": {},
            "reason": None,
        }
        try:
            since_iso = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
            with self._lock:
                conn = self._get_conn()
                cols = ledger_columns(conn)
                outcome = convention_actual_sql(convention, cols)
                if outcome is None:
                    result["reason"] = NO_PRICE_RETURN_COLUMN
                    return result
                query = f"""SELECT id, symbol, model_name, forecast_ts, forecast_day,
                                  forecast_price, {outcome}
                           FROM forecast_errors
                           WHERE horizon_days = ?
                             AND actual_price IS NOT NULL
                             AND {outcome} IS NOT NULL
                             AND forecast_ts  >= ?"""  # nosec B608 -- fixed column names only
                params: list = [int(horizon_days), since_iso]
                if symbol is not None:
                    query += " AND symbol = ?"
                    params.append(symbol.upper())
                query += scorable_rows_sql(cols)
                rows = conn.execute(query, params).fetchall()

            if not rows:
                result["reason"] = "no completed forecasts in window"
                return result

            df = pd.DataFrame(
                rows,
                columns=["id", "symbol", "model_name", "forecast_ts", "forecast_day",
                         "forecast_price", "actual_price"],
            )
            df = _latest_row_per_day(df)

            if not (df["model_name"] == MODEL_NAIVE).any():
                result["reason"] = "no completed naive rows to pair with"
                return result

            pairs = _pairs_with_naive(df)
            result["models"] = compute_skill_vs_naive(pairs, min_price=min_price)
            if not result["models"]:
                result["reason"] = "no scorable model/naive pairs (price filter or no overlap)"
            return result

        except Exception as exc:
            logger.warning(
                "ForecastTracker.skill_vs_naive(h=%s) failed: %s", horizon_days, exc
            )
            result["reason"] = "error"
            return result

    def matched_skill_vs_naive(
        self,
        horizon_days: int,
        window_days: int,
        models: Optional[Sequence[str]] = None,
        min_price: float = MIN_SCORABLE_ORIGIN_PRICE,
        symbol: Optional[str] = None,
        min_coverage: float = 0.5,
    ) -> Dict[str, object]:
        """Per-model log-error skill vs naive on ONE MATCHED SUBSET of rows.

        :meth:`skill_vs_naive` pairs each model with naive on THAT model's
        own matured days, so two models' medians come from different
        (symbol, day) rows and cannot be compared with each other -- that
        mismatch is what made "blends are worse than their components"
        look true (2026-11, forecast-ledger honesty). Here every model is
        scored, through the same :func:`compute_skill_vs_naive`, only on the
        (symbol, US/Eastern day) pairs where ALL the compared models and
        naive matured (:func:`_restrict_to_common_days`, shared with
        :meth:`gate_side_by_side`).

        ``models``: the models to compare. Default: every non-naive model
        with matured rows in the window, minus any whose matured-day count
        is below ``min_coverage`` x the best-covered model's (a model that
        started recording recently, e.g. ``monte_carlo_median``, would
        otherwise shrink the subset to its few days); each one left out is
        listed in ``excluded_models`` with the reason. An explicitly named
        model is never dropped: if it has no matured rows the result is
        empty with a reason.

        Returns ``{"horizon_days", "window_days", "min_price",
        "models_compared": [...], "excluded_models": {model: reason},
        "matured_days_by_model": {model: days}, "n_common_days", "models":
        {model: stats}, "reason"}``. Never raises (CONSTRAINT #6).
        """
        result: Dict[str, object] = {
            "horizon_days": int(horizon_days),
            "window_days": int(window_days),
            "min_price": float(min_price),
            "models_compared": [],
            "excluded_models": {},
            "matured_days_by_model": {},
            "n_common_days": 0,
            "models": {},
            "reason": None,
        }
        try:
            since_iso = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
            query = """SELECT id, symbol, model_name, forecast_ts, forecast_day,
                              forecast_price, actual_price
                       FROM forecast_errors
                       WHERE horizon_days = ?
                         AND actual_price IS NOT NULL
                         AND forecast_ts  >= ?"""
            params: list = [int(horizon_days), since_iso]
            if symbol is not None:
                query += " AND symbol = ?"
                params.append(symbol.upper())
            with self._lock:
                conn = self._get_conn()
                query += scorable_rows_sql(ledger_columns(conn))
                rows = conn.execute(query, params).fetchall()
            if not rows:
                result["reason"] = "no completed forecasts in window"
                return result

            df = _latest_row_per_day(pd.DataFrame(
                rows,
                columns=["id", "symbol", "model_name", "forecast_ts", "forecast_day",
                         "forecast_price", "actual_price"],
            ))
            naive_days = df[df["model_name"] == MODEL_NAIVE][["symbol", "day"]].drop_duplicates()
            if naive_days.empty:
                result["reason"] = "no completed naive rows to pair with"
                return result
            # Matured days per model that also have a naive row.
            paired = df[df["model_name"] != MODEL_NAIVE].merge(naive_days, on=["symbol", "day"])
            days = {str(m): int(n) for m, n in paired.groupby("model_name").size().items()}
            result["matured_days_by_model"] = dict(sorted(days.items()))

            excluded: Dict[str, str] = {}
            if models is not None:
                required = [str(m) for m in models if str(m) != MODEL_NAIVE]
                missing = [m for m in required if days.get(m, 0) == 0]
                if missing:
                    result["models_compared"] = required
                    result["reason"] = "no matured rows paired with naive for: " + ", ".join(missing)
                    return result
            else:
                best = max(days.values(), default=0)
                required = []
                for m in sorted(days):
                    if days[m] < float(min_coverage) * best:
                        excluded[m] = (
                            f"only {days[m]} matured days vs {best} for the best-covered model "
                            f"(< {float(min_coverage):.0%}); compare it explicitly with models=[...]"
                        )
                    else:
                        required.append(m)
            result["models_compared"] = required
            result["excluded_models"] = excluded
            if not required:
                result["reason"] = "no model has matured rows paired with naive"
                return result

            done = _restrict_to_common_days(df, set(required) | {MODEL_NAIVE})
            if done.empty:
                result["reason"] = "n=0: no (symbol, day) where every compared model and naive matured"
                return result
            result["n_common_days"] = int(len(done[["symbol", "day"]].drop_duplicates()))
            result["models"] = compute_skill_vs_naive(_pairs_with_naive(done), min_price=min_price)
            if not result["models"]:
                result["reason"] = "no scorable pairs on the matched days (price filter)"
            return result
        except Exception as exc:
            logger.warning("ForecastTracker.matched_skill_vs_naive(h=%s) failed: %s", horizon_days, exc)
            result["reason"] = "error"
            return result

    def completed_rows_frame(
        self,
        horizon_days: int,
        window_days: int,
        symbol: Optional[str] = None,
    ) -> Dict[str, object]:
        """Read-only: the COMPLETED, scorable ``forecast_errors`` rows of one
        horizon in the window, collapsed to one row per (symbol, model,
        horizon, US/Eastern day) by :func:`_latest_row_per_day` -- the same
        frame :meth:`skill_vs_naive` / :meth:`matched_skill_vs_naive` score.
        For the honest-N report (``forecasting/forecast_skill_honest_n.py``).

        Returns ``{"frame": DataFrame | None, "raw_rows": int,
        "collapsed_rows": int, "reason": str | None}``. ``raw_rows`` counts
        the rows before the per-day collapse, so the report can say how many
        duplicates were dropped. ``gate_fallback`` is a column of the frame
        when the ledger has it (NULL-filled otherwise). Never raises
        (CONSTRAINT #6).
        """
        result: Dict[str, object] = {"frame": None, "raw_rows": 0, "collapsed_rows": 0, "reason": None}
        try:
            since_iso = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
            with self._lock:
                conn = self._get_conn()
                cols = ledger_columns(conn)
                gate_col = "gate_fallback" if "gate_fallback" in cols else "NULL AS gate_fallback"
                query = f"""SELECT id, symbol, model_name, forecast_ts, forecast_day,
                                   forecast_price, actual_price, {gate_col}
                            FROM forecast_errors
                            WHERE horizon_days = ?
                              AND actual_price IS NOT NULL
                              AND forecast_ts  >= ?"""  # nosec B608 -- fixed column names only
                params: list = [int(horizon_days), since_iso]
                if symbol is not None:
                    query += " AND symbol = ?"
                    params.append(symbol.upper())
                query += scorable_rows_sql(cols)
                rows = conn.execute(query, params).fetchall()
            result["raw_rows"] = len(rows)
            if not rows:
                result["reason"] = "no completed forecasts in window"
                return result
            df = _latest_row_per_day(pd.DataFrame(
                rows,
                columns=["id", "symbol", "model_name", "forecast_ts", "forecast_day",
                         "forecast_price", "actual_price", "gate_fallback"],
            ))
            result["frame"] = df
            result["collapsed_rows"] = int(len(df))
            return result
        except Exception as exc:
            logger.warning("ForecastTracker.completed_rows_frame(h=%s) failed: %s", horizon_days, exc)
            result["frame"] = None
            result["reason"] = "error"
            return result

    def mc_band_rows_frame(self, horizon_days: int, window_days: int) -> Dict[str, object]:
        """Read-only: the matured ``monte_carlo`` band rows of one horizon made
        in the last ``window_days`` -- the rows :meth:`mc_band_calibration_many`
        reads (bounds, an F1 ``forecast_day``, scorable, the PRICE outcome via
        :func:`band_actual_sql`, the recorded ``band_scale``), for every symbol,
        collapsed to the last row (highest id) per (symbol, forecast_day). For
        the report-only ACI comparison (``forecasting/forecast_band_aci.py``).

        Returns ``{"frame": DataFrame | None, "raw_rows": int, "reason":
        str | None}`` with frame columns ``symbol, forecast_day, actual,
        lower, upper, band_scale``. Never raises (CONSTRAINT #6)."""
        result: Dict[str, object] = {"frame": None, "raw_rows": 0, "reason": None}
        try:
            since_iso = (datetime.now(timezone.utc) - timedelta(days=int(window_days))).isoformat()
            with self._lock:
                conn = self._get_conn()
                cols = ledger_columns(conn)
                scale_col = "band_scale" if "band_scale" in cols else "NULL"
                outcome = band_actual_sql(cols)
                rows = conn.execute(
                    f"""SELECT id, symbol, forecast_day, {outcome},
                               forecast_lower, forecast_upper, {scale_col}
                        FROM forecast_errors
                        WHERE model_name     = ?
                          AND horizon_days   = ?
                          AND actual_price   IS NOT NULL
                          AND forecast_lower IS NOT NULL
                          AND forecast_upper IS NOT NULL
                          AND forecast_day   IS NOT NULL
                          AND forecast_ts    >= ?{scorable_rows_sql(cols)}
                        ORDER BY id""",  # nosec B608 -- fixed SQL text and "?" only
                    [MODEL_MONTE_CARLO, int(horizon_days), since_iso],
                ).fetchall()
            result["raw_rows"] = len(rows)
            if not rows:
                result["reason"] = "no matured monte_carlo band rows in window"
                return result
            df = pd.DataFrame(rows, columns=["id", "symbol", "forecast_day", "actual",
                                             "lower", "upper", "band_scale"])
            df = df.drop_duplicates(["symbol", "forecast_day"], keep="last").drop(columns="id")
            result["frame"] = df.reset_index(drop=True)
            return result
        except Exception as exc:
            logger.warning("ForecastTracker.mc_band_rows_frame(h=%s) failed: %s", horizon_days, exc)
            result["frame"] = None
            result["reason"] = "error"
            return result

    def naive_gate_stats(
        self,
        symbol: str,
        horizons: Sequence[int],
        window_days: int,
        as_of: datetime,
        min_price: float = 1.0,
        min_obs: Optional[int] = None,
    ) -> Dict[str, object]:
        """Per-horizon skill-vs-naive stats for ONE symbol, as the F3 naive
        gate (:func:`compute_naive_gate`) sees them at ``as_of``.

        Same scoring as :meth:`skill_vs_naive` (one row per symbol x model x
        US/Eastern day, log error, paired with naive on the same day, sub-$1
        excluded), plus a **no-lookahead cutoff**: a row counts only if its
        outcome had matured strictly BEFORE ``as_of``'s US/Eastern trading
        day, i.e. ``day + BDay(h) < eastern_day(as_of)``. A row due today is
        excluded even if ``update_actuals`` already stamped it, because
        today's close is not final until the session ends. The window is
        ``forecast_ts >= as_of - effective_lookback_days(window_days, h,
        min_obs)``: the live skill blend's window anchored at ``as_of``,
        widened per horizon so it can hold ``min_obs`` non-overlapping
        outcomes (``min_obs`` defaults to ``settings.FORECAST_NAIVE_GATE_MIN_OBS``).

        Each model's stats carry ``n`` (scored daily pairs) and ``n_eff``
        (non-overlapping h-day outcomes among them,
        :func:`count_non_overlapping_outcomes`); the gate's ``min_obs`` is
        judged on ``n_eff`` (2026-11-19 review, finding 12).

        Returns ``{"by_horizon": {h: {model: stats}}, "reason": None | str}``.
        A horizon with nothing scorable maps to ``{}`` (the gate then admits
        nothing). ``reason == "error"`` means the read failed and the stats
        must not be trusted. Never raises (CONSTRAINT #6).
        """
        sym = str(symbol).upper()
        return self.naive_gate_stats_many(
            [sym], horizons, window_days, as_of, min_price=min_price, min_obs=min_obs,
        )[sym]

    def naive_gate_stats_many(
        self,
        symbols: Sequence[str],
        horizons: Sequence[int],
        window_days: int,
        as_of: datetime,
        min_price: float = 1.0,
        min_obs: Optional[int] = None,
    ) -> Dict[str, Dict[str, object]]:
        """:meth:`naive_gate_stats` for many symbols, from ONE query per chunk
        of symbols (backlog C1); the single-symbol method is this with one
        symbol. ``{SYMBOL: result}``. A failed chunk query is re-read symbol
        by symbol (:meth:`_bulk_rows`), so only a symbol whose own read (or
        computation) fails gets ``reason == "error"``. Never raises."""
        horizons = [int(h) for h in horizons]
        syms = [str(x).upper() for x in symbols]

        def _blank(reason: Optional[str]) -> Dict[str, object]:
            return {"by_horizon": {h: {} for h in horizons}, "reason": reason}

        try:
            as_of_ts = pd.Timestamp(as_of)
            if as_of_ts.tzinfo is None:
                as_of_ts = as_of_ts.tz_localize("UTC")
            as_of_day = eastern_trading_day(as_of_ts)
            if as_of_day is None or not horizons:
                return {s_: _blank("no as_of day") for s_ in syms}
            if min_obs is None:
                from settings import settings as _settings
                min_obs = int(_settings.FORECAST_NAIVE_GATE_MIN_OBS)
            since_by_h = {
                h: as_of_ts - pd.Timedelta(days=effective_lookback_days(window_days, h, min_obs))
                for h in horizons
            }
            since_iso = min(since_by_h.values()).isoformat()
            # Only "?" placeholders are interpolated into the SQL below.
            placeholders = ",".join("?" for _ in horizons)

            def _query(chunk: list) -> list:
                sph = ",".join("?" for _ in chunk)
                with self._lock:
                    conn = self._get_conn()
                    # No scorable_rows_sql here (2026-11 review): this read
                    # drives the F3 gate (per-model admission, gated_blend), so it
                    # keeps exactly its pre-rule input; compute_skill_vs_naive's
                    # min_price already drops sub-$1 pairs.
                    return conn.execute(
                        f"""SELECT id, symbol, model_name, horizon_days, forecast_ts,
                                   forecast_day, forecast_price, actual_price
                            FROM forecast_errors
                            WHERE symbol       IN ({sph})
                              AND actual_price IS NOT NULL
                              AND forecast_ts  >= ?
                              AND forecast_ts  <= ?
                              AND horizon_days IN ({placeholders})""",  # nosec B608
                        [*chunk, since_iso, as_of_ts.isoformat(), *horizons],
                    ).fetchall()

            def _log(s_: str, exc: Exception) -> None:
                logger.warning("ForecastTracker.naive_gate_stats(%s) failed: %s", s_, exc)

            # A failed chunk is re-read symbol by symbol: only a symbol whose
            # own read fails gets the error shape.
            rows, failed = self._bulk_rows(syms, _query, _log)
        except Exception as exc:
            for s_ in syms:
                logger.warning("ForecastTracker.naive_gate_stats(%s) failed: %s", s_, exc)
            return {s_: _blank("error") for s_ in syms}

        cutoff = pd.Timestamp(as_of_day)
        # Whole-frame fast path (rows of different symbols never interact);
        # a symbol whose read failed is the error shape. Anything it cannot
        # reproduce exactly falls through to the per-symbol loop below.
        try:
            bulk = _naive_gate_bulk(
                [r for r in rows if r[1] not in failed], [s_ for s_ in syms if s_ not in failed],
                horizons, since_by_h, cutoff, min_price, _blank, _log,
            )
        except Exception as exc:
            logger.warning("ForecastTracker.naive_gate_stats_many bulk path failed (%s); "
                           "using the per-symbol path", exc)
            bulk = None
        if bulk is not None:
            return {s_: (_blank("error") if s_ in failed else bulk[s_]) for s_ in syms}

        by_sym: Dict[str, list] = {}
        for r in rows:
            by_sym.setdefault(r[1], []).append(r)
        out: Dict[str, Dict[str, object]] = {}
        for s_ in syms:
            if s_ in failed:
                out[s_] = _blank("error")
                continue
            try:
                srows = by_sym.get(s_)
                if not srows:
                    result = _blank(None)
                    result["reason"] = "no completed forecasts in window"
                    out[s_] = result
                    continue
                out[s_] = _naive_gate_one_symbol(srows, horizons, since_by_h, cutoff, min_price, _blank)
            except Exception as exc:
                logger.warning("ForecastTracker.naive_gate_stats(%s) failed: %s", s_, exc)
                out[s_] = _blank("error")
        return out

    def latest_gate_decisions(
        self,
        symbol: str,
        horizons: Sequence[int],
    ) -> Dict[str, object]:
        """Forecasting rebuild F6a: the LAST recorded F3 gate decision per
        horizon for one symbol -- what the gate actually did on its most
        recent ``gated_blend`` row, read back for the Forecasts screen.

        Returns ``{"by_horizon": {h: None | {"forecast_day", "forecast_ts",
        "fallback_to_naive", "admitted"}}, "reason"}``. ``admitted`` is the
        list stored in ``gate_admitted`` (models that carried weight);
        ``fallback_to_naive`` is ``gate_fallback == 1`` (``None`` when the
        column is NULL on that row). A horizon with no ``gated_blend`` row
        maps to ``None``. ``reason`` is ``"ledger predates F3 (no gated_blend
        rows yet)"`` when the gate columns do not exist and ``"error"`` when
        the read failed. Read-only. Never raises (CONSTRAINT #6).
        """
        horizons = [int(h) for h in horizons]
        result: Dict[str, object] = {"by_horizon": {h: None for h in horizons}, "reason": None}
        if not horizons:
            return result
        try:
            placeholders = ",".join("?" for _ in horizons)
            with self._lock:
                conn = self._get_conn()
                cols = {r[1] for r in conn.execute("PRAGMA table_info(forecast_errors)").fetchall()}
                if not cols:
                    result["reason"] = "no forecast ledger yet"
                    return result
                if "gate_fallback" not in cols or "gate_admitted" not in cols:
                    result["reason"] = "ledger predates F3 (no gated_blend rows yet)"
                    return result
                rows = conn.execute(
                    f"""SELECT horizon_days, forecast_ts, forecast_day, gate_fallback, gate_admitted
                        FROM forecast_errors
                        WHERE symbol = ? AND model_name = ?
                          AND horizon_days IN ({placeholders})
                        ORDER BY forecast_ts DESC, id DESC""",  # nosec B608
                    [symbol.upper(), MODEL_GATED_BLEND, *horizons],
                ).fetchall()
            by_h = result["by_horizon"]
            for h, ts, day, fallback, admitted in rows:
                h = int(h)
                if by_h.get(h) is not None:
                    continue  # rows are newest-first; keep the first per horizon
                by_h[h] = {
                    "forecast_day": day,
                    "forecast_ts": ts,
                    "fallback_to_naive": None if fallback is None else bool(int(fallback)),
                    "admitted": [n for n in str(admitted or "").split(",") if n],
                }
            return result
        except Exception as exc:
            logger.warning("ForecastTracker.latest_gate_decisions(%s) failed: %s", symbol, exc)
            result["by_horizon"] = {h: None for h in horizons}
            result["reason"] = "error"
            return result

    def gate_side_by_side(
        self,
        horizon_days: int,
        window_days: int,
        min_price: float = 1.0,
    ) -> Dict[str, object]:
        """Forecasting rebuild F3 review: ``blend`` vs ``gated_blend`` vs
        ``naive`` at one horizon, for the operator's shadow-period review.

        * ``models``: :func:`compute_skill_vs_naive` stats for ``blend`` and
          ``gated_blend``, scored ONLY on the (symbol, US/Eastern day) pairs
          where all three of blend, gated_blend and naive were recorded and
          have matured, so the two blends are judged on identical days
          (``naive_median_abs_log_error`` is naive's median on those days).
        * ``head_to_head``: gated_blend scored against blend on those same
          days (``pct_beating_naive`` there reads "% of days gated_blend
          beat blend"; its direction fields are not meaningful and dropped).
        * ``activity``: every gated_blend day in the window, matured or not:
          ``days``, ``matured_days``, ``fallback_days`` (gate fell back to
          naive), ``admitted_counts`` ({model: days it carried weight}) and
          ``first_pending_due`` (US/Eastern date the earliest still-pending
          gated_blend row matures, or None). How MANY models carried weight
          (2026-12, to see how often ``FORECAST_NAIVE_GATE_EQUAL_WEIGHT_SHRINK``
          can act at all: it changes nothing unless k >= 2):
          ``admitted_size_counts`` ({k: days}, k = 0 on a fallback day, else
          the number of models in ``gate_admitted``), ``multi_model_days``
          (days with k >= 2), ``multi_model_symbols`` (distinct symbols with
          at least one such day), ``multi_model_sets`` ({"a+b": days} for the
          k >= 2 days, most common first) and ``unrecorded_days`` (rows that
          record no decision: not a fallback and ``gate_admitted`` NULL, e.g.
          written before F3 stored the columns; never counted as any k).
          ``activity`` reads every gated_blend row, scorable or not (a sub-$1
          or otherwise unscorable day is still a day the gate decided);
          ``unscorable_days`` says how many of ``days`` the scored comparison
          cannot use. ``models`` and ``head_to_head`` read scorable rows only.

        ``reason`` explains an empty result (never a fabricated number).
        Never raises (CONSTRAINT #6).
        """
        result: Dict[str, object] = {
            "horizon_days": int(horizon_days),
            "window_days": int(window_days),
            "min_price": float(min_price),
            "models": {},
            "n_common_days": 0,
            "head_to_head": None,
            "activity": {"days": 0, "matured_days": 0, "fallback_days": 0,
                         "admitted_counts": {}, "first_pending_due": None,
                         "admitted_size_counts": {}, "multi_model_days": 0,
                         "multi_model_symbols": 0, "multi_model_sets": {},
                         "unrecorded_days": 0, "unscorable_days": 0},
            "reason": None,
        }
        try:
            since_iso = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
            with self._lock:
                conn = self._get_conn()
                cols = {r[1] for r in conn.execute("PRAGMA table_info(forecast_errors)").fetchall()}
                if "gate_fallback" not in cols:
                    result["reason"] = "ledger predates F3 (no gated_blend rows yet)"
                    return result
                # Every row is read, each tagged with the scorable predicate
                # (the same ``scorable_rows_sql`` fragment, evaluated as a
                # column). ``activity`` counts the gate's decisions on EVERY
                # day, sub-$1 and unscorable days included, because the live
                # gate decided those too; the scored comparison below keeps
                # only the scorable rows, as before (batch review 31, br008).
                rows = conn.execute(
                    f"""SELECT id, symbol, model_name, forecast_ts, forecast_day,
                              forecast_price, actual_price, gate_fallback, gate_admitted,
                              (1{scorable_rows_sql(cols)}) AS scorable
                       FROM forecast_errors
                       WHERE horizon_days = ?
                         AND forecast_ts  >= ?
                         AND model_name IN (?, ?, ?)""",  # nosec B608
                    (int(horizon_days), since_iso, MODEL_NAIVE, MODEL_BLEND, MODEL_GATED_BLEND),
                ).fetchall()
            df_all = pd.DataFrame(
                rows,
                columns=["id", "symbol", "model_name", "forecast_ts", "forecast_day",
                         "forecast_price", "actual_price", "gate_fallback", "gate_admitted",
                         "scorable"],
            )
            if df_all.empty:
                result["reason"] = "no gated_blend rows in window"
                return result
            is_scorable = df_all["scorable"].fillna(0).astype(int) == 1
            df = _latest_row_per_day(df_all[is_scorable].drop(columns=["scorable"]))
            every_day = _latest_row_per_day(df_all.drop(columns=["scorable"]))

            gated = every_day[every_day["model_name"] == MODEL_GATED_BLEND]
            activity = result["activity"]
            activity["days"] = int(len(gated))
            activity["matured_days"] = int(gated["actual_price"].notna().sum())
            activity["fallback_days"] = int((gated["gate_fallback"] == 1).sum())
            counts: Dict[str, int] = {}
            for adm in gated["gate_admitted"].dropna():
                for name in str(adm).split(","):
                    if name:
                        counts[name] = counts.get(name, 0) + 1
            activity["admitted_counts"] = dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
            size_counts: Dict[int, int] = {}
            set_counts: Dict[str, int] = {}
            multi_symbols: set = set()
            unrecorded = 0
            for sym, fb, adm in zip(gated["symbol"], gated["gate_fallback"], gated["gate_admitted"]):
                fell_back = (not pd.isna(fb)) and int(fb) == 1
                if not fell_back and pd.isna(adm):
                    # No fallback recorded and no admitted list: the row
                    # records no decision. Reported, never read as k = 0.
                    unrecorded += 1
                    continue
                names = [] if fell_back else sorted(n for n in str(adm).split(",") if n)
                k = len(names)
                size_counts[k] = size_counts.get(k, 0) + 1
                if k >= 2:
                    key = "+".join(names)
                    set_counts[key] = set_counts.get(key, 0) + 1
                    multi_symbols.add(sym)
            activity["admitted_size_counts"] = dict(sorted(size_counts.items()))
            activity["multi_model_days"] = int(sum(c for k, c in size_counts.items() if k >= 2))
            activity["multi_model_symbols"] = len(multi_symbols)
            activity["multi_model_sets"] = dict(sorted(set_counts.items(), key=lambda kv: (-kv[1], kv[0])))
            activity["unrecorded_days"] = int(unrecorded)
            scorable_days = set(zip(df.loc[df["model_name"] == MODEL_GATED_BLEND, "symbol"],
                                    df.loc[df["model_name"] == MODEL_GATED_BLEND, "day"]))
            activity["unscorable_days"] = int(sum(
                1 for key in zip(gated["symbol"], gated["day"]) if key not in scorable_days
            ))
            pending = gated[gated["actual_price"].isna()]
            if not pending.empty:
                first_day = pd.to_datetime(pending["day"], errors="coerce").min()
                if pd.notna(first_day):
                    activity["first_pending_due"] = (
                        first_day + pd.offsets.BDay(int(horizon_days))
                    ).strftime("%Y-%m-%d")
            if gated.empty:
                result["reason"] = "no gated_blend rows in window"
                return result

            done = _restrict_to_common_days(
                df[df["actual_price"].notna()], {MODEL_NAIVE, MODEL_BLEND, MODEL_GATED_BLEND},
            )
            result["n_common_days"] = int(len(done[["symbol", "day"]].drop_duplicates())) if not done.empty else 0
            if done.empty:
                result["reason"] = "n=0, not yet scorable (no matured day has blend, gated_blend and naive)"
                return result
            result["models"] = compute_skill_vs_naive(_pairs_with_naive(done), min_price=min_price)

            blend = done[done["model_name"] == MODEL_BLEND][
                ["symbol", "day", "forecast_price", "actual_price"]
            ].rename(columns={"forecast_price": "b_price", "actual_price": "b_actual"})
            naive_p0 = done[done["model_name"] == MODEL_NAIVE][["symbol", "day", "forecast_price"]].rename(
                columns={"forecast_price": "p0"})
            g = done[done["model_name"] == MODEL_GATED_BLEND].merge(blend, on=["symbol", "day"]).merge(
                naive_p0, on=["symbol", "day"])
            g = g[g["p0"] >= min_price]
            h2h = compute_skill_vs_naive(list(zip(
                g["model_name"], g["forecast_price"], g["actual_price"], g["b_price"], g["b_actual"],
                strict=True,
            )), min_price=0.0)
            stats = h2h.get(MODEL_GATED_BLEND)
            if stats:
                result["head_to_head"] = {
                    k: stats[k] for k in ("n", "median_abs_log_error", "naive_median_abs_log_error",
                                          "pct_beating_naive", "wins", "losses", "ties", "sign_test_p")
                }
            if not result["models"]:
                result["reason"] = "n=0, not yet scorable (price filter removed every pair)"
            return result
        except Exception as exc:
            logger.warning("ForecastTracker.gate_side_by_side(h=%s) failed: %s", horizon_days, exc)
            result["reason"] = "error"
            return result
