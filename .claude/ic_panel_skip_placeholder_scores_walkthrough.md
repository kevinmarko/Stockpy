# IC panel: skip placeholder module scores — walkthrough

Branch `ic-panel-skip-placeholder-scores`. Plan: `.claude/ic_panel_skip_placeholder_scores_implementation_plan.md`.
Write-up: `docs/known_issues/ic_panel_placeholder_scores_2026_11.md`.

## What was wrong
`_module_score_rows` (pipeline/production_steps.py) recorded every finite per-module score. Modules
whose input is missing return a finite neutral 0.0 (lgbm_ranker: rank 0.5 → 0.0), so the
`signal_module_scores_daily` panel and the dynamic-weights rank IC treated those placeholders as real
scores. The sweep reported an IC drop from 0.276 to 0.210 in a probe (not re-measured here: no live DB in
this container).

## Key finding while mapping the modules
`confidence == 0.0` cannot be the shared marker. In `cross_sectional_momentum`, `multifactor` and
`sector_quality_rank`, confidence is `|score|`, so a real median rank (score 0.0) also has confidence 0.0.
Each module therefore answers from its own branch, through a new `SignalModule.is_missing_input(ticker,
output)` hook (default `False`). See the table in the known-issue doc.

## Design choices
- **No output changes.** No score, confidence or explanation text changes. The reason strings moved into
  module constants that produce the same bytes. `lgbm_ranker` and `news_catalyst` have no marker in
  their output, so they answer from per-cycle instance state instead: lgbm records the tickers a real
  model predicted and resets that set at the top of every `pre_compute`; news uses the same helper
  `compute()` uses.
- **Hook placement in `signals/base.py`.** The hook sits *after* `compute_vectorized` because
  `tests/test_no_iterrows_in_core_engines.py` pins the base `.apply(axis=1)` fallback by line number
  (219).
- **Fail closed in the panel.** If a hook raises, that row is dropped and one warning is logged. The
  cycle never fails.

## Evidence
- Regression test `tests/test_ic_panel_placeholder_scores.py`: 15 failed on untouched `origin/main`
  (worktree run), 15 passed with the fix.
- Bit-identity: `test_final_scores_never_depend_on_the_hook`, plus a before/after sha256 of
  `aggregate_vectorized`'s full output on the fixture universe (`445d30cc…`, identical).
- Targeted: 36 files (the brief's dynamic-weights, lgbm and production_steps tests, plus each touched
  module's tests, module sleeves, registry, aggregator, no-iterrows): 757 passed.
- Quick local-ci gate: see the PR.

## Residual
Six threshold "points" modules (macd, aroon, rsi_extremes, relative_strength, sortino_drawdown,
edge_garch) return 0.0 for missing input with no distinguishing marker. They are left as they were and
disclosed in the doc.

## Effect
Dynamic weights learned from now on change. Live scores don't move while `DYNAMIC_SIGNAL_WEIGHTS_MODE`
is `shadow` (the default). Module paper sleeves no longer pick placeholder names. That is paper only.
