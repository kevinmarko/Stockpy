# A/B/C rule testing — PR-A walkthrough: entry-decision log

Plan: `.claude/abc_rule_testing_implementation_plan.md`. Tracker: `.claude/abc_rule_testing_task.md`.

## What it does
Every daemon cycle, `main_orchestrator._execute_broker_orders` records each `main_pipeline`
paper BUY candidate in `entry_decisions` (`data/entry_decision_store.py`):
- whether it was taken or skipped;
- the reason;
- each entry rule's own verdict;
- the dashboard decision price;
- the Kelly target and its sizing source.

`scripts/fill_entry_decision_outcomes.py` later fills 5/10/20-session forward returns for the
stock and for SPY. `scripts/entry_decision_report.py` compares the skipped groups with the
taken group. The first study that reads it is `docs/experiments/s1_runup_cap.md`.

It is measurement only. The log never changes an order:
- every hook runs after the existing decision;
- a failure is a WARNING;
- the orders are identical with the log on and off (tested).

## Where the hooks are (`main_orchestrator.py`)
- **Helpers** (above `_execute_broker_orders`): `_new_entry_decision_recorder`,
  `_record_entry_decision`, `_flush_entry_decisions`, `_finite_or_none`,
  `_all_entry_rule_verdicts`, `_gate_reason_from_result`.
- **Per-row loop:**
  - entry-rule skips (`_why_cap`, with `rule_value`/`threshold` for the run-up cap);
  - probe withheld (`probe_<why>`);
  - `kelly_nonpositive` (this case was previously dropped silently);
  - `unsizable`.
- **`_submit_and_log`:**
  - budget skip at submission time (`daily_entry_cap` / `sector_cap`);
  - `sleeve_short_cash`;
  - `kill_switch`;
  - `submit_error`;
  - a gate or broker reject (`risk_gate:<check>` / `rejected:<status>`);
  - `taken` with `fill_price`.
- **Flush:** `finally` around the outer `try`, gated by `may_persist`.
  `BrokerExecutionStep` passes `lambda: should_persist(ctx)`.

## Settings / defaults changed
- `ENTRY_DECISION_LOG_ENABLED` (new, default **on**). It is measurement only, so no paper
  or live order behavior changes.

## Verification
- Targeted: `test_entry_decision_store` (14), `test_entry_decision_outcomes` (17),
  `test_entry_decision_orchestrator_hooks` (13), plus `test_execute_broker_orders`,
  `test_paper_entry_rules`, `test_synthetic_data_gate_keyless`, `test_measure_settings_census`,
  `test_process_global_cache_isolation`, `test_strategy_forward_test` and
  `test_no_missing_call_timeouts`. 368 passed.
- `make local-ci`: see the PR body.

## Known limits
- The fill job is not scheduled yet. Run it daily, by hand or from a scheduled task. It is
  idempotent and reads only stored bars.
- Forward returns ignore the ATR stop and exits. They measure the quality of the names
  selected, not trade P&L.
- The replay script's run in a worktree with no `.env` used a threshold of 0.0. Run it from
  the main checkout, or pass `--threshold 0.10`.

## Pre-PR review fixes (2026-11-23)

The pre-PR review found no order-path problems. It found measurement flaws,
all fixed before any data was logged:

- **Attrition.** The fill job tops up bars for names that left the universe.
  The S1 read also requires a `no_bars` share of at most 10% per group.
- **Window alignment.** Horizons count NYSE sessions (SPY's bars only as a
  fallback; review fix 2026-11-24, so one missing SPY bar neither shifts a
  horizon nor ends a row) and need exact-date
  closes. Before, horizons were counted in the symbol's own rows, so a gap
  silently stretched the window.
- **Peeking.** `--all-reasons` and the replay no longer show S1's
  difference before its gate is met.
- **Kelly strata.** `kelly_target` is now the raw dashboard value.
  `effective_weight` holds the sized weight.
- **Verdict NULLs.** Verdicts are computed for every candidate.
  `not_evaluated` replaces NULL-as-pass.
- **Missing rows.** New reasons cover the gaps: `kelly_unmeasured`,
  `order_error`, and `kill_switch` for candidates the abort never reached.
  A cancelled step writes nothing.
- **Inference.** Overlapping windows are thinned. Standard errors are
  two-way (symbol × session block) CR1 with a t test on min(G) − 1 df.
- **Collapse priority.** Taken first, then a protected-study skip, then
  the first skip.

The S1 study file carries a dated amendment that records these changes.
