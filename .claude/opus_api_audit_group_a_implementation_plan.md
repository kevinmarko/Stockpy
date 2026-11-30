# Opus API audit, Group A (safety gates and cycle runner): implementation plan

Scope: the ten Group A findings of the 2026-11-30 Opus API audit (f0640 f0571 f0652 f0792 f0190
f0191 f0589 f0036 f0716 f0643). Base: `origin/main` `a45f024b`. Branch: `audit-fixes-safety-gates`.

## Rules for every finding

1. Re-verify against the current code; an inert or wrong finding is reported, not changed.
2. Regression test first, shown failing on the old code, then the fix, then shown passing.
3. Minimal fix; finite inputs give the same results as before; no gate loosened (the only
   permissive change, f0640, lets risk-REDUCING orders through the correlation check, the
   policy every other "don't add risk" check already follows).

## Per finding

| Id | Change |
|----|--------|
| f0640 | `max_correlation_check`: return pass for `not _increases_risk(intent, context)`; docstrings list check 3 among the risk-increasing-only checks. The Robinhood queue skips `max_correlation` (`ACCOUNT_LEVEL_CHECKS`), so the real-money path is unaffected. |
| f0571 | `OrderManager`: configured gate + no `risk_context` -> ERROR `PRE-TRADE GATE [missing_context]`, coid not registered. Grep every caller of `submit_order_with_idempotency` first (all production callers pass a context). Rewrite the test that pinned the fail-open warning. |
| f0652 | Verify only. `macro_kill_switch_check` passes on `macro=None`, so the skip set is inert; report the underlying gap. |
| f0792 | `validate_order_sizing`: non-finite input -> `(False, "... unavailable.")`. |
| f0190/f0191 | `portfolio_vol_target`: validate `target_vol`/`max_leverage` like `volatility_target_weight`; NaN variance or materially negative variance -> NaN weights (missing symbols stay 0.0); degenerate std guard `< 1e-12`. `apply_portfolio_gross_cap` falls back to its sum-gross cap when the cov path is undefined, keeping its reduction-only tests green. |
| f0589 | `launch_orchestrator`: subprocess fallback only for daemon down / 503 / 409 without a verifiable id / unexpected exception; `network_error` and `unexpected_response` attach to a verifiable in-flight full run else raise; refusals raise `_daemon_trigger_failure_message`. Extract `_full_run_or_refusal` for the mode check. |
| f0036 | FMP macro fallback: newest dated row, `fred_observation_is_stale` -> leave fabricated. Pin "now" in the two older tests whose fixed 2026-07 payload dates would age out. |
| f0716 | `_validate_and_write_payload`: after the `.env` write and live apply, `sync_override_after_env_write` for every key not applied `immediately`; failures -> `store_conflict` + note. Webapp `types.ts`/`mock.ts` parity, `npm run --prefix webapp typecheck`. |
| f0643 | module/lab sleeves: re-check `_may_persist()` and the deadline after `pacer.wait_for_slot()`; rule-arm: `_Abandoned` raised in `_send` after the wait, handled at both call sites; forward test: re-check `may_persist` right before submit. |

## Documentation step

- `docs/architecture/execution.md`: correlation check (risk-increasing only), missing-context fail closed,
  sleeve abandon re-check.
- `docs/architecture/signal-engines.md`: `portfolio_vol_target` undefined-risk behaviour.
- `docs/architecture/webapp-and-gui.md`: `launch_orchestrator` fallback rules.
- `docs/architecture/observability-and-apis.md`: `/settings/*` store-override sync and `store_conflict`.
- `docs/known_issues/fred_macro_snapshot_oldest_observation_2026_11.md`: FMP fallback staleness note.
- New `docs/known_issues/opus_api_audit_safety_gates_2026_11.md` (one dated row per finding) + README row.

## Verification

Every test file importing a changed module (`-n 4 -m "not network"`), then
`scripts/local_ci.py --profile pr` (real-money-adjacent gating).
