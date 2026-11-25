# Forward-test sleeves kept placing paper orders after the cycle was abandoned (2026-11)

**Status:** Fixed (2026-11-25), latent. Paper ledger only. Found by the `execution/` bug sweep
(`.claude/bug_sweep_execution_2026_11_findings.md`, F1).

## Symptom

`execution/forward_test_sleeves.py::run_forward_tests` takes `may_persist` (the step passes
`should_persist(ctx)`), but read it only once, right before the start-of-day equity write. Its per-order loop
never re-checked it. CLAUDE.md requires every writer to check `pipeline/cycle_abandon.py::should_persist(ctx)`
at write time, and a paper order is a durable write. If `StrategyForwardTestStep` timed out
(`PIPELINE_STEP_TIMEOUT_SECONDS`) while a worker was in the order loop (each order awaits two `to_thread`
hops and the pacer), the leftover work could keep submitting paper orders for an abandoned cycle.
`module_sleeves` and `rule_arm_sleeves` already re-check per order.

## Fix

The order loop checks `may_persist()` before every order. When it returns False, the order is reported as
`skipped` / `cycle abandoned` and nothing is submitted, which matches `module_sleeves`.

## Regression test

`tests/test_strategy_forward_test.py::test_abandoned_cycle_places_no_more_orders`. Its `may_persist` is live
for the start-of-day write and abandoned after that. Before the fix the loop never called it and the sleeves
traded. After the fix no order is submitted.
