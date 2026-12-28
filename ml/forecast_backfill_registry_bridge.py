"""
InvestYo Quant Platform - Forecast Backfill Registry Bridge
===========================================================
Bridges ``ml/forecast_backfill.py``'s screen-trained RandomForest
meta-labelers into the same PBO/DSR-gated live registry
(``ml/registry.yaml`` -> ``ml/meta_bootstrap.py::bootstrap_meta_registry()``
-> ``signals/aggregator.py``'s live meta-label confidence gate) that
``scripts/train_meta_labelers.py`` already feeds for the 2 AFML-trained
signals -- see ``ml/meta_bootstrap.py``'s module docstring for the full
picture (AFML-priority tie-break, feature-compatibility gate).

Both public functions here are dead-letter safe (CONSTRAINT #6): any
internal failure is caught and degrades to an honest "not registered"
result, never raises, and never fabricates a DSR/PBO value (CONSTRAINT #4).
"""

import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from settings import settings

logger = logging.getLogger("ML.ForecastBackfillRegistryBridge")

# Must be an exact match with the signals that declare meta_label_features
# in ml/forecast_backfill.py's active_strategies universe. vrp_premium_selling
# and options_flow_sentiment dropped out when they were retired from live
# scoring (2026-09, step 3d').
BACKFILL_ELIGIBLE_SIGNAL_IDS = frozenset([
    "timeseries_momentum",
    "cross_sectional_momentum",
    "rsi2_mean_reversion",
    "sector_quality_rank",
])

DEFAULT_LIVE_HORIZON_DAYS = 10


def trading_day_event_ends(
    dates: Any,
    horizon_days: int,
    trading_index: Optional[pd.DatetimeIndex] = None,
) -> pd.Series:
    """Each event's label END for CPCV purging: ``horizon_days`` TRADING days
    after its date, indexed by ``dates`` (repeats and order kept).

    The labels are ``prices.shift(-h) / prices - 1`` on daily bars, i.e. h
    trading rows ahead. Until 2026-11-18 both CPCV callers used
    ``date + Timedelta(days=h)`` -- h CALENDAR days, about 30% short (30
    trading days span ~42 calendar days), so training rows whose labels
    overlapped the test window survived the purge (leakage).

    With ``trading_index`` (the price frame's index) the end is the actual
    trading date h rows later (past the last bar: extended by business
    days). Without it the end is a deliberately conservative bound (h plus
    ``ceil(h/10) + 2`` business days of holiday allowance): over-purging only
    drops training rows, under-purging leaks.
    """
    idx = pd.DatetimeIndex(pd.Series(dates).values)
    h = int(horizon_days)
    if trading_index is not None and len(trading_index) > 0:
        cal = pd.DatetimeIndex(trading_index).sort_values().unique()
        pos = cal.searchsorted(idx, side="left")
        end_pos = pos + h
        last = len(cal) - 1
        within = np.minimum(end_pos, last)
        ends = cal[within]
        beyond = end_pos - last
        over = beyond > 0
        if over.any():
            ends = pd.DatetimeIndex(
                [e + pd.offsets.BDay(int(b)) if o else e
                 for e, b, o in zip(ends, beyond, over)]
            )
        return pd.Series(ends, index=idx)
    # Holiday allowance counted in BUSINESS days (a calendar-day allowance can
    # land on a weekend and cover nothing): ceil(h/10) + 2 exceeds the US
    # market's densest holiday clusters (Thanksgiving / Christmas / New Year
    # fall within ~23 trading days; 5 holidays within any 60).
    allowance = int(math.ceil(h / 10.0)) + 2
    return pd.Series(idx + pd.offsets.BDay(h + allowance), index=idx)


def resolve_live_horizon(signal_id: str) -> int:
    """Resolve the single "live" horizon (of the 4 the backfill screen
    trains) used for the registry bridge for ``signal_id``. Settings are
    read fresh on every call (not cached at import time) so a runtime
    settings change takes effect without a process restart."""
    default = getattr(
        settings, "META_LABELING_BACKFILL_DEFAULT_HORIZON_DAYS", DEFAULT_LIVE_HORIZON_DAYS
    )
    overrides = getattr(settings, "META_LABELING_BACKFILL_LIVE_HORIZON_DAYS", {}) or {}
    return int(overrides.get(signal_id, default))


# >= 2 candidate configs so run_cpcv_evaluation's DSR/PBO measure genuine
# selection bias (n_trials > 1) rather than trivially collapsing to a
# single-candidate constant -- mirrors scripts/train_meta_labelers.py's own
# _CANDIDATE_PARAMS pattern.
_CANDIDATE_PARAMS: List[Dict[str, Any]] = [
    {"min_samples_leaf": 5},
    {"min_samples_leaf": 10},
    {"min_samples_leaf": 20},
]


