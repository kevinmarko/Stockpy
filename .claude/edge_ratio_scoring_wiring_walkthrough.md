# Edge Ratio scoring wiring — walkthrough

## Problem
Daemon review round 3 (#1283): the realized MFE/MAE Edge Ratio never reached scoring.
`StrategyEvalStep` set `Edge Ratio` to NaN before scoring and the real value was computed
only afterwards by `EvaluationEngine.evaluate_portfolio()` for display. The advisory /
live-queue path passed NaN on purpose to match. So `signals/edge_garch.py` (weight 35)
never scored its ±15 "mathematical edge" half, and the MetaLabeler saw 0.

## Change
1. `evaluation_engine.py::scoring_edge_ratios(closed_trades, bars_by_symbol, *, min_trades, lookback_trades)`
   — per symbol, `mean(MFE)/mean(MAE)` over the last `lookback_trades` closed trades whose
   exit is at or before the symbol's last bar, each measured entry..exit with the existing
   `_hold_period_bars` / `_excursions` / `_edge_ratio_from` helpers (same metric as
   `calculate_edge_ratio`). NaN (omitted) with fewer than `min_trades` measurable trades or
   mean MAE < 1e-12. Per-symbol failures drop only that symbol.
2. Settings `EDGE_RATIO_SCORING_MIN_TRADES=3`, `EDGE_RATIO_SCORING_LOOKBACK_TRADES=20`
   (tunables; GUI-writable via `shared/env_io.py`).
3. `pipeline/advisory_inputs.py::build_scoring_edge_ratio_map(bars, store)` — the one wrapper
   both paths call; reads the ledger via `sizing.kelly.cached_closed_trades`.
4. Paper: `StrategyEvalStep` maps it into `dashboard_df['Edge Ratio']` before
   `_build_scoring_inputs`, and the per-ticker fallback's `edge_ratio_val` uses it.
   `evaluate_portfolio()` still overwrites the column afterwards with the display value.
5. Live queue: `build_context_extras` exports `context_extras["edge_ratio_scoring"]`;
   `engine/advisory.py::evaluate` scores it via `_scoring_edge_ratio` (NaN on a synthetic bar).

## Notes / limits
- Ledger = `transactions_store` `trades`, unfiltered by strategy (same table production Kelly reads).
- The advisory overlay's `build_context_extras` runs outside its `sizing_cycle_cache()` block,
  so the advisory side makes one extra closed-trades read per cycle (not per symbol).
- `api/metrics_api.py`'s per-module breakdown has no ledger and keeps NaN.
- Daily-bar limitation inherited from `_hold_period_bars`: the entry/exit-day bars' High/Low
  cover the whole session.
- MetaLabeler: `edge_ratio` is in `LIVE_ROW_FEATURE_WHITELIST` only (not a training feature in `ml/`).
- Goldens unchanged: the frozen ledger has one closed MSFT trade (< 3).

## Verification
- `tests/test_edge_ratio_scoring_inputs.py` (21 tests incl. perturbation), extended
  `tests/test_strategy_eval_scoring_path_parity.py`, `tests/test_live_queue_scoring_parity_phase1.py`,
  `tests/test_daemon_advisory_shadow_equivalence.py`.
- `make local-ci` — see the PR.
