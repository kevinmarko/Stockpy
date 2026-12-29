# Model champion/challenger check: implementation plan

Branch: `model-champion-challenger-check`. Tier: "Everything else" (ML training and the
registry that the live sizing gates read), so this plan is reviewed before code.

Asked for by the operator on 2026-12-29 ("Build the check"), after the trading bible's
"What to retrain, update or retire" section noted that a retrain replaces the live model
with no comparison.

## 0. Dependency check

- `scripts/train_lgbm.py::run_training` and `scripts/train_meta_labelers.py::train_signal`
  are the only writers of new `lgbm_<date>.pkl` / `meta_<signal>_<date>.pkl` files in the
  models dir, and of the `lgbm_ranker` / `meta_labeler_<signal>` registry rows.
  `scripts/retrain_models.py::retrain_all` (monthly launchd job) calls both.
- The runtime loaders (`LGBMCrossSectionalRanker.load_latest`, `MetaLabeler.load_latest`)
  pick the newest dated pickle in the models dir (`ml/models/base.py::latest_dated_pickle`,
  not recursive). `pilots/models.py` also globs that dir non-recursively.
- `ml/meta_bootstrap.py::_is_deployable` trusts a row's `deployable` only when its
  `artifact_file` names the loaded pickle. `signals/lgbm_ranker.py` stays neutral unless the
  row is deployable.
- The gate itself (`ml/registry_io.py::compute_deployable`, DSR > 0.95 and PBO < 0.50) is
  unchanged.
- `ml/forecast_backfill.py` writes `meta_labeler_backfill_*` rows through its own path; it is
  out of scope (named in the docs as a follow-up).

## 1. Today

A retrain saves the new pickle under today's date, so it becomes the live model at once, and
overwrites the registry row with its own metrics. A new model that measures worse than the
one it replaces still replaces it. Today neither `lgbm_ranker` nor the meta-labelers are
deployable, so nothing live changes yet; the check matters the first time a deployable model
exists and a later retrain comes out worse.

## 2. The rule (new module `ml/model_promotion.py`, pure functions)

`decide_promotion(champion_row, champion_artifact_exists, challenger_metrics, *, enabled,
dsr_tolerance, pbo_tolerance, force=False) -> PromotionDecision(promote: bool, reason: str,
details: dict)`, applied in this order:

1. `force` or the check switched off: promote.
2. No champion: the row has no `artifact_file`, or that file is not in the models dir, or
   the row has neither metric. Promote.
3. Challenger CPCV could not run (DSR or PBO is None) while the champion has both: keep the
   champion. An unmeasured model never replaces a measured one (CONSTRAINT #4).
4. Deployability first: challenger deployable and champion not, promote; champion deployable
   and challenger not, keep.
5. Same deployability: keep the champion only if the challenger is clearly worse, that is its
   DSR is lower by more than `dsr_tolerance` (default 0.05) or its PBO is higher by more than
   `pbo_tolerance` (default 0.10). Otherwise promote, because a model that measures about the
   same and has seen newer data is the better one to run.

Non-finite metrics count as None (NaN never passes a comparison).

What the comparison is and is not: both numbers are honest out-of-sample CPCV estimates of the
same training recipe, but on different training windows (the challenger's is longer). It is
not a head-to-head on identical dates. That needs a frozen holdout the trainers do not have
yet; it is named in the docs as the follow-up, not built here.

## 3. What happens on each outcome

- Promote: unchanged behavior. Pickle saved under the dated name in the models dir, registry
  row updated.
- Keep: the challenger pickle is saved to `<models_dir>/challengers/<same file name>` (the
  loaders and `pilots/models.py` never look there), and the registry row is left untouched, so
  its metrics keep describing the live artifact and `meta_bootstrap`'s artifact check stays
  consistent.
- Every decision, either way, appends one JSON line to `<models_dir>/promotion_log.jsonl`:
  timestamp, model key, promote or keep, reason, champion and challenger artifact names,
  DSR, PBO and deployable for each. Written with an append and a flush; a log failure is a
  warning and never stops the run.
- The meta-labeler trainer computes CPCV before saving (today it saves first), so the
  decision is known before a file lands in the live dir.
- `run_training` returns a `promotion` dict in its summary; `retrain_all` logs it and
  `_print_summary` prints "kept current model" or "promoted" per model.
- A kept champion's `trained_date` does not move, so `pilots/models.py` will still flag it as
  due for retraining. That is true (the live model is old) and is documented.

## 4. Settings (ship on, per the default-value policy)

- `ML_CHAMPION_CHALLENGER_ENABLED: bool = True`
- `ML_PROMOTION_DSR_TOLERANCE: float = 0.05` (ge 0)
- `ML_PROMOTION_PBO_TOLERANCE: float = 0.10` (ge 0)

Not dangerous keys (paper and research models only; the deployability gate is untouched).
CLI: `--force-promote` on `scripts/train_lgbm.py` and `scripts/train_meta_labelers.py` for an
operator who wants a challenger live anyway; `retrain_models.py` never forces.

## 5. Tests

- `tests/test_model_promotion.py`: every branch of the rule, NaN handling, tolerances at
  their edges, force and the off switch, the log line's fields and a failing log path.
- `tests/test_train_lgbm.py`, `tests/test_train_meta_labelers.py`: with a deployable champion
  in a tmp registry and models dir, a worse challenger lands in `challengers/`, the row and the
  live pickle stay byte-identical, and the log records "keep"; a better one is promoted as
  before; no champion promotes as before. Existing tests keep passing.
- `tests/test_retrain_models.py`: the summary shows the decision.
- Settings census tests for the three new fields.

Gate: targeted tests, then `make local-ci ARGS="--profile quick"`.

## 6. Documentation

- `docs/architecture/ml-and-reports.md`: new bullet for the check (rule, files, settings,
  limits, the frozen-holdout follow-up).
- `ml/registry.yaml` header and `ml/registry_io.py::_REGISTRY_HEADER`: one line saying a row
  changes only when a retrain is promoted. (Pinned together by
  `tests/test_registry_yaml_comment_preservation.py`.)
- `docs/RUNBOOK.md`: how to read `promotion_log.jsonl` and use `--force-promote`.
- `docs/FEATURE_TIER_HISTORY.md`: dated entry.
- CLAUDE.md/AGENTS.md: no rule changes, so untouched.

## AGENT HANDOFF NOTES

- Defaults that change paper behavior: none today (no model is deployable). New default-on
  setting: `ML_CHAMPION_CHALLENGER_ENABLED`.
- Merge is the operator's call; nobody has approved it.
