# Known issue (2026-11-17): the live Robinhood queue scored with a different model than the paper pipeline

**Status: fixed and live (Phase 0 PR #1182 and Phases 1–2 PR #1183, merged 2026-11-17;
running since the 2026-11-19 13:21 ET daemon restart; cutover notes in `docs/RUNBOOK.md` §3.16).** Phase 1 fixed the
live-queue inputs (reasons C, E, F, G, H in `strategy_engine.py`,
`engine/advisory.py`, `pipeline/advisory_inputs.py`, `api/metrics_api.py`).
Phase 2 fixed the paper pipeline's inputs (reasons A, A2, B, C1 in
`pipeline/production_steps.py`, `trend_indicators.py`, `processing_engine.py`),
added the core-input coverage floor (`signals/aggregator.py`), made missing
fundamentals "unknown" instead of negative evidence (`dto_models.py`,
`signals/graham_value.py`, `signals/dividend_quality.py`,
`signals/macro_regime.py`, `signals/edge_garch.py`), and measured portfolio
heat on the real paper book (`evaluation_engine.py`). D (meta-label path) stays
latent: no meta-labeler is deployable. On both parity fixtures the two paths
now agree module by module and the expected-divergence tables in
`tests/test_strategy_eval_scoring_path_parity.py` are empty.
Plan: `.claude/scoring_parity_and_input_defaults_implementation_plan.md`.
Pinned by `tests/test_strategy_eval_scoring_path_parity.py` (reason codes),
`tests/test_live_queue_scoring_parity_phase1.py` (Phase 1),
`tests/test_pipeline_honest_inputs_phase2.py` and
`tests/test_signals_graham_dividend.py` (Phase 2).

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

The committed advisory goldens were regenerated after Phase 2; see "Decision
changes (Phases 1 + 2)" below for the combined table.

## Fix (Phase 2: the paper pipeline's inputs)

* **A** — `StrategyEvalStep`'s `vec_df` no longer fills a missing MACD line /
  signal, Aroon Oscillator or RS vs SPY with 0.0 (which the modules scored as
  "bearish crossover −15", "choppy −15", "underperforming −10" — a SPY outage
  cost every symbol 10 points, and an all-missing row scored 15 = RISK REDUCE,
  which closes open paper positions). They stay NaN and the modules score an
  unmeasured input as 0. `SMA_200` is NaN on short history, so the RSI(2) long
  cannot fire on a fabricated 0.0 trend filter.
* **A2** — `trend_indicators.py` returns NaN Aroon under 22 bars (was 0.0);
  `processing_engine.py` returns NaN `SMA_200` / ROC on short history.
* **B / C1** — one input builder (`_build_scoring_inputs`), one price
  (`_scoring_price`), one fundamentals DTO per symbol and one pre-computed
  context (`_scoring_context_extras`) for the vectorized path and its
  per-ticker fallback, which now scores exactly what the vectorized path does.
* **Coverage floor** — `signals/aggregator.py::core_input_coverage`. Without
  it, an all-missing row would score BUY 55 on macro + value alone. The four
  core technical groups are trend (Aroon Oscillator, or Aroon Up),
  MACD (line and signal), relative strength and 12-month momentum; a group
  counts only when its module is registered, enabled and regime-active. Fewer
  than half of the applicable groups measured (2 of 4 by default,
  `MIN_CORE_COVERAGE_FRACTION`) → the score is held at 50, "HOLD (insufficient
  data)": an existing position is kept, none is opened, and nothing is exited
  on missing data. Applied identically by `aggregate()` and
  `aggregate_vectorized()`, so both paths floor the same tickers; the dashboard
  `Advice` says "HOLD (insufficient data)" with the unmeasured groups, and
  `input_coverage.insufficient_data` counts them in the state snapshot.
* **Fundamentals** — `FundamentalDataDTO` stores an unreported per-share or
  dividend field as NaN (an explicit 0.0 stays a measured zero);
  `graham_number` is NaN when EPS/book are not reported (graham_value 0
  "unavailable"; −5 only for a measured non-positive input);
  `is_dividend_sustainable` is tri-state (negative payout ratio → not
  sustainable, −25 instead of "Sustainable +10"; unreported → unknown, 0);
  `macro_regime` applies no sector adjustment to an unknown sector. A failed
  fetch on either path is `FundamentalDataDTO.unavailable(...)`
  (`engine/advisory.py::_default_fund_dto`, which before built 0.0 values and
  a made-up 2% dividend growth; `pipeline/production_steps.py::_unavailable_fundamentals`).
  An unscored ticker's `is_dividend_sustainable` dashboard value is NaN, not
  0, and `research_engine.calculate_dividend_payback_horizon` returns NaN for
  an unmeasured yield / growth (it reported a fabricated 40 years).
