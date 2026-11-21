# MetaLabeler.load_latest picked per-horizon pickles (2026-11)

**Status: fixed in code (2026-11-21, worktree change, awaiting PR/merge). Live after the next daemon restart.**

## Symptom
`ml/meta_bootstrap.py::bootstrap_meta_registry` logged a WARNING every cycle for
`timeseries_momentum` and `cross_sectional_momentum`:
`failed to load meta-labeler ... Loaded object is not MetaLabeler: RandomForestClassifier`.
The real meta-labeler was never registered (signal stayed at P=1.0 - the strict no-op, so no
wrong trade, but the model was silently unused).

## Root cause
`MetaLabeler.load_latest(signal_id, prefix="meta")` did
`sorted(_MODELS_DIR.glob(f"{prefix}_{signal_id}_*.pkl"))[-1]`. The models dir
(`LOCAL_DATA_ROOT/ml_models`) holds dated `MetaLabeler.save()` pickles
(`meta_<id>_<YYYYMMDD>.pkl`) **and** per-horizon files `meta_<id>_{5,10,30,60,90}d.pkl`
(also `meta_TSMOM_<N>d.pkl`) that unpickle to a bare sklearn `RandomForestClassifier`.
Lexically `..._90d.pkl` > `..._20260811.pkl`, so the horizon file won and `load()` raised
`TypeError`.

Who wrote the horizon files: an earlier `ml/forecast_backfill.py` wrote
`meta_<model_type>_<h>d.pkl` (still named in comments in `api/pilots_api.py` and the tests).
The current writer saves them as `backfill_diag_<model_type>_<h>d.pkl` (renamed for exactly this
prefix-collision class), so the `meta_*_<N>d.pkl` files on disk are leftovers of the old naming.
They were not deleted by this fix.

## Fix
`ml/models/base.py::latest_dated_pickle(directory, stem_prefix, allow_horizon_tag=False)`:
regex full-match of `<stem>_<YYYYMMDD>[_<HHMMSS>].pkl` (the optional time suffix is what
`forecast_backfill_registry_bridge` and existing tests write; the backfill prefix also allows
its `<N>d_` infix), newest by parsed (date, time) not name order, `None` when nothing matches
or the directory is unreadable, never raises for a stray name. Used by
`MetaLabeler.load_latest` and, same bug class (`lgbm_latest.pkl` sorts after any date),
`LGBMCrossSectionalRanker.load_latest`. As a side benefit, `signal_id="timeseries"` no longer
matches `meta_timeseries_momentum_*` files.

Tests: `tests/test_meta_labeler_load_latest_horizon_files.py` (mutation-checked: reverting the
glob makes 5 of 8 fail).

## Still open / not changed
- The newest dated `meta_timeseries_momentum_*.pkl` on the operator's machine is 2026-08-11;
  now that it loads it is subject to the registry `deployable` gate in `bootstrap_meta_registry`
  and may be stale - retraining (`scripts/train_meta_labelers.py`) is the operator's call.
- Stale `meta_<id>_<N>d.pkl` files can be removed by the operator; they are now ignored.
