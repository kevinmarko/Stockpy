# lgbm_ranker filled lgbm_scores with placeholder ranks (2026-11)

**Status:** Fixed 2026-11-26 (branch `lgbm-ranker-empty-when-undeployable`). Signals sweep **P7**
(`.claude/bug_sweep_signals_2026_11_findings.md`). Severity S4. **No score changes**: the module's
weight is 0.0 and its per-ticker output is unchanged.

## Symptom
When `LGBMRankerSignal.pre_compute` measured nothing, it wrote a rank of `0.5` for **every** ticker
into `context.lgbm_scores`. "Measured nothing" means any of these:
- the model is not deployable per `ml/registry.yaml` (the shipped default, so this happened every cycle);
- no persisted model exists;
- the feature build failed;
- `predict_score` failed.

A NaN rank from a real predict was kept as well. The dict is supposed to hold model output, so anything
reading `context.lgbm_scores` or `context_extras["lgbm_scores"]` saw a full cross-section of
plausible-looking ranks that no model produced (CONSTRAINT #4).

What actually consumed them: `compute()`, which maps 0.5 to a 0.0 score. #1433 had already kept those
rows out of the IC panel through `is_missing_input`. The sweep noted the dynamic-weights IC was not
biased, because a constant cross-section makes `_rank_ic_rows` mark the day undefined. The harm was
the dict itself, which looked like model output.

## Fix
- Every no-measurement branch leaves `context.lgbm_scores = {}`.
- The predict branch keeps only finite ranks, so the dict's keys are exactly `_measured_tickers`.

`compute()` already defaulted a missing ticker to rank 0.5, so every ticker still gets score 0.0,
confidence 1.0 and the explanation "LGBM cross-sectional rank=0.500", byte for byte. `is_missing_input`
is unchanged.

## Consumers checked
- `pipeline/production_steps.py::_scoring_context_extras` and `pipeline/advisory_inputs.py` pass the
  dict through unchanged.
- `api/metrics_api.py` never runs `pre_compute`.
- The Pilots read module score components, not the dict.
- `ml/forecast_backfill.py` had a comment describing the old fallback, now updated.

Nothing else reads the values.

## Verification
- `tests/test_lgbm_ranker_empty_scores.py`: 7 tests, 6 fail on `origin/main` @ 618d41db. The seventh
  checks that measured ranks still score as before.
- `tests/test_lgbm_ranker_signal.py`: its two tests that pinned `{AAPL: 0.5, MSFT: 0.5}` now expect `{}`.
- The signals-sweep fixture hashes the same on main and on the branch (aggregate `58322474…`). Its
  hash includes lgbm_ranker's per-ticker output under the real `deployable: false` registry.
