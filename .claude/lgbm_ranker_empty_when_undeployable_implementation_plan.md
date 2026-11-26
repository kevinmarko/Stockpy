# lgbm_ranker: leave lgbm_scores empty when nothing was measured (sweep P7) — implementation plan

Branch `lgbm-ranker-empty-when-undeployable` from `origin/main` @ 618d41db. Operator request (this
session): "fix P7 so lgbm leaves the dict empty". Source: `.claude/bug_sweep_signals_2026_11_findings.md`
row P7.

## Problem
`LGBMRankerSignal.pre_compute` writes a placeholder rank `0.5` for every ticker when it measured nothing
(not deployable, which is the shipped default; no model; feature build failed; predict failed). The dict
is meant to hold model output, so these fabricated ranks look like measurements to anything that reads
`context.lgbm_scores` / `context_extras["lgbm_scores"]` (CONSTRAINT #4). A NaN predicted rank is kept too.

## Change
- Every no-measurement branch leaves `context.lgbm_scores = {}`; the predict branch keeps only finite
  ranks, so the dict holds exactly the tickers in `_measured_tickers`.
- `compute()` already defaults a missing ticker to rank 0.5 -> score 0.0, explanation
  "LGBM cross-sectional rank=0.500", confidence 1.0: **per-ticker output is unchanged**, so final scores
  are bit-identical. `is_missing_input` is unchanged (it reads `_measured_tickers`).

## Consumers checked
`pipeline/production_steps.py::_scoring_context_extras` and `pipeline/advisory_inputs.py` pass the dict
through; `ml/forecast_backfill.py` has only a comment about the old fallback keying (updated);
`api/metrics_api.py` never runs pre_compute; Pilots read score components, not the dict. Nothing reads
the values except `compute()`.

## Tests / docs / verify
New `tests/test_lgbm_ranker_empty_scores.py` (fails on main); update the two tests in
`tests/test_lgbm_ranker_signal.py` that pinned `{AAPL: 0.5, MSFT: 0.5}`. Docs: `docs/signals/lgbm_ranker.md`
failure-mode table, `docs/known_issues/lgbm_ranker_placeholder_scores_2026_11.md` + README row, findings
file P7 follow-up. Fixture sha256 vs main (`58322474…` aggregate, includes lgbm's per-ticker output under
the registry's real deployable=false). Targeted tests + `local_ci.py --profile quick`. Draft PR.
