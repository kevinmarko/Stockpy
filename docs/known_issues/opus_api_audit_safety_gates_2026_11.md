# Safety-gate and cycle-runner findings from the 2026-11-30 Opus API audit (Group A)

**Status:** 9 fixed 2026-11-30 (branch `audit-fixes-safety-gates`), 1 not a defect at the
reported site (f0652). Paper behavior changes are listed under "Defaults / behavior changed".
Plan, task list and walkthrough: `.claude/opus_api_audit_group_a_{implementation_plan,task,walkthrough}.md`.

An automated code audit (first-pass sweep, second-pass verifier) reported ten findings in the risk
gate, the order manager, sizing, the sleeves and the cycle runner. Each was re-checked against
`origin/main` `a45f024b` before any change; each fix has a regression test that fails on the old
code and passes on the new one.

## Findings

| Date | Id | Where | What was wrong | Fix | Test |
|------|----|-------|----------------|-----|------|
| 2026-11-30 | f0640 | `execution/risk_gate.py::max_correlation_check` | Judged every order, so the exit (SELL) of a held long with \|r\| > 0.85 against another holding, or a NaN correlation, was blocked: the exit that reduces the concentration was trapped by the check that caps it. | Risk-reducing orders (`not _increases_risk`) pass with "risk-reducing order — correlation check skipped". BUYs and short-opening SELLs are judged exactly as before. The Robinhood queue already skips this check (`ACCOUNT_LEVEL_CHECKS`), so the real-money queue is unaffected. | `tests/test_correlation_check.py` (4 new) |
| 2026-11-30 | f0571 | `execution/order_manager.py::submit_order_with_idempotency` | A manager built with a risk gate but called without `risk_context` logged a warning and submitted with every check skipped (fail open). | Returns `ERROR` `PRE-TRADE GATE [missing_context]`, no broker call, coid not registered. Every production caller (main_pipeline, the four sleeve modules, `broker_live_execution_mcp`) already passes a context; the gate-less path (`risk_gate=None`, e.g. the Gravity audit) is unchanged. | `tests/test_order_manager_idempotency.py::test_risk_gate_configured_without_context_fails_closed` |
| 2026-11-30 | f0652 | `main_orchestrator.py::_paper_regime_skip(None)` | Reported: with no macro DTO the skip set still includes `macro_kill_switch`. | **Not changed.** True as stated but inert: `RiskContext.macro` is the same `None`, and `macro_kill_switch_check` passes "no macro context — skipping" whether it is skipped or run; the pre-macro BUY rescue is already off for `None` (`_macro_measured(None)` is False). The underlying gap is that check passing on a missing macro DTO in every caller; making it fail closed would block every BUY in `broker_live_execution_mcp` (which builds its context with no macro), so it is reported, not changed. | none |
| 2026-11-30 | f0792 | `pilots/order_sizing.py::validate_order_sizing` | NaN/inf total, cash or cap fell through every ordered comparison to `(True, None)`. | Non-finite input → `(False, "... unavailable.")`. No production caller today. | `tests/test_order_sizing.py::test_validate_order_sizing_nonfinite_inputs_fail_closed` |
| 2026-11-30 | f0190 | `sizing/vol_target.py::portfolio_vol_target` | A NaN covariance entry or weight (NaN variance) or a non-PSD estimate (negative `w' Σ w`, floored to 0) saturated the scalar at `max_leverage`. | Undefined risk → NaN for every covered symbol (missing symbols stay 0.0); a zero or roundoff-negative variance keeps the documented saturation. `apply_portfolio_gross_cap` degrades to its sum-of-\|weight\| cap when the cov path is undefined. Unreachable live today (the only production caller passes `cov_matrix=None`). | `tests/test_vol_target.py` (6 new), `tests/test_position_sizer.py::...::test_undefined_cov_risk_falls_back_to_the_gross_cap` |
| 2026-11-30 | f0191 | `sizing/vol_target.py::portfolio_vol_target` | NaN `target_vol` / `max_leverage` passed the clamp (`min(max_leverage, nan)` is `max_leverage`). | Same input validation as `volatility_target_weight`: non-finite `target_vol` or NaN/negative `max_leverage` → NaN weights (`+inf` still means no cap). | `tests/test_vol_target.py::test_portfolio_vol_target_unusable_parameters_are_undefined` |
| 2026-11-30 | f0589 | `shared/orchestrator_runner.py::launch_orchestrator` | After `/health` succeeded, any trigger failure other than a verified 409 spawned `main_orchestrator.py`: a `network_error` (client timeout; the daemon may already be running the cycle) became a second, concurrent cycle, and a refusal (kill switch, token) became a run outside the daemon. | Subprocess fallback only for daemon down, 503 `unavailable`, a 409 with no verifiable run id, or an unexpected exception. `network_error` / `unexpected_response` attach to a verifiably in-flight full run, else raise; refusals raise `_daemon_trigger_failure_message` (as `launch_daemon_cycle`). | `tests/test_orchestrator_runner_daemon_cutover.py` (5 new tests replace the old all-errors fall-through test) |
| 2026-11-30 | f0036 | `data_engine.py::fetch_macro_raw_snapshot` FMP fallback | With `FMP_MACRO_ENABLED`, any row in the 45-day request window (T10Y2Y bound is 10 days) counted as a current reading, so the macro kill switch's data-unavailable check could trust weeks-old data. | The newest dated row is held to `FRED_MAX_OBSERVATION_AGE_DAYS`; stale or undatable leaves the key fabricated. | `tests/test_fmp_macro.py::TestFmpMacroFallbackStaleness` |
| 2026-11-30 | f0716 | `api/pilots_api.py::_validate_and_write_payload` (every `PUT /settings/*` editor) | Only keys live-applied `immediately` touched the runtime-flags store; an existing stored override of any other written key kept winning over the new `.env` value. | `runtime_flags_writer.sync_override_after_env_write` for each such key; an override that cannot be rewritten is returned as `store_conflict` and appended to `note`. Webapp `TunablesUpdateResult.store_conflict` (optional), `null` in the mock. | `tests/test_pilots_api_feature_flags_kinds.py` (3 new) |
| 2026-11-30 | f0643 | `execution/module_sleeves.py`, `lab_sleeves.py`, `rule_arm_sleeves.py`, `forward_test_sleeves.py` | The abandon check (`may_persist`) and the deadline ran before the rate-limit wait (up to a minute) and the fresh exit-bid read; a cycle abandoned during them still placed the paper order. | Re-checked after the last await before `submit_order_with_idempotency`: abandoned → skipped "cycle abandoned"; deadline passed → deferred (module, lab). | one new test in each of `tests/test_module_sleeves.py` (2), `test_lab_sleeves.py` (2), `test_rule_arm_sleeves.py`, `test_strategy_forward_test.py` |
| 2026-11-30 | f0684 | `engine/advisory.py::evaluate` macro soft gate (Step 8b) | Under VIX > `macro_vix_gate_threshold` or Sahm ≥ `macro_sahm_gate_threshold` the soft gate only lowered `adjusted_score`; the base action came from `raw_signal`, which only the hard gate and the sector veto rewrite. So a STRONG BUY / BUY stayed a sized BUY on the path that feeds the real-money Robinhood queue, though `CONFIG` documented the penalty as applying "before mapping it to a base action". | Operator-approved 2026-11-30 ("stricter only", branch `advisory-soft-gate-demotes-and-pbo-labels`). After the penalty, a STRONG BUY / BUY with `adjusted_score < CONFIG["sell_score_threshold"]` becomes RISK REDUCE (→ SELL), else `< CONFIG["buy_score_threshold"]` becomes HOLD — the same bands as StrategyEngine's Phase-5 mapping. A HOLD / RISK REDUCE is never promoted; a BUY that still clears the buy line is unchanged. The rationale names the demotion ("BUY demoted to HOLD (penalised score 50 < 55)"). Queue consumers already drop HOLD and an unheld SELL (`execution/queue_builder.py`); a held SELL is the ordinary half exit. | `tests/test_advisory_pause_gate.py::TestSoftGateDemotesAction` (14; 4 failed on the old code) |

