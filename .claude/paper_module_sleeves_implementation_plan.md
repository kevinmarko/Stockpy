# Paper module sleeves (WS1): implementation plan

Branch `paper-module-sleeves`. This is WS1 of the operator-approved plan "Paper trading at volume + paper→model feedback loop" (2026-11-23), scoped to this branch.

## Context (from the approved plan)

The operator wants the FMP paper account trading a lot every day across all strategies and signals, so realized outcomes can tune metrics, weights and models. On 2026-11-23, `main_pipeline` had 31 closed paper trades in 8 weeks, entered on 4 distinct days. Today's cycles produced zero BUY candidates because of:
- the macro kill switch
- the `hmm_regime` veto
- regime-scaled probe sizing
- the 11-21 entry filters

The forward-test sleeves were the only multi-strategy paper engine: 16 sleeves, all SPY-only. Nothing joins per-module scores to realized P&L.

The freeze note applies: this extends the existing forward-test sleeves at the operator's explicit request. Real-money paths (the Robinhood queue, advisory actions, live execution switches) are untouched.

## WS1: Signal-module paper sleeves

One paper sleeve per registered `SignalModule`, plus a control sleeve. This is the volume engine and the per-module measurement.

### Module and ids
- New `execution/module_sleeves.py`, reusing `forward_test_sleeves.py` building blocks:
  - `SleeveState` and sleeve-equity accounting
  - plan diffing
  - `apply_gross_cap`
  - `sleeve_risk_skip`
  - the short-reserve interplay
- strategy_id is `module/<module_name>`. The control sleeve is `module/control_random`, with a deterministic daily seed.

### Trading rule
Once per ET session, at the first in-hours cycle:
- Go long the top-K (`MODULE_SLEEVE_TOP_K`=5) universe names by the module's raw score, among positive scores only, equal-weight on `MODULE_SLEEVE_CASH`=1500.
- Exit a name when it leaves the top K or after `MODULE_SLEEVE_MAX_HOLD_DAYS`=10.
- A sleeve with fewer than K positive names holds fewer; it never pads.
- Scores come from the cycle's per-module score panel, read from `ctx`, never from the DB.

### Pipeline step
New `ModuleSleeveStep` in `pipeline/production_steps.py`, after `StrategyForwardTestStep`, registered in `main_orchestrator.py`. It runs under the same gates:
- `should_persist`
- ADVISORY_ONLY and going-live
- market hours
- kill switch
- regime vetoes skipped
- its own `MODULE_SLEEVE_MAX_ACCOUNT_FRACTION`=0.40
- `MODULE_SLEEVES_ENABLED`=True

### Isolation
Same as the forward-test sleeves:
- not bridged into `transactions_store`
- not counted by the freeze, Kelly, Edge Ratio or ML features
- add a test proving it

### Entry snapshots
Entry snapshots record the module, rank, raw score and K, so attribution is direct.

### Tests
New `tests/test_module_sleeves.py`, covering:
- planning and diffing
- max-hold exit
- gross cap
- a synthetic or abandoned cycle writes nothing
- no lookahead
- isolation

### Docs
- `docs/architecture/execution.md`
- the CLAUDE.md daemon-steps bullet, mirrored to AGENTS.md
- `docs/FEATURE_TIER_HISTORY.md`
- settings descriptions

### Constraints
- Keep the `main_orchestrator.py` edit minimal, because WS2 edits its paper BUY path.
- Do not touch `signals/dynamic_weights.py` or `execution/trade_context.py` (WS3).

## As built: differences from the plan

- There are 18 registered modules today; the plan estimated about 19.
- Control seed and pool:
  - The seed is `sha256("module/control_random|<ET date>")`.
  - The pool is the union of the symbols any module scored this cycle.
- `StrategyEvalStep` publishes the scores to `ctx.context_extras["signal_module_scores"]`, and `RunPipelineStep` lifts them out.
  - They are the same rows the dynamic-weights panel uses.
  - Modules that `pre_compute` skipped are left out, and so are non-finite scores.
- The session's selection is frozen in `OUTPUT_DIR/module_sleeves/module_sleeve_targets.json`.
  - Later cycles that session reuse it and retry names that didn't fill.
  - The file is written only when `should_persist`.
- Max hold is counted in business days from the entry's ET date; an unknown entry time counts as expired.
- Orders that would land past 80% of `PIPELINE_STEP_TIMEOUT_SECONDS` are deferred to the next cycle.
- `should_persist` is re-checked before every order, so an abandoned cycle places nothing further.
