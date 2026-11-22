# Edge Ratio reaches scoring (pre-scoring, lookahead-free)

## Context
Daemon review round 3 (#1283) found the realized MFE/MAE Edge Ratio never reaches scoring:
- `StrategyEvalStep` (`pipeline/production_steps.py` ~L3244) sets `dashboard_df['Edge Ratio'] = NaN` before scoring; `_build_scoring_inputs` (~L340) reads that column into `vec_df['edge_ratio']`, and the per-row `edge_ratio_val` (~L3393) is NaN too. The real value comes later from `EvaluationEngine.evaluate_portfolio()` — display only.
- `engine/advisory.py::security_inputs_from_technicals` hard-codes `edge_ratio: nan` (live Robinhood queue path), to keep parity.
- So `signals/edge_garch.py` (weight 35) never scores its ±15 "mathematical edge" half (needs `edge_ratio > 0`), and the MetaLabeler sees 0 at inference.

Goal: a per-symbol Edge Ratio from **past closed trades only**, computed once per cycle before scoring and fed identically to the paper pipeline and the advisory/live-queue path. Fewer trades than the minimum → NaN (CONSTRAINT #4). This is a scoring change for paper AND the real-money queue (queue mode `primary`), so the PR needs operator sign-off before merge.

## Design

### 1. One pure helper (single source of truth)
`evaluation_engine.py` — new module-level function
`scoring_edge_ratios(closed_trades: pd.DataFrame, bars_by_symbol: Mapping[str, pd.DataFrame], *, min_trades: int, lookback_trades: int) -> Dict[str, float]`
- Reuses `EvaluationEngine._hold_period_bars`, `_normalize_trade_side`, `_excursions`, `_edge_ratio_from` (same alignment + side rules as `calculate_edge_ratio`/`evaluate_portfolio`, so it is the same metric).
- Per symbol: `as_of` = that symbol's last bar date. Keep only trades with a non-null `exit_ts` whose NY session exit date ≤ `as_of`; sort by exit, take the last `lookback_trades`. Each trade's MFE/MAE is measured on bars sliced entry..exit only — no bar after a trade's exit and no trade after `as_of` is ever read.
- Aggregate: `mean(MFE) / mean(MAE)` over trades with finite MFE and MAE (Sweeney's multi-trade edge ratio; one big trade can't dominate the way a ratio-of-latest does). NaN when valid trades < `min_trades`, mean MAE < 1e-12, or anything fails. Per-symbol try/except → NaN for that symbol only (CONSTRAINT #6). No `iterrows` (groupby + `to_dict('records')`).
- Symbols absent from the result = NaN downstream.

### 2. Settings (tunables, ship on — default-value policy)
`settings.py`: `EDGE_RATIO_SCORING_MIN_TRADES: int = 3` (≥1), `EDGE_RATIO_SCORING_LOOKBACK_TRADES: int = 20` (≥1). Regenerate the settings census/liveness docs with their `--write` scripts.

### 3. Shared wrapper that uses the cycle cache
`pipeline/advisory_inputs.py::build_scoring_edge_ratio_map(bars_dict, store) -> Dict[str, float]` — reads `sizing.kelly.cached_closed_trades(store)` once (both callers already run inside `sizing_cycle_cache()`: `StrategyEvalStep.run` via `_in_sizing_cycle_cache`, `AdvisoryOverlayStep` at ~L4132 — I'll move the `build_context_extras` call inside that block if it's outside), then calls the helper with the settings. Any failure → `{}` + debug log. Ledger = `transactions_store` `trades`, unfiltered by strategy, same as production Kelly (disclosed in the doc).

### 4. Paper pipeline wiring (`pipeline/production_steps.py`, StrategyEvalStep)
- Replace the `MISSING_EDGE_RATIO` blanket assignment with the map: `ctx.dashboard_df['Edge Ratio'] = Symbol.map(edge_map)` (NaN default), using `ctx.tech_raw` and the step's `StrategyEngine.transactions_store`. Synthetic cycles: still compute (scoring isn't a write), nothing new is persisted.
- `edge_ratio_val` = `edge_map.get(ticker, NaN)` so `eval_results` carries the scored value; `evaluate_portfolio()` still overwrites the *display* column with its latest-trade value afterward (display semantics unchanged — the edge_garch explainer note shows the scored number). Update the stale comments.

### 5. Advisory / live-queue wiring (`engine/advisory.py`, `pipeline/advisory_inputs.py`)
- `build_context_extras` adds `extras["edge_ratio_scoring"] = build_scoring_edge_ratio_map(bars_dict, _get_transactions_store())`.
- `evaluate()` overrides the `edge_ratio` kwarg with `context_extras["edge_ratio_scoring"].get(symbol, nan)`; `security_inputs_from_technicals` keeps NaN (it has no trade data; `api/metrics_api.py` breakdown stays NaN — disclosed). Synthetic-input path keeps nulling it. Update docstrings ("reason F" note stays; the "unmeasured like the pipeline" text changes).
- Both paths then score from the same ledger + same bars → parity.

### 6. MetaLabeler
`edge_ratio` is in `ml/meta_bootstrap.py::LIVE_ROW_FEATURE_WHITELIST`; it is not a training feature in `ml/` today, so no train/infer shift — I'll confirm during implementation and say so in the PR.

## Tests
- New `tests/test_edge_ratio_scoring_inputs.py`: mean-MFE/mean-MAE math; short side; < min_trades → NaN; MAE≈0 → NaN; open trades ignored; **perturbation**: mutate bars after the last exit and add trades exiting after `as_of` → bit-identical result; one `closed_trades_df()` call for N symbols inside `sizing_cycle_cache`; edge_garch scores +15/−15 through StrategyEvalStep when the ledger has enough trades.
- Update `tests/test_live_queue_scoring_parity_phase1.py`, `tests/test_strategy_eval_scoring_path_parity.py`, `tests/test_daemon_advisory_shadow_equivalence.py`: a symbol with ≥3 closed trades gets the same edge_ratio and the same score on both paths; a symbol without stays NaN on both.
- Fix any existing test that pins "edge_ratio is always NaN" (e.g. advisory input mapping tests).

## Docs
- `docs/signals/edge_garch.md`: Edge Ratio input now live — source, aggregation, min trades, lookahead guarantee, NaN behavior, settings.
- `docs/architecture/signal-engines.md` / `orchestration-entrypoints.md` (advisory) short notes; `docs/architecture/testing.md` index entry.
- `.claude/edge_ratio_scoring_wiring_{implementation_plan,task,walkthrough}.md`. CLAUDE.md unchanged.

## Verification
- Targeted pytest for the new + updated test files, `tests/test_evaluation_engine*.py`, `tests/test_settings*` census tests.
- `make local-ci` (one full suite at a time — 16 GB Mac), table pasted into the PR.
- PR (branch `edge-ratio-pre-scoring`) states: scoring change for paper + live queue, new defaults (min 3 / lookback 20), expected effect today (most symbols NaN until they accrue 3 closed trades). **Not merged without the operator's sign-off.**