## Defaults / behavior changed

No setting or default changed. Paper behavior that changes:

- A risk-reducing paper order (main_pipeline exit, sleeve exit, buy-to-cover) is no longer blocked by the
  correlation check.
- An order sent to an `OrderManager` with a gate but no context is refused instead of sent unchecked
  (no production caller does this).
- A sleeve order whose cycle is abandoned, or whose step deadline passes, during its rate wait is not sent.
- With `FMP_MACRO_ENABLED` on, a stale FMP T10Y2Y / UNRATE row is no longer accepted, so the key stays
  fabricated and the macro kill switch fails closed as it does for a stale FRED read.
- A manual run from the Console (`launch_orchestrator`) whose daemon trigger is refused or unconfirmed now
  errors (HTTP 409 via `api/_jobs.py`) instead of starting a subprocess cycle.
- f0684 (added 2026-11-30, separate branch): the advisory path issues fewer BUYs under macro stress. Defaults
  changed: none. Real-money effect: stricter only — a BUY whose penalised score falls below 55 is a HOLD (not
  queued), below 35 a RISK REDUCE (queued only as an exit of a held name). The paper main_pipeline is unaffected
  (it trades from StrategyEngine's own signal, not the advisory overlay).

## Found while checking, not changed

- `main_orchestrator._execute_broker_orders` (main_pipeline's own paper orders) has no per-order
  `may_persist` check between the session start and `submit_order_with_idempotency`; the same class as f0643.
- `macro_kill_switch_check` passes on `RiskContext.macro is None` (see f0652).
