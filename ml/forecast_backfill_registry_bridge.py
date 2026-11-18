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
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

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

    Returns ``{"cpcv_dsr", "pbo", "mean_oos_sharpe"}``, each honestly
    ``None`` (never fabricated -- CONSTRAINT #4) when there are fewer than
    ``min_events`` rows or CPCV produces zero paths. ``mean_oos_max_dd`` is
    deliberately never included: this discrete +-1 outcome series isn't a
    compoundable capital-fraction return, matching the AFML path's own
    documented limitation (see that function's docstring for the full
    reasoning). Never raises.
    """
    empty = {"cpcv_dsr": None, "pbo": None, "mean_oos_sharpe": None}

    if X is None or len(X) < min_events:
        logger.warning(
            "compute_backfill_cpcv_metrics: only %d events (< %d) -- "
            "metrics stay null (honest).",
            0 if X is None else len(X), min_events,
        )
        return empty

    from sklearn.ensemble import RandomForestClassifier

    from validation.metrics import run_cpcv_evaluation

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
        t1 = pd.Series(unique_dates + pd.Timedelta(days=horizon_days), index=unique_dates)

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
            # One observation per trading date (see the aggregation above).
            freq=252,
        )
        if not result.get("paths"):
            logger.warning("compute_backfill_cpcv_metrics: CPCV produced no paths -- metrics stay null (honest).")
            return empty

        return {
            "cpcv_dsr": float(result["dsr"]),
            "pbo": float(result["pbo"]),
            "mean_oos_sharpe": float(result["mean_oos_sharpe"]),
        }
    except Exception as exc:
        logger.warning("compute_backfill_cpcv_metrics: cpcv evaluation failed: %s", exc)
        return empty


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
            return False, f"incompatible_features_missing_{','.join(missing)}"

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
        return True, None
    except Exception as exc:
        logger.warning(
            "register_backfill_model: failed to register backfill model for %r: %s",
            signal_id, exc,
        )
        return False, str(exc)
