#!/usr/bin/env python3
"""
InvestYo Quant Platform - LGBM Cross-Sectional Ranker Training Job
=================================================================
CLI that trains the ``lgbm_ranker`` model registered in ``ml/registry.yaml``,
computes out-of-sample DSR / PBO via CPCV, persists the model to a dated
``ml/models/lgbm_<YYYYMMDD>.pkl`` artifact (auto-named by
``LGBMCrossSectionalRanker.save()``), and updates the registry row (including
the ``deployable`` gate: DSR > 0.95 AND PBO < 0.5, and the ``artifact_file``
provenance field naming the exact binary that produced these metrics).

Reuses (does NOT reimplement):
  - ml.lgbm_ranker.LGBMCrossSectionalRanker      (train / save)
  - ml.feature_engineering.build_pit_feature_matrix / build_forward_return_ranks
  - validation.metrics.run_cpcv_evaluation / deflated_sharpe_ratio /
    probability_of_backtest_overfitting
  - validation.purged_cv.CombinatorialPurgedCV
  - data_engine.DataEngine (live)  /  MockDataEngine (offline / tests)
  - ml.registry_io.update_model_metrics

Usage
-----
    python scripts/train_lgbm.py                       # live DataEngine
    python scripts/train_lgbm.py --offline             # MockDataEngine
    python scripts/train_lgbm.py --tickers AAPL,MSFT,...  --lookback-days 504

Honesty constraints (CLAUDE.md CONSTRAINT #4):
  - No fabricated metrics.  If CPCV cannot produce a DSR / PBO (empty panel,
    too few dates), the metric stays ``None`` and ``deployable=False``.
  - Dead-letter resilient: per-ticker fetch failures are skipped, never abort.
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

# Repo-root import shim so `python scripts/train_lgbm.py` works from anywhere.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ml.feature_engineering import FEATURE_COLUMNS  # noqa: E402
from ml.lgbm_ranker import LGBMCrossSectionalRanker  # noqa: E402
from ml import model_promotion  # noqa: E402
from ml.registry_io import compute_deployable, update_model_metrics  # noqa: E402
from ml.training_data import build_training_panel as _shared_build_training_panel  # noqa: E402
from validation.metrics import (  # noqa: E402
    deflated_sharpe_ratio,
    probability_of_backtest_overfitting,
    run_cpcv_evaluation,
    horizon_annualization_freq,
)

logger = logging.getLogger("ML.TrainLGBM")

_MODEL_KEY = "lgbm_ranker"

# A modest default universe for offline / smoke runs.  Live runs can override
# with --tickers.
_DEFAULT_TICKERS = [
    "AAPL", "MSFT", "GOOGL", "AMZN", "META",
    "NVDA", "JPM", "JNJ", "PG", "XOM",
]


@dataclass
class TrainingPanel:
    """A supervised training panel of (date, ticker) observations."""

    X: pd.DataFrame          # MultiIndex (date, ticker) -> FEATURE_COLUMNS
    y: pd.Series             # forward-return rank ∈ [0, 1]
    t1: pd.Series            # event-end times aligned to X.index
    n_dates: int
    # Label geometry, so CPCV annualizes/deflates on the return horizon, not
    # the sampling interval: each row's target spans ``horizon_days`` trading
    # days and dates are ``step_days`` apart (5, or 1 after the full-density
    # fallback). None (an empty or hand-built panel) = undeclared, the old
    # per-observation treatment.
    horizon_days: Optional[int] = None
    step_days: Optional[int] = None


# ──────────────────────────────────────────────────────────────────────────────
# Panel construction — delegates to the shared ml.training_data foundation.
#
# This used to duplicate its own date-grid PIT panel builder inline (to avoid a
# merge conflict while ``ml/training_data.py`` was landing in a parallel PR).
# Now that both are on main, this wraps the shared
# ``ml.training_data.build_training_panel()`` instead of reimplementing it —
# same PIT feature math (including the GARCH_Vol realized-vol proxy, which
# ``ml/training_data.py`` now also computes), one source of truth.
# ──────────────────────────────────────────────────────────────────────────────


def build_training_panel(
    data_engine,
    tickers: list[str],
    *,
    horizon_days: int = 21,
    step_days: int = 5,
    min_dates: int = 12,
    lookback_days: int = 3 * 365,
    historical_store=None,
) -> TrainingPanel:
    """Assemble a supervised (date, ticker) training panel from historical bars.

    Thin wrapper around ``ml.training_data.build_training_panel`` — walks a
    generous ``[today - lookback_days, today]`` window (the shared builder
    self-bounds to whatever bars actually exist per ticker), thinning to every
    ``step_days``-th trading date to keep CPCV fold cost bounded.  Falls back
    to full date density (``step_days=1``) if thinning leaves too few dates.

    ``historical_store`` is forwarded verbatim to the shared builder for PIT
    fundamentals (``None`` -> a real ``HistoricalStore()``, the default for
    real training runs; ``False`` -> skip fundamentals entirely, zero DB
    touches -- offline tests should pass this).
    """
    end = pd.Timestamp.now().normalize()
    start = end - pd.Timedelta(days=lookback_days)

    def _build(step: int) -> TrainingPanel:
        X, y, t1, _price_history = _shared_build_training_panel(
            start, end, tickers,
            data_engine=data_engine, horizon_days=horizon_days, step_days=step,
            historical_store=historical_store,
        )
        if X.empty:
            return TrainingPanel(pd.DataFrame(), pd.Series(dtype=float), pd.Series(dtype=float), 0)
        # Two honesty filters, both dropping rows rather than fabricating values:
        #  1. Forward-return rank is NaN when the horizon window runs off the
        #     end of a ticker's history.
        #  2. ROC_12M is NaN for as-of dates inside the first ~252 trading days
        #     of a ticker's history (the momentum lookback isn't satisfied yet).
        #     The shared builder isn't calendar-bounded by `start` (it fetches
        #     all available bars per ticker), so `start` alone doesn't skip
        #     these early, feature-incomplete dates — drop them explicitly
        #     instead of training the ranker on a systematically weaker slice.
        valid = y.notna() & X["ROC_12M"].notna()
        X, y, t1 = X.loc[valid], y.loc[valid], t1.loc[valid]
        if X.empty:
            return TrainingPanel(pd.DataFrame(), pd.Series(dtype=float), pd.Series(dtype=float), 0)
        n_dates = X.index.get_level_values(0).nunique()
        return TrainingPanel(X[list(FEATURE_COLUMNS)], y, t1, n_dates,
                             horizon_days=horizon_days, step_days=step)

    panel = _build(step_days)
    if panel.n_dates < min_dates and step_days > 1:
        logger.info(
            "Training panel: only %d dates at step_days=%d — retrying at full density.",
            panel.n_dates, step_days,
        )
        panel = _build(1)

    logger.info(
        "Training panel: %d rows across %d dates, %d features.",
        len(panel.X), panel.n_dates, panel.X.shape[1] if not panel.X.empty else 0,
    )
    return panel


# ──────────────────────────────────────────────────────────────────────────────
# CPCV out-of-sample metrics (DSR / PBO)
# ──────────────────────────────────────────────────────────────────────────────


def compute_cpcv_metrics(panel: TrainingPanel) -> dict:
    """Run CPCV over the panel and return
    {'dsr','pbo','mean_oos_sharpe','mean_oos_max_dd'}.

    Uses ``run_cpcv_evaluation`` with a LightGBM-ranker strategy_fn: each CPCV
    fold trains a fresh ranker on the train slice, then measures long-short
    return of the top-vs-bottom ranked names on BOTH the train and test slices.
    DSR / PBO are then derived from the IS/OOS Sharpe matrix by the runner.
    ``mean_oos_max_dd`` is always ``None``: the long-short series here is a
    forward-return RANK spread (no real forward returns are threaded through
    this panel), and a drawdown compounded from a rank spread is not a
    measurement (see ``_long_short_returns``).

    Returns metrics as ``None`` (honest) when the panel is too small to yield
    any CPCV path.

    Purging uses the REAL label end on every path (audit w011, 2026-11-30).
    Each row's target is a ``horizon_days`` (21) trading-day forward-return
    rank sampled every ``step_days`` (5), so a training date up to ~4 sampled
    dates before a test block carries test-period returns in its label. CPCV
    must purge those rows, which it can only do from ``panel.t1`` (the
    forward-window end ``ml/training_data.py`` computes). Until 2026-11-30
    the default flatten path passed ``t1=None``, and the splitter's
    synthesized "next row" default on a repeated-date index purged almost
    nothing, so ``lgbm_ranker``'s registry DSR/PBO rested on leaky folds.

    ``settings.LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED`` (default ``False``)
    now only picks the index representation, not whether purging happens:

    * flag ON (PR #648 / #650): the (date, ticker) MultiIndex panel and its
      per-row ``t1`` go to the splitter directly, and each fold's inner
      ``ranker.train(..., t1=..., use_native_multiindex_cv=True)``;
    * flag OFF: the panel is flattened to a date-only index and ``t1`` is the
      DATE-level label end, the latest forward-window end of any row on that
      date (over-purging only drops training rows; under-purging leaks). The
      inner ``ranker.train(..., t1=..., use_native_multiindex_cv=False)``
      purges on the same date-level ``t1``.
    """
    empty = {"dsr": None, "pbo": None, "mean_oos_sharpe": None, "mean_oos_max_dd": None}
    if panel.X.empty or panel.n_dates < 6:
        logger.warning("CPCV skipped: too few dates (%d) for path evaluation.", panel.n_dates)
        return empty

    from settings import settings as _settings
    use_native_multiindex_cv = bool(
        getattr(_settings, "LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED", False)
    )

    X = panel.X.copy()
    y = panel.y.copy()

    if use_native_multiindex_cv:
        # Native path: hand CombinatorialPurgedCV.split() the (date, ticker)
        # MultiIndex panel directly, with the real t1 threaded through --
        # no flatten, no synthesized "next row" t1. CPCV's contiguous block
        # partitioning requires the Date level sorted (validation/purged_cv.py
        # raises ValueError otherwise).
        X_for_cv = X.sort_index(level=0)
        y_for_cv = y.reindex(X_for_cv.index)
        t1_for_cv = panel.t1.reindex(X_for_cv.index)
    else:
        # Flatten path (default): relabel the (date, ticker) MultiIndex panel
        # to a date-only index the CV splitter understands. CPCV's contiguous
        # blocks assume chronological row order, so a panel that is not
        # date-sorted is sorted first (stable, rows within a date keep their
        # order; the shared builder already emits date order).
        if not X.index.get_level_values(0).is_monotonic_increasing:
            X = X.sort_index(level=0, sort_remaining=False, kind="mergesort")
            y = y.reindex(X.index)
        date_index = X.index.get_level_values(0)
        ticker_index = X.index.get_level_values(1)
        X_for_cv = X.set_axis(date_index)
        y_for_cv = pd.Series(y.values, index=date_index)
        # Keep ticker labels available for grouping inside strategy_fn.
        X_for_cv = X_for_cv.assign(_ticker=ticker_index.values)
        # Date-level label end (audit w011): the latest forward-window end of
        # any row on the date, so every row of a date purges as far as its
        # longest label reaches. Never the splitter's synthesized "next row"
        # default, which on this repeated-date index purged almost nothing.
        t1_for_cv = _date_level_t1(panel.t1, date_index)
        t1_by_date = t1_for_cv.groupby(level=0).max()

    # Multiple candidate hyper-parameter configs per fold so DSR/PBO actually
    # measure SELECTION BIAS (with a single candidate, n_trials=1 and DSR
    # trivially returns 1.0 — an over-optimistic, meaningless validation).
    _CANDIDATE_PARAMS = [
        {"num_leaves": 15, "learning_rate": 0.05, "n_estimators": 200},
        {"num_leaves": 31, "learning_rate": 0.03, "n_estimators": 300},
        {"num_leaves": 63, "learning_rate": 0.02, "n_estimators": 400},
    ]

    def strategy_fn(X_tr, y_tr, X_te, y_te):
        """Train candidate rankers on the fold and produce IS/OOS long-short returns."""
        try:
            feat_cols = [c for c in FEATURE_COLUMNS if c in X_tr.columns]
            if not feat_cols or len(X_tr) < 10 or len(X_te) < 4:
                return []

            if use_native_multiindex_cv:
                # X_tr/X_te are already (date, ticker)-MultiIndex slices of
                # X_for_cv (run_cpcv_evaluation's own X.iloc[...] preserves
                # whatever index X_for_cv carries) -- no rebuild needed. Slice
                # the closed-over fold t1 down to this fold's training rows by
                # index label (unique per (date, ticker) pair).
                X_tr_mi = X_tr[feat_cols]
                y_tr_al = y_tr
                t1_tr = t1_for_cv.reindex(X_tr_mi.index)
            else:
                X_tr_mi = _restore_multiindex(X_tr, feat_cols)
                y_tr_al = pd.Series(y_tr.values, index=X_tr_mi.index)
                # The same date-level label end the outer split purged on,
                # so the inner early-stopping sub-CV purges too.
                t1_tr = pd.Series(
                    t1_by_date.reindex(X_tr_mi.index.get_level_values(0)).to_numpy(),
                    index=X_tr_mi.index,
                )

            trials = []
            for params in _CANDIDATE_PARAMS:
                ranker = LGBMCrossSectionalRanker(
                    params=params, purged_kfold_splits=3, embargo_pct=0.0,
                )
                ranker.train(
                    X_tr_mi, y_tr_al, t1=t1_tr,
                    use_native_multiindex_cv=use_native_multiindex_cv,
                )
                if ranker._model is None:
                    continue
                train_ret = _long_short_returns(ranker, X_tr, y_tr, feat_cols)
                test_ret = _long_short_returns(ranker, X_te, y_te, feat_cols)
                if train_ret.empty or test_ret.empty:
                    continue
                trials.append({
                    "params": str(params),
                    "train_returns": train_ret,
                    "test_returns": test_ret,
                })
            return trials
        except Exception as exc:  # dead-letter: a bad fold must not abort CPCV
            logger.debug("CPCV fold strategy_fn failed: %s", exc)
            return []

    result = run_cpcv_evaluation(
        strategy_fn=strategy_fn,
        X=X_for_cv,
        y=y_for_cv,
        t1=t1_for_cv,
        n_splits=6,
        n_test_splits=2,
        # Each observation is a horizon_days-day long-short return sampled
        # every step_days: annualize with 252/h and deflate on the effective
        # T*step/h sample (validation.metrics.horizon_annualization_freq /
        # effective_n_observations). Without this the 21-day returns were
        # annualized as if daily (Sharpe overstated ~sqrt(21) = 4.6x) and
        # overlapping observations counted as independent.
        return_horizon_days=panel.horizon_days,
        sampling_step_days=panel.step_days,
        freq=horizon_annualization_freq(panel.horizon_days) or 252,
    )

    if not result.get("paths"):
        logger.warning("CPCV produced no paths — leaving metrics null (honest).")
        return empty

    return {
        "dsr": float(result["dsr"]),
        "pbo": float(result["pbo"]),
        "mean_oos_sharpe": float(result["mean_oos_sharpe"]),
        # Honest null (CONSTRAINT #4): this path's long-short series is the
        # forward-return RANK spread (``_long_short_returns`` without
        # ``fwd_returns``) -- a dimensionless score, not a return -- so a
        # drawdown compounded from it measures nothing. It used to be
        # reported off a rank spread x 0.02 (an invented scale). Sharpe/DSR/
        # PBO above are scale-invariant and unaffected. The real-return
        # drawdown lives in the validation harness run
        # (scripts/refresh_validations.py::_build_lgbm_ranker_adapter).
        "mean_oos_max_dd": None,
    }


def _date_level_t1(t1: pd.Series, date_index: pd.Index) -> pd.Series:
    """Label end per DATE, aligned row-for-row to a flattened ``date_index``.

    ``t1`` is the per-(date, ticker) forward-window end (MultiIndex, level 0 =
    date). Each date takes the LATEST end of any of its rows; a date whose
    rows all lack an end stays NaT, which ``CombinatorialPurgedCV`` treats as
    running to the last observable time (always purged). Repeated labels are
    kept, so the result lines up positionally with the flattened panel.
    """
    by_date = pd.to_datetime(t1).groupby(level=0).max()
    return pd.Series(by_date.reindex(pd.Index(date_index)).to_numpy(), index=date_index)


def _restore_multiindex(X_flat: pd.DataFrame, feat_cols: list[str]) -> pd.DataFrame:
    """Rebuild a (date, ticker) MultiIndex from a date-indexed flat slice."""
    dates = X_flat.index
    tickers = X_flat["_ticker"].values if "_ticker" in X_flat.columns else \
        [f"t{i}" for i in range(len(X_flat))]
    mi = pd.MultiIndex.from_arrays([dates, tickers], names=["date", "ticker"])
    out = X_flat[feat_cols].copy()
    out.index = mi
    return out


def _long_short_returns(
    ranker: LGBMCrossSectionalRanker,
    X_slice: pd.DataFrame,
    y_slice: pd.Series,
    feat_cols: list[str],
    fwd_returns=None,
) -> pd.Series:
    """Per-date long-short spread: the ranker's top half minus its bottom half.

    The names are SORTED by the ranker's prediction; each leg's value is then
    measured on:

    * ``fwd_returns`` (array-like aligned 1:1 with ``X_slice``'s rows -- the
      REAL simple forward return of each (date, ticker) row over the label
      horizon, see ``ml.feature_engineering.build_forward_returns``) when
      supplied: the result is the realized long-short forward return, in
      return units, so a compounded drawdown on it means something. Rows
      whose forward return is NaN are left out of their leg's mean.
    * otherwise ``y_slice`` -- the forward-return RANK in [0, 1]. That spread
      is a dimensionless score, NOT a return: Sharpe/PBO/DSR are
      scale-invariant so they are still meaningful on it, but a MaxDD/Calmar
      compounded from it is not, and callers must not report one (see
      ``compute_cpcv_metrics``). Until 2026-11-18 this branch multiplied the
      rank spread by an invented 0.02 "to look like a daily return", which
      made lgbm_ranker's compounded MaxDD read ~3% against a 30% gate it
      could therefore never fail.

    Grouped by date to yield one observation per date.

    ``X_slice`` is normally a flat, repeated-date index (one row per
    (date, ticker), values aligned 1:1 to a features frame) -- the shape both
    the flatten path above and ``scripts/refresh_validations.py``'s
    ``_build_lgbm_ranker_adapter`` explicitly reproduce before calling this
    helper. Under the native-MultiIndex-CV path, ``X_slice`` is instead still
    a genuine (date, ticker) MultiIndex slice -- grouping on the raw index in
    that case would group by (date, ticker) tuples (one row per group) rather
    than by date, silently degenerating every group to size 1 and skipping
    every date. Extract the "date" level explicitly whenever a MultiIndex is
    still present; the flat-index path is unaffected.
    """
    df = X_slice[feat_cols].copy()
    if isinstance(X_slice.index, pd.MultiIndex):
        df["_date"] = X_slice.index.get_level_values("date")
    else:
        df["_date"] = X_slice.index
    df["_y"] = np.asarray(y_slice.values, dtype=float)
    if fwd_returns is not None:
        df["_leg_value"] = np.asarray(
            fwd_returns.values if hasattr(fwd_returns, "values") else fwd_returns,
            dtype=float,
        )
    else:
        df["_leg_value"] = df["_y"]
    # One predict call for the whole slice: ``ranker.predict`` scores each row
    # on its own (raw LightGBM output, no cross-sectional normalisation), so
    # this equals predicting date by date -- ~10x faster, and it runs twice per
    # candidate per CPCV fold.
    df["_pred"] = np.asarray(ranker.predict(df[feat_cols]), dtype=float)
    rets = []
    idx = []
    for dt, grp in df.groupby("_date", sort=True):
        if len(grp) < 2:
            continue
        grp = grp.sort_values("_pred")
        half = max(1, len(grp) // 2)
        short_leg = grp["_leg_value"].iloc[:half].mean()
        long_leg = grp["_leg_value"].iloc[-half:].mean()
        spread = float(long_leg - short_leg)
        if not np.isfinite(spread):
            # A leg with no measurable forward return: skip the date rather
            # than fabricate its spread (CONSTRAINT #4).
            continue
        rets.append(spread)
        idx.append(dt)
    if not rets:
        return pd.Series(dtype=float)
    return pd.Series(rets, index=pd.Index(idx))


# ──────────────────────────────────────────────────────────────────────────────
# Orchestration
# ──────────────────────────────────────────────────────────────────────────────


class _SyntheticDataEngine:
    """Offline engine yielding DISTINCT per-ticker random-walk price paths.

    ``MockDataEngine`` gives every ticker the SAME preset series, which makes
    the cross-sectional forward-return ranks degenerate (all tied) and the CPCV
    Sharpe / DSR meaningless.  For an honest offline training run we need genuine
    cross-sectional dispersion, so we synthesize an independent geometric
    random walk per ticker (seeded for determinism).  Shape matches
    ``DataEngine.fetch_technical_raw`` exactly (OHLCV, DatetimeIndex).
    """

    def __init__(self, n_days: int = 400, seed: int = 7):
        self.n_days = n_days
        self.seed = seed

    def fetch_technical_raw(self, tickers: list[str]) -> dict[str, pd.DataFrame]:
        out: dict[str, pd.DataFrame] = {}
        dates = pd.date_range(end=datetime.now(), periods=self.n_days, freq="B")
        for i, sym in enumerate(tickers):
            rng = np.random.RandomState(self.seed + i * 101)
            drift = rng.normal(0.0004, 0.0004)          # per-ticker drift dispersion
            rets = rng.normal(drift, 0.012, self.n_days)
            closes = 100.0 * np.exp(np.cumsum(rets))
            out[sym] = pd.DataFrame(
                {
                    "Open": closes,
                    "High": closes * 1.01,
                    "Low": closes * 0.99,
                    "Close": closes,
                    "Volume": [1_000_000] * self.n_days,
                },
                index=dates,
            )
        return out


_SYNTHETIC_SHARED_WRITE_REFUSAL = (
    "run_training() refuses to write a model trained on SYNTHETIC data into "
    "the shared model dir/registry (offline run, injected MockDataEngine, or "
    "the synthetic fallback when the live DataEngine is unavailable), even "
    "with confirm_shared_write=True. Pass isolated save_path=... and "
    "registry_path=..., or train on real data."
)


#: Bars per ticker the live panel reads: the same 504 trading days
#: ``DataEngine.fetch_technical_raw`` returned (FMP PR 4 keeps the sample).
_STORE_BARS_PER_TICKER = 504


class _StoreBarsDataEngine:
    """Live price source for the training panel (FMP PR 4): one admitted FMP
    bar store job (``data.eod_bar_store.load_frames``, dividend-adjusted per
    ``settings.FMP_BARS_ADJUSTMENT``, OHLCV) tops the store up with only the
    bars it lacks, then each ticker's last ``_STORE_BARS_PER_TICKER`` final
    bars are read offline. Replaces ``DataEngine.fetch_technical_raw``, which
    downloaded ~2 years per ticker from FMP on every run with no admission.

    Raises ``NotAdmitted`` when the job was refused before any request,
    ``PartialAdmission`` on a budget-truncated prefix and
    ``eod_bar_store.JobStopped`` when the admitted job stopped part-way (an
    outage: the tickers after the stop were never asked): nothing is trained
    on a partial real panel. A ticker that failed on its own (FMP has no
    such symbol, a malformed answer) is absent (logged).
    """

    def __init__(self, *, force: bool = False) -> None:
        self.force = bool(force)

    def fetch_technical_raw(self, tickers: list) -> dict:
        import math
        from datetime import timedelta

        from data import eod_bar_store
        from data.fmp_usage import NotAdmitted
        from settings import settings as _settings

        syms = [str(t).upper() for t in dict.fromkeys(tickers)]
        if not syms:
            return {}
        variant = str(getattr(_settings, "FMP_BARS_ADJUSTMENT", "dividend-adjusted") or "dividend-adjusted")
        end = datetime.now(timezone.utc).date()
        start = end - timedelta(days=int(math.ceil(_STORE_BARS_PER_TICKER * 1.45)))
        res = eod_bar_store.load_frames(
            "train_lgbm", syms, variant, start.isoformat(), end.isoformat(), need_ohlc=True,
            force=self.force, echo=lambda line: print(line, file=sys.stderr),
        )
        if res.job is not None and res.job.refused:
            raise NotAdmitted(res.job)
        if res.job is not None and not res.job.complete:
            raise eod_bar_store.PartialAdmission(res.job)
        stop = eod_bar_store.job_stop_cause(res.unavailable)
        if stop is not None:
            raise eod_bar_store.JobStopped(stop, res.unavailable)
        if res.unavailable:
            logger.warning("FMP bar store could not serve %d ticker(s) (per-ticker failures, dropped): %s",
                           len(res.unavailable), res.unavailable)
        return {s: f.tail(_STORE_BARS_PER_TICKER) for s, f in res.frames.items() if not f.empty}


def _is_synthetic_engine(engine) -> bool:
    """True for this module's offline random-walk engine or any engine
    ``data_engine.is_synthetic_provider`` classifies as synthetic."""
    if isinstance(engine, _SyntheticDataEngine):
        return True
    try:
        from data_engine import is_synthetic_provider
    except Exception:  # noqa: BLE001 - an import failure cannot prove synthetic
        return False
    return bool(is_synthetic_provider(engine))


def run_training(
    tickers: list[str],
    *,
    offline: bool = False,
    save_path: Optional[Path] = None,
    registry_path: Optional[Path] = None,
    data_engine=None,
    historical_store=None,
    confirm_shared_write: bool = False,
    force_admission: bool = False,
    force_promote: bool = False,
) -> dict:
    """End-to-end: build panel, train, CPCV-validate, persist, update registry.

    ``force_admission`` runs the live path's FMP bar store job outside bulk
    hours (CLI ``--force``; FMP PR 4).

    Champion/challenger check (``ml/model_promotion.py``, 2026-12-29): before
    anything is written, the new model's CPCV DSR/PBO are compared with the
    current ``lgbm_ranker`` registry row. When the new model loses, it is
    saved under ``<models dir>/challengers/`` (never read by
    ``load_latest()``) and the registry row is left untouched; when nothing
    trained and a measured model is live, nothing is written at all. Every
    decision is appended to ``<models dir>/promotion_log.jsonl``.
    ``force_promote`` (CLI ``--force-promote``) puts the new model live anyway.

    Returns a summary dict: {dsr, pbo, n_train, n_dates, deployable,
    model_path, mean_oos_sharpe, promoted, promotion}. ``promoted`` says
    whether this run's model went live; ``promotion`` is the decision.
    An explicit ``data_engine`` (any object with ``fetch_technical_raw``) can be
    injected for tests; otherwise ``offline`` selects the synthetic engine and
    the default selects the live ``DataEngine``.

    ``historical_store`` governs the PIT-fundamentals source for the training
    panel (see ``ml.training_data.build_training_panel``). When not supplied
    explicitly: ``offline=True`` defaults it to ``False`` (skip fundamentals
    entirely — keeps the synthetic/offline path fully DB-free and
    deterministic); otherwise it defaults to ``None`` (a real
    ``HistoricalStore()``, so real training runs get real PIT fundamentals).
    An explicit value always wins.

    When ``save_path`` is not given, the model is persisted to a fresh dated
    ``ml/models/lgbm_<YYYYMMDD>.pkl`` (via ``LGBMCrossSectionalRanker.save(None)``)
    rather than a mutable ``*_latest.pkl`` pointer — so the registry's
    ``artifact_file`` provenance field always names the exact, unique binary
    that produced a given run's metrics.

    ``confirm_shared_write`` (default ``False``) is a required, explicit
    opt-in whenever ``save_path`` and/or ``registry_path`` are left at their
    default ``None`` — that default writes to the MACHINE-GLOBAL model/
    registry locations under ``settings.LOCAL_DATA_ROOT``
    (``ml/registry_io.py``'s "bidirectional smart-merge" also propagates the
    write into the repo-tracked ``ml/registry.yaml``), shared by every git
    worktree/session on this machine. A quick ad hoc script or interactive
    investigation that calls ``run_training()`` without thinking about this
    can silently overwrite the REAL production model's registry entry with a
    throwaway/synthetic-data artifact — this happened once for real in this
    codebase (see ``docs/VALIDATION_STRATEGY_FIX_LOG.md``'s 2026-08-22
    ``lgbm_ranker`` entry, caught and reverted by hand). The two genuine,
    deliberate production callers (``scripts/train_lgbm.py``'s own CLI
    ``main()``, ``scripts/retrain_models.py``'s scheduled retraining job)
    pass ``confirm_shared_write=True`` explicitly. Every test in this
    codebase's suite already passes explicit ``save_path``/``registry_path``
    (isolated ``tmp_path`` locations) and is unaffected by this guard.
    Raises ``ValueError`` — before any network/training work starts — when
    the guard trips, rather than silently proceeding.

    Synthetic-data guard (audit w137, 2026-11-30): a run on synthetic data
    (``offline=True``, an injected ``MockDataEngine``, or the synthetic
    engine this function falls back to when the live one is unavailable)
    never writes into the shared model dir/registry, even with
    ``confirm_shared_write=True`` -- CLAUDE.md's synthetic-data gate. It
    raises ``ValueError`` unless both ``save_path`` and ``registry_path`` are
    explicit; for ``offline=True`` before any work, for the live fallback
    once the fallback happens (still before training).
    """
    if offline and (save_path is None or registry_path is None):
        raise ValueError(_SYNTHETIC_SHARED_WRITE_REFUSAL)
    if (save_path is None or registry_path is None) and not confirm_shared_write:
        raise ValueError(
            "run_training() called with save_path and/or registry_path left "
            "as None, and confirm_shared_write is not True. This combination "
            "would write to the MACHINE-GLOBAL model registry/artifact "
            "directory under settings.LOCAL_DATA_ROOT, shared by every git "
            "worktree on this machine. For an isolated run (a test, an ad "
            "hoc investigation, a quick check), pass explicit "
            "save_path=.../registry_path=... instead. For a genuine, "
            "intentional production/scheduled training run that should "
            "update the real shared registry, pass confirm_shared_write=True."
        )
    save_path = Path(save_path) if save_path is not None else None

    # 1. Data engine
    if data_engine is not None:
        de = data_engine
    elif offline:
        de = _SyntheticDataEngine()
    else:
        try:
            # FMP PR 4: the live bars come from the FMP bar store through an
            # admitted job (only the missing bars are fetched; the rest is an
            # offline read), not a ~2-year FMP download per ticker per run
            # through DataEngine.fetch_technical_raw. A refusal raises
            # NotAdmitted (CLI exit 75); nothing falls back to synthetic.
            de = _StoreBarsDataEngine(force=force_admission)
        except Exception as exc:
            # No FRED key / live engine unavailable: fall back to the synthetic
            # engine (distinct per-ticker paths → honest, non-degenerate metrics),
            # NOT MockDataEngine (which gives every ticker identical prices and a
            # degenerate all-tied cross-section).
            logger.error("Live DataEngine unavailable (%s) — using synthetic engine.", exc)
            de = _SyntheticDataEngine()

    if _is_synthetic_engine(de) and (save_path is None or registry_path is None):
        raise ValueError(_SYNTHETIC_SHARED_WRITE_REFUSAL)

    # 2. Panel
    # historical_store: explicit caller value wins; otherwise offline runs
    # default to False (no DB fundamentals touch) so the synthetic/offline
    # path stays fully deterministic, while real runs default to None (a
    # real HistoricalStore, i.e. real PIT fundamentals).
    if historical_store is not None:
        effective_hist_store = historical_store
    elif offline:
        effective_hist_store = False
    else:
        effective_hist_store = None
    panel = build_training_panel(de, tickers, historical_store=effective_hist_store)

    # 3. Train (safe on empty panel — LGBM ranker no-ops)
    ranker = LGBMCrossSectionalRanker()
    ranker.train(panel.X, panel.y, panel.t1)

    # 4. CPCV metrics (honest None on insufficient data)
    metrics = compute_cpcv_metrics(panel)
    dsr, pbo = metrics["dsr"], metrics["pbo"]

    # 5. Champion/challenger check (ml/model_promotion.py): decide BEFORE
    # anything is written whether this run may replace the live model.
    trained = ranker._model is not None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    import ml.lgbm_ranker as _lgbm_mod

    models_dir = save_path.parent if save_path is not None else Path(_lgbm_mod._MODELS_DIR)
    file_name = save_path.name if save_path is not None else f"lgbm_{stamp}.pkl"
    decision = model_promotion.evaluate(
        _MODEL_KEY,
        models_dir=models_dir,
        registry_path=registry_path,
        challenger_dsr=dsr if trained else None,
        challenger_pbo=pbo if trained else None,
        challenger_artifact=file_name if trained else None,
        force=force_promote,
    )
    logger.info("Promotion check: %s", model_promotion.describe(_MODEL_KEY, decision))

    if not trained and not decision.promote:
        # Nothing trained and a measured champion is live: leave its pickle and
        # registry row exactly as they are (this used to null the row while
        # the old pickle stayed live).
        logger.warning(
            "Model did not train (empty/insufficient panel) — no artifact written; "
            "the current model and its registry row are left unchanged."
        )
        model_promotion.append_promotion_log(models_dir, _MODEL_KEY, decision, saved_to=None)
        return {
            "dsr": dsr,
            "pbo": pbo,
            "n_train": 0,
            "n_dates": panel.n_dates,
            "deployable": False,
            "model_path": None,
            "mean_oos_sharpe": metrics.get("mean_oos_sharpe"),
            "promoted": False,
            "promotion": decision.as_dict(),
        }

    # 6. Persist model (only if it actually trained — no fabricated artifact).
    # A challenger that lost goes to <models_dir>/challengers/, which the live
    # loader never reads, and the registry row is left untouched.
    model_saved = False
    if trained:
        if decision.promote:
            save_path = ranker.save(save_path)
        else:
            save_path = ranker.save(model_promotion.challenger_path(models_dir, file_name))
        model_saved = True
        logger.info("Model persisted to %s", save_path)
    else:
        logger.warning("Model did not train (empty/insufficient panel) — no artifact written.")
    model_promotion.append_promotion_log(
        models_dir, _MODEL_KEY, decision,
        saved_to=str(save_path) if model_saved else None,
    )

    if not decision.promote:
        return {
            "dsr": dsr,
            "pbo": pbo,
            "n_train": len(panel.X),
            "n_dates": panel.n_dates,
            # The challenger's own verdict; the registry row still describes
            # the champion that stays live.
            "deployable": compute_deployable(dsr, pbo),
            "model_path": str(save_path),
            "mean_oos_sharpe": metrics.get("mean_oos_sharpe"),
            "promoted": False,
            "promotion": decision.as_dict(),
        }

    # 7. Update registry (deployable gate derived inside registry_io)
    trained_date = (
        datetime.now(timezone.utc).strftime("%Y-%m-%d") if model_saved else None
    )
    # Provenance — only populated when a model actually trained + persisted, so
    # the YAML never records a window/artifact for a run that produced nothing.
    train_window: Optional[dict] = None
    if model_saved and not panel.X.empty:
        dates = panel.X.index.get_level_values(0)
        train_window = {
            "start": pd.Timestamp(dates.min()).strftime("%Y-%m-%d"),
            "end": pd.Timestamp(dates.max()).strftime("%Y-%m-%d"),
            "n_dates": panel.n_dates,
        }
    entry = update_model_metrics(
        _MODEL_KEY,
        trained_date=trained_date,
        cpcv_dsr=dsr,
        pbo=pbo,
        n_train=len(panel.X) if model_saved else None,
        path=registry_path,
        artifact_file=save_path.name if model_saved else None,
        hyperparameters=ranker.params if model_saved else None,
        train_window=train_window,
        features=list(FEATURE_COLUMNS) if model_saved else None,
        cpcv_mean_oos_sharpe=metrics.get("mean_oos_sharpe"),
        cpcv_mean_oos_max_dd=metrics.get("mean_oos_max_dd"),
    )

    return {
        "dsr": dsr,
        "pbo": pbo,
        "n_train": len(panel.X) if model_saved else 0,
        "n_dates": panel.n_dates,
        "deployable": entry["deployable"],
        "model_path": str(save_path) if model_saved else None,
        "mean_oos_sharpe": metrics.get("mean_oos_sharpe"),
        "promoted": model_saved,
        "promotion": decision.as_dict(),
    }


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Train the LGBM cross-sectional ranker.")
    p.add_argument("--tickers", type=str, default=",".join(_DEFAULT_TICKERS),
                   help="Comma-separated ticker universe.")
    p.add_argument("--offline", action="store_true",
                   help="Use MockDataEngine (no network).")
    p.add_argument("--save-path", type=str, default=None,
                   help="Override model output path (default: auto-dated "
                        "ml/models/lgbm_<YYYYMMDD>.pkl).")
    p.add_argument("--registry-path", type=str, default=None,
                   help="Override registry.yaml path (for tests).")
    p.add_argument("--log-level", type=str, default="INFO")
    p.add_argument("--force", action="store_true",
                   help="Run the FMP bar store's admitted job outside bulk hours "
                        "(20:00-04:00 ET weekdays).")
    p.add_argument("--force-promote", action="store_true",
                   help="Put the new model live even when the champion/challenger "
                        "check would keep the current one (ml/model_promotion.py).")
    return p.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]

    from data import eod_bar_store
    from data.fmp_usage import EXIT_NOT_ADMITTED, NotAdmitted

    try:
        summary = run_training(
            tickers,
            offline=args.offline,
            save_path=Path(args.save_path) if args.save_path else None,
            registry_path=Path(args.registry_path) if args.registry_path else None,
            # This CLI's entire purpose is a genuine, intentional training run --
            # confirm_shared_write=True is the deliberate opt-in run_training()
            # requires whenever --save-path/--registry-path are left unset (see
            # run_training()'s own docstring for why this guard exists).
            confirm_shared_write=True,
            force_admission=args.force,
            force_promote=args.force_promote,
        )
    except NotAdmitted as exc:
        logger.error("FMP bar store job refused before any request (%s); nothing trained. "
                     "Rerun after 20:00 ET or with --force.", exc)
        return EXIT_NOT_ADMITTED
    except eod_bar_store.PartialAdmission as exc:
        logger.error("FMP bar store admitted only part of the tickers (%s); nothing trained.", exc)
        return 1
    except eod_bar_store.JobStopped as exc:
        logger.error("%s; nothing trained. Rerun once FMP answers again.", exc)
        return 1

    print("\n=== LGBM Ranker Training Summary ===")
    print(f"  DSR:            {summary['dsr']}")
    print(f"  PBO:            {summary['pbo']}")
    print(f"  n_train:        {summary['n_train']}")
    print(f"  n_dates:        {summary['n_dates']}")
    print(f"  mean OOS Sharpe:{summary['mean_oos_sharpe']}")
    print(f"  deployable:     {summary['deployable']}")
    print(f"  model_path:     {summary['model_path']}")
    promotion = summary.get("promotion") or {}
    verdict = "promoted (now live)" if summary.get("promoted") else "kept the current model"
    print(f"  promotion:      {verdict} ({promotion.get('reason')})")
    return 0


if __name__ == "__main__":
    # Venv re-exec + .env loading -- placed here (not at module top)
    # because this module is also imported as a library by
    # scripts/retrain_models.py; a module-top call would fire the
    # re-exec check on every such import, not just when this file is
    # the actual entry point. See scripts/_bootstrap.py's module
    # docstring for the full rationale.
    from scripts._bootstrap import bootstrap
    bootstrap()
    raise SystemExit(main())
