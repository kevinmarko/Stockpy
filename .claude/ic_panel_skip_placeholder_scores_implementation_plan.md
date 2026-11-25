# IC panel: skip placeholder module scores — implementation plan

Branch `ic-panel-skip-placeholder-scores`. Backlog items A2 + A3 (improvement backlog 2026-11),
signals sweep findings O1/P7. Approved by the operator's coordinating session as the brief for this
wave (no plan-mode review: nobody is watching).

## Problem
When a module's input is missing it returns a finite neutral `score=0.0` (lgbm_ranker: rank 0.5,
mapped to 0.0). `pipeline/production_steps.py::_module_score_rows` writes every finite score into
`signal_module_scores_daily`, and `signals/dynamic_weights.py::_rank_ic_rows` ranks those 0.0s as
real scores. Sweep probe: a live IC fell from 0.276 to 0.210.

## Fix (smallest that works)
1. `signals/base.py`: `SignalModule.is_missing_input(ticker, output) -> bool`, default `False`
   (no known marker: keep the row, as today). Read only by `_module_score_rows`; never by scoring.
2. Each module with a finite-0.0 missing-input branch answers from its own marker, with no change to
   any score, confidence or explanation it emits:
   - confidence 0.0 is unique to the missing branch: `macro_regime` (no macro),
     `timeseries_momentum`, `rsi2_mean_reversion`;
   - confidence 0.0 is NOT unique (confidence = |score|, so a real 0.0 also has it): the reason
     string is the marker: `cross_sectional_momentum`, `multifactor` (3 branches),
     `sector_quality_rank`;
   - reason constant: `graham_value`, `dividend_quality` (two), `forecast_alignment`;
   - no marker in the output at all: `lgbm_ranker` (records which tickers a real model predicted
     this cycle) and `news_catalyst` (re-reads the same per-cycle state `compute()` uses).
3. `_module_score_rows` drops outputs whose module says `is_missing_input`; a raising hook drops
   the row (an honest gap, CONSTRAINT #4) and logs; never raises (CONSTRAINT #6).

## Not changed
Aggregation, final scores (proved bit-identical by a test), weights, settings defaults, execution.

## Tests
- `tests/test_ic_panel_placeholder_scores.py`: per-module placeholder vs real-0.0; panel write keeps a
  real 0.0 and drops a placeholder; aggregate_vectorized final scores identical with the hook
  present vs forced off.
- Existing: `tests/test_dynamic_signal_weights_*.py`, `tests/test_lgbm_ranker_signal.py`,
  `tests/test_module_sleeves.py`, `tests/test_production_steps_*.py`, each touched module's tests.

## Docs
`docs/known_issues/ic_panel_placeholder_scores_2026_11.md` + row in `docs/known_issues/README.md`.
No CLAUDE.md rule changes.
