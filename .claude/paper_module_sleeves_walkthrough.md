# Paper module sleeves (WS1): walkthrough

## What it does

Each of the 18 modules in `signals.registry.global_registry` gets its own paper sleeve in the FMP paper account, with strategy_id `module/<module>`. A 19th sleeve, `module/control_random`, holds K names drawn at random from the scored universe, with a seed fixed per ET session. It is the baseline a module has to beat.

The new pipeline step `ModuleSleeveStep` runs after `StrategyForwardTestStep`.

## Data flow

1. `StrategyEvalStep` builds the per-module score rows already used by the dynamic-weights panel. That logic is now shared as `_module_score_rows`.
2. It publishes `{"as_of", "scores": {module: {SYM: raw_score}}}` to `ctx.context_extras["signal_module_scores"]` and to `dashboard_df.attrs`.
   - Modules skipped by `pre_compute` are left out.
   - Non-finite scores are left out.
3. `RunPipelineStep` pops the payload from the inner frame's attrs into the outer context, the same way as the dynamic-weights payload.
4. `ModuleSleeveStep` passes only that payload into `run_module_sleeves`. It never reads scores from the DB.

## Selection (`select_top_k`, `select_control`)

Selection runs once per ET session.
- Candidates are the strictly positive scores. They are ranked by score; ties are broken by `sha256(session:module:symbol)`.
- The sleeve takes the top K (`MODULE_SLEEVE_TOP_K`=5). With fewer positives it takes fewer names and never pads.

A held name exits when:
- it leaves the top K (`left_top_k`), or
- it has been held `MODULE_SLEEVE_MAX_HOLD_DAYS`=10 business days, counted from the entry's ET date (`max_hold`). An unknown entry time counts as expired.

Some modules are skipped, with the reason in the report:
- No scores, only zero or NaN scores, or no dispersion (spread < 1e-12): the sleeve keeps its holdings, minus any expired ones.
- Measured scores but none positive: the sleeve exits its holdings.

The control sleeve keeps held names that are still in the universe and not expired. It fills the rest of K with `random.Random(seed).sample` over the sorted pool.

The selection is frozen in `OUTPUT_DIR/module_sleeves/module_sleeve_targets.json` (written only when `should_persist`). Later cycles that session reuse it, so names are never re-ranked mid-session. A name that didn't fill is retried.

## Sizing and orders (`plan_module_sleeve`, `run_module_sleeves`)

**Sleeve equity** is `MODULE_SLEEVE_CASH` (1500) plus realized P&L plus unrealized P&L.

**Buys:**
- Each new target gets equity / K at the live quote.
- Existing holdings are not resized.
- An estimated mark, or equity that is zero or negative, means no buys.

**Gross cap:** new exposure is capped at `MODULE_SLEEVE_MAX_ACCOUNT_FRACTION` (0.40) of account equity.
- Closing orders are priced at the position mark; new orders at the quote.
- If equity or gross exposure is unknown, only closing orders go out.

**Cash:** available cash has the forward-test sleeves' short reserve deducted first.

**Order sequence:** sells first, then buys round-robin by rank, so every sleeve gets its rank-1 name before anyone's rank-2.

**Per-order checks, in order:**
1. Stop if the kill switch already halted the step.
2. Skip if `should_persist` is now false ("cycle abandoned").
3. Defer if past 80% of the step timeout.
4. Check cash.
5. Wait on `RateWindowPacer(MAX_ORDER_RATE_PER_MIN)`.
6. Submit through `OrderManager.submit_order_with_idempotency`, with:
   - a deterministic `client_order_id`
   - a per-sleeve `RiskContext`
   - a timestamp of now plus elapsed monotonic time, so the gate's per-minute order-rate window advances

**Entry decision context:**
- provenance tag `module_sleeve:<module>`
- key indicators: module, rank, raw score, K, session date, number of positives

**Gates:**
- `MODULE_SLEEVES_ENABLED`
- `ADVISORY_ONLY`
- `resolve_broker_backend()` (going live means nothing runs)
- regular US hours
- synthetic or abandoned cycle
- kill switch (halts the step)
- `PreTradeRiskGate`. The regime vetoes are skipped under `FORWARD_TEST_SKIP_REGIME_GATES` (`sleeve_risk_skip`).

The function never raises. Errors become notes on the order or the report.

## Isolation

- `data/paper_account_store.py::_bridge_exclusion_reason` never bridges `module/*` into `transactions_store`. Kelly and the scoring Edge Ratio read only `transactions_store`.
- `execution/model_trade_policy.py::filter_model_trades` drops `module/*`, so the ML paper features don't see these trades.
- `scripts/feature_freeze_status.py` counts only `main_pipeline`.
- main_pipeline's `RiskContext.open_positions` now excludes every paper sleeve (`is_paper_sleeve_strategy`). This is the only change to `main_orchestrator.py` besides the step registration.

## Files

- New:
  - `execution/module_sleeves.py`
  - `execution/module_sleeve_ids.py`
  - `tests/test_module_sleeves.py`
- Changed:
  - `execution/forward_test_sleeves.py` (generalised helpers)
  - `data/paper_account_store.py`
  - `pipeline/production_steps.py`
  - `main_orchestrator.py`
  - `settings.py`
  - `shared/env_io.py`
  - the census and liveness docs
  - `tests/test_orchestrator_daemon.py`
  - `tests/test_strategy_forward_test.py`
  - docs

## Settings added (all on, paper only)

| Setting | Default |
|---|---|
| `MODULE_SLEEVES_ENABLED` | True |
| `MODULE_SLEEVE_TOP_K` | 5 |
| `MODULE_SLEEVE_CASH` | 1500.0 |
| `MODULE_SLEEVE_MAX_HOLD_DAYS` | 10 |
| `MODULE_SLEEVE_MAX_ACCOUNT_FRACTION` | 0.40 |

## Expected volume (estimate, not measured)

About 14–16 sleeves have positive scores on a given day:
- `macro_regime` and `regime_multiplier` are probably skipped for lack of dispersion.
- `lgbm_ranker` may score all zero.

| Period | Orders per day | Pacing |
|---|---|---|
| Day 1 | about 70–95 buys | ~11 minutes at 10/min, spread over cycles by the deadline deferral |
| Steady state | about 30–80 (exits plus replacements) | |

## Open risks

- The 40% cap plus the forward-test sleeves' 30% can tie up about 70% of paper equity, which leaves less cash for main_pipeline.
- If the session's first cycle is abandoned before the targets file is written, the next cycle re-selects from fresh scores. That is a different selection time, not lookahead.
- The score payload rides on the inner frame's `attrs` from `StrategyEvalStep` until `RunPipelineStep` pops it. pandas may copy `attrs` on intermediate frame operations, which is a small memory/CPU cost.
- The regime vetoes are skipped by design, so sleeves keep buying in a risk-off regime. The kill switch, the daily-loss limit, market hours and the order rate still apply.
