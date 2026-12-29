# Model champion/challenger check: task tracker

- [x] Install the project's packages in the cloud session (operator's yes, 2026-12-29)
- [x] Read how models are trained, saved, loaded and gated today
- [x] Write the plan (`model_champion_challenger_check_implementation_plan.md`); operator approved it ("Build it this way", 2026-12-29)
- [x] `ml/model_promotion.py`: the rule, registry/artifact helpers, challenger path, JSONL log
- [x] Settings: `ML_CHAMPION_CHALLENGER_ENABLED` (on), `ML_PROMOTION_DSR_TOLERANCE` (0.05), `ML_PROMOTION_PBO_TOLERANCE` (0.10)
- [x] Wire into `scripts/train_lgbm.py::run_training` (+ `--force-promote`)
- [x] Wire into `scripts/train_meta_labelers.py::train_signal` (CPCV moved before save; + `--force-promote`)
- [x] `scripts/retrain_models.py`: `ModelResult.promoted`, summary line
- [x] Tests: `tests/test_model_promotion.py`, `TestChampionChallenger`, `TestMetaChampionChallenger`, retrain report test
- [x] Docs: architecture bullet, registry header line, RUNBOOK §3.42, FEATURE_TIER_HISTORY entry
- [x] Targeted tests + `make local-ci ARGS="--profile quick"`
- [ ] Operator merges (not approved yet)

Follow-up, not built: a frozen holdout so champion and challenger can be scored on the same dates;
the same check for `ml/forecast_backfill.py`'s `meta_labeler_backfill_*` rows.