* **Portfolio heat** — measured on the open `main_pipeline` positions of the
  FMP paper ledger, not `position_size = 10000` per universe row; unknown
  holdings → NaN heat and the halt keeps its neutral rule. The paper
  cold-start probe refuses a BUY whose GARCH vol is unmeasured.
* **One source of truth for the live queue's context** — `AdvisoryOverlayStep`
  hands `build_context_extras` the pipeline's own pre-computed context
  (`ctx.context_extras["shared_context"]`) and SPY bars
  (`ctx.tech_raw["SPY"]`), so `run_pre_compute` does not run twice and SPY is
  not fetched twice. On both parity fixtures the live-queue Recommendations
  are identical with and without them (same universe, same context;
  `tests/test_live_queue_scoring_parity_phase1.py`).

## Decision changes (Phases 1 + 2)

`scripts/scoring_parity_diff.py` after both phases (the two paths agree on
every module on both fixtures):

| fixture | symbol | pipeline | live queue |
|---|---|---|---|
| realistic | UPT | 100 STRONG BUY | 100 STRONG BUY → BUY |
| realistic | DNT | 75 BUY | 75 BUY → BUY |
| realistic | FLT | 4 RISK REDUCE | 4 RISK REDUCE → SELL |
| realistic | MID | 86 STRONG BUY | 86 STRONG BUY → BUY |
| realistic | UP2 | 95 STRONG BUY | 95 STRONG BUY → BUY |
| spy_missing_short_history | UPT | 100 STRONG BUY | 100 STRONG BUY → BUY |
| spy_missing_short_history | DNT | 85 BUY | 85 BUY → BUY |
| spy_missing_short_history | FLT | 17 RISK REDUCE | 17 RISK REDUCE → SELL |
| spy_missing_short_history | MID (20 bars) | 50 HOLD (insufficient data) | 50 HOLD (insufficient data) → HOLD |
| spy_missing_short_history | UP2 | 100 STRONG BUY | 100 STRONG BUY → BUY |

Before Phase 2, MID was RISK REDUCE on the pipeline (fabricated MACD and
Aroon readings) and STRONG BUY on the live queue (fabricated "+10 Bullish"),
and every symbol lost 10 points on the pipeline for the missing SPY.

Live-queue goldens (`tests/fixtures/run_once_advisory_golden/`), origin/main →
after Phases 1 + 2:

| symbol | before | after |
|---|---|---|
| AAPL | 75 BUY (0.85) | 52 HOLD (0.55) |
| INTC | 5 SELL (0.65) | 0 SELL (0.65) |
| JNJ | 60 BUY (0.70) | 54 HOLD (0.55) |
| KO | 50 SELL (0.80) | 32 SELL (0.80) |
| MSFT | 55 BUY (0.70) | 60 BUY (0.70) |
| NVDA | 55 BUY (0.85) | 75 BUY (0.85) |
| XOM | 100 BUY (0.85) | 100 BUY (0.85) |

Queue intents: AAPL, NVDA, XOM BUY $5,000 each → NVDA, XOM BUY $5,000 each
(AAPL and JNJ lose the Graham −5 they scored for unreported EPS / book value
and gain measured relative strength, which is negative for both).

## Operational notes

* Bars fetched per cycle for the advisory path grow from 450 to
  `BARS_BACKFILL_DAYS` (504) calendar days, plus one SPY fetch (HistoricalStore
  cached). With `ADVISORY_REUSE_PIPELINE_COMPUTE` off, the advisory GJR-GARCH
  refit and the fresh forecast now run on that window rather than 252 rows, so
  they match the pipeline's fit more closely.
* Single-symbol callers that pass no `context_extras`
  (`engine/llm_commentary.py`) get no SPY: relative strength is NaN there.
* `main_pipeline` paper decisions and live-queue decisions both change at the
  2026-11-17 cutover; the feature-freeze outcome count is unchanged, and the
  cutover date is recorded so trades opened before and after it can be
  compared (`scripts/feature_freeze_status.py` docstring, `docs/RUNBOOK.md`).
* `signal_replay_balanced_blend` replays graham_value / dividend_quality on
  EDGAR fundamentals. Re-run after the "missing ≠ negative" change on
  2026-11-18 and again 2026-11-21 (Sharpe 0.863, PBO 0.000, DSR 0.9999, MaxDD 15.9%, coverage
  101/101): still `deployable=True`. See `docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-21 entry).
