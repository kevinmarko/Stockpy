# Known issue (2026-11-17): the live Robinhood queue scored with a different model than the paper pipeline

**Status: Phase 1 fixed (live-queue inputs).** Reasons C (live-queue side), E, F,
G and H are fixed in `strategy_engine.py`, `engine/advisory.py`,
`pipeline/advisory_inputs.py` and `api/metrics_api.py`. Still open: reason A/A2
(the paper pipeline's 0.0 fills, plan Phase 2), reason B (price source, Phase
2.1), the StrategyEvalStep per-ticker fallback's missing context (C1, in
`pipeline/production_steps.py`), and D (latent meta-label path difference).
Plan: `.claude/scoring_parity_and_input_defaults_implementation_plan.md`.
Pinned by `tests/test_strategy_eval_scoring_path_parity.py` (reason codes) and
`tests/test_live_queue_scoring_parity_phase1.py` (one test per Phase 1 fix).

## What happened

Two code paths score each symbol with the same signal modules:

| Path | Builder | Decides |
|---|---|---|
| Paper pipeline | `StrategyEvalStep` → `vec_df` → `SignalAggregator.aggregate_vectorized` | `main_pipeline` paper trades (the feature-freeze count) |
| Live queue | `AdvisoryOverlayStep` → `engine/advisory.py::evaluate` → `StrategyEngine.evaluate_security` (per symbol) | `execution_queue.json` (Robinhood, `DAEMON_AGENTIC_QUEUE_MODE=primary` since 2026-10-12) |

`tests/test_vectorized_signal_parity.py` fed both aggregator entry points the
same row and context, so it never saw the two row builders, which is where
the paths differed. On the live queue, up to 50+ points of signal weight were
silently missing on every cycle:

| Code | Cause | Effect on the live queue |
|---|---|---|
| C | `evaluate_security`'s row had `ticker` but no `Symbol` | cross_sectional_momentum (15), multifactor (15), news_catalyst (10) and sector_quality_rank looked up `""` and scored 0, although the ranks were in `context_extras` |
| E | Step 4 computed technicals for one symbol without SPY | `RS vs SPY` NaN → relative_strength (10) neutral |
| F | Step 8 passed the RS-MACD slope as `edge_ratio` | latent (RS-MACD was NaN without SPY); fixing E alone would have switched on ±15 points of edge_garch from a number that is not an Edge Ratio |
| G | Step 1 trimmed bars to the last 252 rows | `ROC_12M` (Close[t-1]/Close[t-253]) needs 254 rows → filled 0.0 → timeseries_momentum (15) scored 0 for every symbol; RS/Sortino/drawdown were also measured over a different window than the pipeline |
| H | with < `CONFIG["min_history_bars"]` bars, `trend_strength = Aroon Oscillator or 50.0` | aroon_trend's fallback scored a fabricated "+10 Bullish (Aroon >= 50)" |

On the production-shaped parity fixture (`scripts/scoring_parity_diff.py
--fixture realistic`) the live queue scored UPT 85 vs the pipeline's 100, DNT
100 vs 75, FLT 30 vs 4, MID 95 vs 86.

## Fix (Phase 1)

* **C** — `StrategyEngine.build_signal_row` (the row `evaluate_security`
  scores, now also used by `api/metrics_api.py`) carries `Symbol`.
  `evaluate_security` copies every pre-computed `SignalContext` field
  (`strategy_engine.precomputed_context_fields()`) from `context_extras`, and
  `build_context_extras` exports each one under its own name. When given the
  pipeline's `shared_context` it reuses it instead of running `run_pre_compute`
  a second time; otherwise it runs the pass over the cycle universe.
* **E** — `build_context_extras` exports the cycle's SPY bars as
  `benchmark_bars` (passed in, or fetched over the advisory window; absent
  when unavailable) and `evaluate()` computes the technicals with them. Without
  SPY, relative strength stays NaN (score 0), never 0.0.
* **F** — the advisory path passes `edge_ratio = NaN`, as the pipeline does at
  scoring time (`StrategyEvalStep` sets `Edge Ratio` NaN before scoring; it is
  measured afterwards by `evaluate_portfolio`). Wiring the ledger's real Edge
  Ratio into scoring would be new behavior on both paths, not a parity fix.
* **G** — `evaluate()` uses the pre-fetched bars whole, and both fetches use
  `advisory_bars_lookback_days()` = `settings.BARS_BACKFILL_DAYS` (the window
  of the pipeline's `DataEngine.fetch_technical_raw_cached`), with a 450-day
  floor for the xsec 12-1m formula. `ROC_12M` is passed as NaN below 254 bars.
* **H** — `trend_strength` is Aroon Up (the pipeline's input), NaN when there
  are no technicals; `evaluate_security`'s `is_uptrend` treats NaN as "not an
  uptrend".

The technical-kwarg mapping is one helper,
`engine/advisory.py::security_inputs_from_technicals`, shared with
`api/metrics_api.py`'s per-module breakdown (which now also fetches SPY and the
same bars window).

## Decision changes (approved by the operator for Phase 1)

`scripts/scoring_parity_diff.py` before/after on the fixtures:

| fixture | symbol | pipeline | live queue before | live queue after |
|---|---|---|---|---|
| realistic | UPT | 100 STRONG BUY | 85 | 100 |
| realistic | DNT | 75 BUY | 100 | 75 |
| realistic | FLT | 4 RISK REDUCE | 30 | 4 |
| realistic | MID | 86 STRONG BUY | 95 | 86 |
| realistic | UP2 | 95 STRONG BUY | 95 | 95 |

On `realistic` the two paths now agree for every module. With SPY missing and
one 20-bar symbol, the remaining differences are all reason A/A2 (the
pipeline's 0.0 fills: relative_strength −10 for every symbol, and the 20-bar
symbol's aroon "choppy −15" and MACD "bearish −15"), which Phase 2 removes.

The committed advisory goldens (`tests/fixtures/run_once_advisory_golden/`)
were regenerated: scores moved (AAPL 75 → 57, KO 50 → 37, NVDA 55 → 80, MSFT
55 → 65), every action stayed the same.

## Operational notes

* Bars fetched per cycle for the advisory path grow from 450 to
  `BARS_BACKFILL_DAYS` (504) calendar days, plus one SPY fetch (HistoricalStore
  cached). With `ADVISORY_REUSE_PIPELINE_COMPUTE` off, the advisory GJR-GARCH
  refit and the fresh forecast now run on that window rather than 252 rows, so
  they match the pipeline's fit more closely.
* Single-symbol callers that pass no `context_extras`
  (`engine/llm_commentary.py`) get no SPY: relative strength is NaN there.
