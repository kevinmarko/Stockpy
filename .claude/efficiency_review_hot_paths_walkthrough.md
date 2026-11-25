# Efficiency review of the hot data paths: walkthrough (2026-11-25)

Plan, task list and measurements: `.claude/efficiency_review_2026_11_findings.md`
(the findings file doubled as the implementation plan; each fix is one commit).

## What changed

1. `data/paper_account_store.py`: `_READ_INDEX_DDL` + `_ensure_read_indexes()` (write
   mode, after `_ensure_account_exists` so a legacy `paper_orders` already has
   `strategy_id`). `has_any_open_position` selects `PaperPosition.symbol`.
2. `processing_engine.py`: `PreparedBenchmark`, `benchmark_return_over_window` accepts
   it; `calculate_technical_metrics` builds SPY once; `_log_fundamentals_breakdown`
   splits #1420's step-timer `fundamental` phase (no second technical timer). `research_engine.py`: `rs_series_by_date` lifted to
   module level, `calculate_relative_strength_momentum_slope(..., spy_by_date=None)`.
3. `data/historical_store.py`: `_SESSIONS_CACHE` memo inside `_nyse_sessions`
   (`reset_nyse_sessions_cache()` for tests), registered in
   `tests/_process_global_caches.py`.

## Defaults changed

None. No setting added; no paper or live trading behavior changed. The only visible
difference is one new INFO log line per processing step.

## Verification

Targeted tests per commit, then the full `make local-ci` (the change touches
`tests/_process_global_caches.py`, shared test infrastructure). Results are in the PR.