def compute_backfill_cpcv_metrics(
    X: pd.DataFrame,
    signal_sign: pd.Series,
    target: pd.Series,
    dates: pd.Series,
    horizon_days: int,
    *,
    theta_c: float = 0.5,
    n_estimators: int = 100,
    max_depth: int = 4,
    random_state: int = 42,
    n_splits: int = 6,
    n_test_splits: int = 2,
    min_events: int = 100,
    trading_index: Optional[pd.DatetimeIndex] = None,
) -> Dict[str, Any]:
    """Run genuine CPCV over the backfill screen's (X, target) panel and
    derive DSR/PBO via ``validation.metrics.run_cpcv_evaluation`` -- the
    same validated primitive ``scripts/train_meta_labelers.py`` /
    ``scripts/train_lgbm.py`` call. Never reimplements DSR/PBO math.

    ``target`` is the binary "was the primary signal's direction correct at
    this horizon" label (1/0; ``ml/forecast_backfill.py::
    step_4_create_meta_targets``: ``sign(fwd_return) == sign(signal)``);
    ``signal_sign`` is the primary signal's own direction (+1/-1) for the same
    rows (accepted for interface stability; the outcome no longer needs it).
    Each fold's candidate classifiers predict P(correct); a position is taken
    when that probability clears ``theta_c``, and the realized per-event
    outcome is ``position * (2*target - 1)`` -- +1 when the taken trade's
    direction was right, -1 when wrong, 0 when not taken.

    ``target`` ALREADY encodes the direction: until 2026-11-18 the outcome
    was ``position * signal_sign * (2*target - 1)``, which re-applied the
    sign and scored every CORRECT short as -1 and every WRONG short as +1.

    The events are aggregated to ONE observation per date (the mean outcome
    across that date's events) before CPCV, so the CPCV rows, the DSR sample
    count and ``freq=252`` describe one observation per trading date rather
    than many same-day events counted as separate days. The classifiers are
    still trained on the per-event rows of each fold's dates.

    Returns ``{"cpcv_dsr", "pbo", "mean_oos_sharpe", "selected_params"}``,
    each honestly ``None`` (never fabricated -- CONSTRAINT #4) when there are
    fewer than ``min_events`` rows or CPCV produces zero paths.
    ``selected_params`` is the DSR-selected candidate (one of
    ``_CANDIDATE_PARAMS``, as a dict): the only configuration these metrics
    describe, so the model registered against them must be refit with it
    (``fit_selected_backfill_model``; audit w295, 2026-11-30). ``mean_oos_max_dd`` is
    deliberately never included: this discrete +-1 outcome series isn't a
    compoundable capital-fraction return, matching the AFML path's own
    documented limitation (see that function's docstring for the full
    reasoning). Never raises.
    """
    empty = {"cpcv_dsr": None, "pbo": None, "mean_oos_sharpe": None, "selected_params": None}

    if X is None or len(X) < min_events:
        logger.warning(
            "compute_backfill_cpcv_metrics: only %d events (< %d) -- "
            "metrics stay null (honest).",
            0 if X is None else len(X), min_events,
        )
        return empty

    from sklearn.ensemble import RandomForestClassifier

    from validation.metrics import horizon_annualization_freq, run_cpcv_evaluation

    try:
        # Per-EVENT panel (one row per (date, ticker) event), keyed by a plain
        # repeated-date index. Kept for training: each fold's classifiers fit
        # on the events whose dates fall in that fold.
        date_index = pd.DatetimeIndex(pd.Series(dates).values)
        feat_cols = list(X.columns)
        X_events = pd.DataFrame(X.values, index=date_index, columns=feat_cols)
        y_events = pd.Series(pd.Series(target).values.astype(int), index=date_index)

        # Per-DATE outer frame handed to CombinatorialPurgedCV: one row per
        # unique date, so CPCV's blocks, the DSR sample count and freq=252
        # all count trading dates, not same-day events. y_outer (the date's
        # mean raw directional outcome) is only a row placeholder for the
        # splitter -- strategy_fn reads just the fold's dates from it.
        unique_dates = pd.DatetimeIndex(date_index.unique()).sort_values()
        events_per_date = pd.Series(1, index=date_index).groupby(level=0).sum()
        X_outer = pd.DataFrame(
            {"n_events": events_per_date.reindex(unique_dates).to_numpy()},
            index=unique_dates,
        )
        y_outer = (2 * y_events - 1).groupby(level=0).mean().reindex(unique_dates)
        # Label end = horizon_days TRADING days later (see
        # trading_day_event_ends; calendar days under-purged).
        t1 = trading_day_event_ends(unique_dates, horizon_days, trading_index)
        # Each per-date outcome is an h-trading-day result sampled every
        # ``step`` trading days (the median gap between event dates; 1 when
        # no calendar is given -- the conservative choice, smallest
        # effective T), so annualize with 252/h and deflate on T*step/h like
        # every other overlapping-horizon series (validation.metrics).
        step = 1.0
        if trading_index is not None and len(unique_dates) > 1:
            cal = pd.DatetimeIndex(trading_index).sort_values().unique()
            gaps = np.diff(cal.searchsorted(unique_dates))
            gaps = gaps[gaps > 0]
            if len(gaps):
                step = float(min(np.median(gaps), horizon_days))

        def _per_date_mean(values, idx) -> pd.Series:
            # One observation per date: the mean gated outcome across that
            # date's events (untaken events contribute 0).
            return pd.Series(values, index=idx).groupby(level=0).mean().sort_index()

        def strategy_fn(X_tr, y_tr, X_te, y_te):
            """Fit candidate RandomForestClassifiers on the fold's events;
            return genuinely independent IS/OOS per-date gated-outcome trials."""
            try:
                mask_tr = date_index.isin(pd.DatetimeIndex(X_tr.index))
                mask_te = date_index.isin(pd.DatetimeIndex(X_te.index))
                if int(mask_tr.sum()) < 30 or int(mask_te.sum()) < 8:
                    return []
                Xf_tr = X_events.loc[mask_tr, feat_cols]
                Xf_te = X_events.loc[mask_te, feat_cols]
                yv_tr = y_events.to_numpy()[mask_tr]
                yv_te = y_events.to_numpy()[mask_te]
                # target already means "the signal's direction was correct",
                # so a correct call (long OR short) is +1, a wrong one -1.
                outcome_tr = 2 * yv_tr - 1
                outcome_te = 2 * yv_te - 1

                trials: List[Dict[str, Any]] = []
                for params in _CANDIDATE_PARAMS:
                    clf = RandomForestClassifier(
                        n_estimators=n_estimators,
                        max_depth=max_depth,
                        random_state=random_state,
                        n_jobs=-1,
                        **params,
                    )
                    clf.fit(Xf_tr, yv_tr)
                    if len(clf.classes_) != 2:
                        continue
                    proba_tr = clf.predict_proba(Xf_tr)[:, 1]
                    proba_te = clf.predict_proba(Xf_te)[:, 1]
                    position_tr = (proba_tr >= theta_c).astype(int)
                    position_te = (proba_te >= theta_c).astype(int)
                    train_ret = _per_date_mean(position_tr * outcome_tr, date_index[mask_tr])
                    test_ret = _per_date_mean(position_te * outcome_te, date_index[mask_te])
                    trials.append({
                        "params": str(params),
                        "train_returns": train_ret,
                        "test_returns": test_ret,
                    })
                return trials
            except Exception as exc:  # dead-letter: a bad fold must not abort CPCV
                logger.debug("compute_backfill_cpcv_metrics fold strategy_fn failed: %s", exc)
                return []

        result = run_cpcv_evaluation(
            strategy_fn=strategy_fn,
            X=X_outer,
            y=y_outer,
            t1=t1,
            n_splits=n_splits,
            n_test_splits=n_test_splits,
            # One observation per event date, each an h-trading-day outcome.
            freq=horizon_annualization_freq(horizon_days) or 252,
            return_horizon_days=horizon_days,
            sampling_step_days=step,
        )
        if not result.get("paths"):
            logger.warning("compute_backfill_cpcv_metrics: CPCV produced no paths -- metrics stay null (honest).")
            return empty

        by_label = {str(p): dict(p) for p in _CANDIDATE_PARAMS}
        selected = by_label.get(result.get("selected_params"))
        if selected is None:
            # Metrics that cannot be tied to one fitted configuration cannot
            # back a registered model (fail closed).
            logger.warning(
                "compute_backfill_cpcv_metrics: CPCV did not report its selected "
                "candidate -- metrics stay null (honest)."
            )
            return empty

        return {
            "cpcv_dsr": float(result["dsr"]),
            "pbo": float(result["pbo"]),
            "mean_oos_sharpe": float(result["mean_oos_sharpe"]),
            "selected_params": selected,
        }
    except Exception as exc:
        logger.warning("compute_backfill_cpcv_metrics: cpcv evaluation failed: %s", exc)
        return empty


