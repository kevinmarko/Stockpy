# Plan: macro-gate toggle store sync + risk gate fails closed on NaN

Operator-approved 2026-11-25 (plan mode). Executed on branch `real-money-nan-fail-closed`.

## Context

Today's api/ and execution/ bug sweeps (#1408, #1401) found two real-money issues and left them as operator items. The operator asked for them to be fixed (2026-11-25).

1. **The macro-gate toggle can silently fail to re-enable the veto.**
   - `PUT /observability/macro-gate` (`api/pilots_api.py::put_macro_gate`) writes `MACRO_REGIME_GATE_ENABLED` to `.env` only.
   - The runtime-flags store beats `.env`. So if the gate was turned off through the Feature Flags editor (which stores an override), turning it back on from the Observability toggle returns success while the stored `false` keeps the recession/credit BUY veto bypassed.
   - `MACRO_GATE_WRITES_ENABLED=true` in the live `.env`, so this endpoint is reachable today.
2. **The pre-trade risk gate passes on NaN.**
   - Every comparison with NaN is False, so in `execution/risk_gate.py` a NaN equity, price or quantity skips the "≤ 0" guards and then passes `notional > max_notional`. A probe passed a 1e9-share BUY.
   - `portfolio_heat_check` leaves a NaN `unrealized_pl` out of the heat sum, and a NaN equity makes heat NaN, which passes.
   - `hmm_regime_check` reports a NaN probability as "risk-off=nan ≤ threshold".

Operator decisions, 2026-11-25:
- **Keep the toggle easy to turn off and on.** No typed key-name confirmation; the existing reason box stays as it is.
- **HMM:** an unmeasured probability (NaN) is treated like a missing one (skip), with an honest reason. No new blocking.

## Changes

### A. Macro-gate toggle keeps the runtime-flags store in step (`api/pilots_api.py`)
- After the `.env` write, call `runtime_flags_writer.sync_override_after_env_write("MACRO_REGIME_GATE_ENABLED", ...)` through `_sync_macro_gate_store_override`, which never raises.
- The response adds `ok`, `store_override_synced` and `store_conflict`. A stored override that could not be rewritten gives `ok=false` and a reason, never a silent success.
- Docstring: records the operator decision of no DANGEROUS_KEYS key-name echo on this toggle.
- Webapp: `types.ts` gets the three fields, `mock.ts` returns `ok: true`, and `Observability.tsx` shows a warn notice when `ok === false`.

### B. Risk gate fails closed on non-finite inputs (`execution/risk_gate.py`)
- New helper `_is_finite_number()`. It applies only to risk-increasing orders; SELLs and exits are unchanged.
- `max_position_size_check`: a non-finite equity, price, quantity, computed notional or limit fails closed. A `None` account or price keeps the skip policy.
- `portfolio_heat_check`: a non-finite equity or limit, or any position with a non-finite `unrealized_pl`, fails closed and names the symbols.
- `hmm_regime_check`: NaN takes the `None` path (pass), with the reason "unmeasured".
- Finite inputs give identical verdicts. No setting or default changes.

### Out of scope (remain operator items)
- `queue_builder._f()` writing missing values as `0.0` instead of null (O3/O4). This is a queue-schema change and needs its own plan.
- `allow_inf_nan=False` on the sizing settings: it carries a startup-crash trade-off, and the use-time guards from #1400 already fail closed.
- O5–O8 from the execution sweep.

## Tests
- `tests/test_risk_gate_nonfinite_inputs.py` (32 cases; 24 fail on the old code, the other 8 pin the unchanged behaviour).
- `tests/test_pilots_api_macro_gate_store_sync.py` (4 cases, all fail on the old code).
- `webapp/src/screens/Observability.test.tsx`: a conflict-notice case, and the fixtures carry the new fields.

## Docs
- `docs/architecture/execution.md`, risk-gate bullet.
- Two write-ups in `docs/known_issues/`, with README rows.
- Resolution notes in `.claude/bug_sweep_{api,execution}_2026_11_findings.md`.
- This plan, plus the task and walkthrough files.
- CLAUDE.md / AGENTS.md: no rule change.

## Verification
- The targeted gate, queue, pilots_api macro-gate and runtime-flags tests.
- Webapp typecheck and the Observability tests.
- `make local-ci ARGS="--profile quick"` (#1392: real-money changes take the quick gate while live trading is off).
- A mock-mode browser check of the Observability toggle.

## Amendment during the build (2026-11-25)

The plan said the gate's NaN fix would reach the Robinhood queue, and planned a test that a NaN price through the real `build_execution_queue` gives `allow_place=false`. Reading the queue builder showed that claim was wrong:
- `QUEUE_DEFERRED_CHECKS = ACCOUNT_LEVEL_CHECKS` skips `max_position_size` and `portfolio_heat` in the queue, because the Agentic preflight owns them.
- `_build_risk_context` coerces every value through `_f()`, which maps NaN and inf to 0 before the gate sees them.

So part B hardens the **paper** order path (`OrderManager`); for the queue the only change is the HMM check's reason text. The queue test was dropped rather than written to pass for the wrong reason.
