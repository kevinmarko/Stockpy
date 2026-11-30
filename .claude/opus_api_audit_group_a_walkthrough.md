# Opus API audit, Group A: walkthrough

Branch `audit-fixes-safety-gates` (from `origin/main` `a45f024b`). Ten findings, nine fixed, one
(f0652) verified inert and left alone. Every fix has a regression test that was run against the
original code first and failed, then passed after the fix. Detail table:
`docs/known_issues/opus_api_audit_safety_gates_2026_11.md`.

## What changed, by file

- `execution/risk_gate.py` (f0640): `max_correlation_check` returns pass for a risk-reducing order
  (`not _increases_risk`). Module docstring and `_increases_risk` docstring list the check among the
  risk-increasing-only ones. The Robinhood queue skips this check through `ACCOUNT_LEVEL_CHECKS`, so the
  real-money queue is unaffected; the change lets only risk-REDUCING orders through.
- `execution/order_manager.py` (f0571): a configured gate with `risk_context=None` returns ERROR
  `PRE-TRADE GATE [missing_context]` (logged at ERROR) without calling the broker or registering the coid.
  Callers checked: `main_orchestrator.py:2248`, `execution/{lab,rule_arm,module,forward_test}_sleeves.py`,
  `broker_live_execution_mcp.py:261` all build a `RiskContext` unconditionally; `Gravity AI Review Suite.py`
  builds its managers with no gate (unchanged path).
- `pilots/order_sizing.py` (f0792): finiteness check first. No production caller.
- `sizing/vol_target.py` (f0190, f0191): parameter validation; NaN variance or variance below
  `-1e-12 * max(1, |w|'|Σ||w|)` returns NaN weights for covered symbols (missing ones keep 0.0); degenerate
  std guard `< 1e-12` keeps the documented `max_leverage` saturation for a zero-risk book.
- `sizing/position_sizer.py` (f0190 follow-through): `apply_portfolio_gross_cap` falls back to the
  sum-of-|weight| gross cap when the cov path returns non-finite weights, so a non-PSD estimate can no
  longer pass an over-ceiling book uncapped (new test) and never NaNs the book.
- `shared/orchestrator_runner.py` (f0589): `launch_orchestrator` branches on the trigger error tag;
  `_full_run_or_refusal` holds the existing in-flight-mode check, now shared by the 409 and the
  unconfirmed-trigger paths.
- `data_engine.py` (f0036): FMP fallback uses the newest dated row and `fred_observation_is_stale`.
- `api/pilots_api.py` (f0716): `_sync_store_overrides_after_env_write`, called from
  `_validate_and_write_payload` after the live apply; response gains `store_conflict` (null or
  `{keys, reasons, message}`) and the conflict message is appended to `note`.
  `webapp/src/api/types.ts` (`TunablesUpdateResult.store_conflict?`) and `webapp/src/api/mock.ts`
  (`store_conflict: null`) kept in parity; typecheck clean. Nothing in the UI renders the new field
  (the `note` carries the message), so no browser check was needed for this change.
- `execution/module_sleeves.py`, `execution/lab_sleeves.py`, `execution/rule_arm_sleeves.py`,
  `execution/forward_test_sleeves.py` (f0643): abandon (and, where the loop has one, deadline) re-check
  right before `submit_order_with_idempotency`.

## Not changed

- f0652: with no macro DTO, `RiskContext.macro` is `None` and `macro_kill_switch_check` passes ("no macro
  context — skipping") whether or not the check is in the skip set, and `_macro_measured(None)` is False so
  no kill-switch-held BUY is rescued. Changing the skip set would change nothing. The real gap is the check
  passing on a missing DTO; fixing that in the gate would block every BUY in `broker_live_execution_mcp`,
  which passes no macro, so it is reported for an operator decision.
- main_pipeline's own order loop (`main_orchestrator._execute_broker_orders`) has no per-order abandon check;
  same class as f0643 but outside the finding's scope.

## Tests changed in meaning

- `tests/test_order_manager_idempotency.py::test_risk_gate_configured_without_context_logs_warning` pinned
  the fail-open; replaced by `..._fails_closed` plus `test_no_risk_gate_without_context_still_submits`.
- `tests/test_orchestrator_runner_daemon_cutover.py::test_non_409_trigger_failure_falls_back_to_subprocess`
  (all six errors fell back) replaced by a 503 fallback test, refusal tests, and unconfirmed-trigger
  attach / raise / non-full tests.
- `tests/test_fmp_macro.py`: two older tests with fixed 2026-07 payload dates now pin `data_engine._utc_now`
  to 2026-07-16 so they don't age out under the new staleness bound.

## Defaults

No setting or default changed.
