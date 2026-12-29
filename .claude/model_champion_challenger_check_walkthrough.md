# Model champion/challenger check: walkthrough

## Why

A retrain saved the new pickle under today's date, so `<Class>.load_latest()` picked it at once, and it
overwrote the registry row with its own metrics. A model that measured worse than the one it replaced still
replaced it. Asked for by the operator on 2026-12-29 ("Build the check"); plan approved the same day.

## What changed

- `ml/model_promotion.py` (new, pure): `decide_promotion()` applies the rule; `evaluate()` reads the champion
  row and checks its pickle is in the models dir; `challenger_path()`; `append_promotion_log()` (never raises);
  `describe()`.
- Rule, first match wins: force / check off -> promote; no champion (no `artifact_file`, pickle missing, or a
  metric unmeasured) -> promote; challenger unmeasured -> keep; only one side deployable -> that side;
  otherwise keep only if the challenger's DSR drops by more than 0.05 or PBO rises by more than 0.10.
  Non-finite numbers count as unmeasured; a bad tolerance means 0 (strictest).
- `scripts/train_lgbm.py::run_training`: decides before saving. A loser goes to `challengers/`, the row is
  untouched. A run that trains nothing while a measured champion is live writes nothing (before, it nulled the
  row while the old pickle stayed live). Summary gains `promoted` and `promotion`.
- `scripts/train_meta_labelers.py::train_signal`: CPCV now runs before the save; the check applies when the run
  updates the registry. A loser's path (under `challengers/`) is returned.
- `scripts/retrain_models.py`: `ModelResult.promoted`; the summary prints the outcome per model.
- Settings (default on): `ML_CHAMPION_CHALLENGER_ENABLED`, `ML_PROMOTION_DSR_TOLERANCE`, `ML_PROMOTION_PBO_TOLERANCE`.
- Docs: `docs/architecture/ml-and-reports.md`, registry header (+ `_REGISTRY_HEADER`), RUNBOOK §3.42,
  FEATURE_TIER_HISTORY.

## Why the loser goes to a subfolder

`ml/models/base.py::latest_dated_pickle` and `pilots/models.py` list the models dir non-recursively, so a file
under `challengers/` can never be loaded live or confuse the model screen. Leaving the row untouched keeps
`ml/meta_bootstrap.py`'s artifact check (row `artifact_file` must name the loaded pickle) consistent.

## Limits

Both scores are honest out-of-sample CPCV estimates of the same recipe over different training windows, not a
head-to-head on identical dates. The backfill meta-labelers are not checked. A kept champion's `trained_date`
does not move, so the model screen keeps calling it due for retraining (true: the live model is old).

## Effect today

None on paper or live trading: no model passes the deployability gate, and `signals/lgbm_ranker.py` and
`ml/meta_bootstrap.py` ignore non-deployable models.