def fit_selected_backfill_model(
    X: pd.DataFrame,
    target: pd.Series,
    selected_params: Dict[str, Any],
    *,
    n_estimators: int = 100,
    max_depth: int = 4,
    random_state: int = 42,
) -> Tuple[Any, Dict[str, Any]]:
    """Refit the DSR-selected candidate on ALL of ``(X, target)``.

    ``compute_backfill_cpcv_metrics`` measures DSR/PBO on RandomForests built
    with ``n_estimators``/``max_depth``/``random_state`` plus one of
    ``_CANDIDATE_PARAMS`` (``min_samples_leaf`` 5/10/20). The model registered
    against those metrics must be that configuration, refit on all the data
    (the CPCV select-then-refit convention), not step 5's diagnostic
    ``clf_final`` (sklearn's default ``min_samples_leaf=1``, a configuration
    CPCV never evaluated: audit w295, 2026-11-30).

    Returns ``(fitted_model, hyperparameters)``; the hyperparameters are
    exactly the constructor arguments used, for the registry row.
    """
    from sklearn.ensemble import RandomForestClassifier

    hyperparameters: Dict[str, Any] = {
        "n_estimators": n_estimators,
        "max_depth": max_depth,
        "random_state": random_state,
        **dict(selected_params),
    }
    clf = RandomForestClassifier(n_jobs=-1, **hyperparameters)
    clf.fit(X, pd.Series(target).to_numpy().astype(int))
    return clf, hyperparameters


def register_backfill_model(
    signal_id: str,
    horizon_days: int,
    model: Any,
    feature_names: List[str],
    n_train: int,
    cpcv_result: Dict[str, Any],
    hyperparameters: Dict[str, Any],
    train_window: Dict[str, Any],
    registry_path: Optional[Any] = None,
) -> Tuple[bool, Optional[str]]:
    """Wrap ``model`` as a ``MetaLabeler`` and, if it passes the
    feature-compatibility gate, persist it under the ``backfill_meta_``
    prefix and update ``ml/registry.yaml``'s ``meta_labeler_backfill_<signal_id>``
    row via the SAME ``ml.registry_io.update_model_metrics`` the AFML path
    uses -- ``deployable`` is always re-derived from ``cpcv_dsr``/``pbo``
    there, never passed in, so the gate can never be spoofed from here.

    Returns ``(registered, skip_reason)``. Never raises (CONSTRAINT #6): any
    failure -- including an incompatible feature set -- returns
    ``(False, <reason>)`` without ever saving a pickle or touching the
    registry for a feature-incompatible model.
    """
    logger = logging.getLogger(__name__)

    try:
        from ml.meta_bootstrap import check_feature_compatibility

        is_compat, missing = check_feature_compatibility(feature_names)
        if not is_compat:
            return False, f"incompatible_features_missing_{','.join(missing) or 'none_recorded'}"

        from path_confinement import is_confined

        from ml.meta_labeling import MetaLabeler, _MODELS_DIR

        labeler = MetaLabeler.from_fitted(
            signal_id=signal_id,
            model=model,
            feature_names=feature_names,
            n_train_samples=n_train,
            trained_at=datetime.now(timezone.utc),
        )

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        filename = f"backfill_meta_{signal_id}_{horizon_days}d_{stamp}.pkl"
        filepath = (_MODELS_DIR / filename).resolve()
        if not is_confined(filepath, _MODELS_DIR.resolve()):
            raise ValueError(f"Refusing to write model artifact outside {_MODELS_DIR}: {filepath}")
        labeler.save(filepath)

        from ml.registry_io import update_model_metrics

        try:
            update_model_metrics(
                model_key=f"meta_labeler_backfill_{signal_id}",
                trained_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                cpcv_dsr=cpcv_result.get("cpcv_dsr"),
                pbo=cpcv_result.get("pbo"),
                n_train=n_train,
                path=registry_path,
                artifact_file=filename,
                hyperparameters=hyperparameters,
                train_window=train_window,
                features=feature_names,
                cpcv_mean_oos_sharpe=cpcv_result.get("mean_oos_sharpe"),
                cpcv_mean_oos_max_dd=None,
            )
        except Exception:
            # sw074 (2026-11): the pickle was saved first, so a failed row
            # update left an unvalidated newest pickle next to the previous
            # run's deployable verdict. Remove it; meta_bootstrap also checks
            # the row's artifact_file against the pickle it loads.
            try:
                filepath.unlink()
            except OSError as unlink_exc:
                logger.warning(
                    "register_backfill_model: registry update failed and the new "
                    "pickle %s could not be removed (%s); meta_bootstrap's "
                    "artifact_file check still keeps it from registering.",
                    filepath, unlink_exc,
                )
            raise
        return True, None
    except Exception as exc:
        logger.warning(
            "register_backfill_model: failed to register backfill model for %r: %s",
            signal_id, exc,
        )
        return False, str(exc)

