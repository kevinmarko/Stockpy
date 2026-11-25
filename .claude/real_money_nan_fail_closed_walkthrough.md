# Walkthrough: real-money NaN fail-closed (2026-11-25)

## Why

The execution/ sweep (#1401, O1/O2) and the api/ sweep (#1408, O1) each found a safety control that let something through when it should have refused. Both are real-money code, so the sweeps left them for the operator. The operator approved this plan the same day.

## What changed

**Risk gate (`execution/risk_gate.py`).** Python's NaN comparisons are all False, which is the root of the bug:
- `equity <= 0` is False for NaN, so the "no account" guard didn't catch it;
- `notional > max_notional` is then False too, so the check passed.

A new `_is_finite_number()` helper closes the gap. For a risk-increasing order:
- `max_position_size` now fails closed on a non-finite equity, price, quantity, notional or limit;
- `portfolio_heat` fails closed on a non-finite equity or limit, or any open position whose unrealized P&L isn't finite. Before, those positions silently dropped out of the heat sum.
- The existing policy for *missing* data (`None` account or price means skip) is unchanged. That's a separate, older decision.

The HMM check treats a NaN probability like a missing one, per the operator. It still passes, but its reason now says "unmeasured" instead of reporting `risk-off=nan ≤ threshold` as if it had been measured.

**Macro-gate toggle (`PUT /observability/macro-gate`).** The runtime-flags store wins over `.env`, so a `.env`-only write can be silently overridden. The toggle now rewrites a stored override of the key too, using the same `sync_override_after_env_write()` that #1408 used for `PUT /llm/setting`. When it can't, the response says `ok: false` with the reason, and the webapp shows it as a warning. The toggle stays as easy to use as before, by operator decision: no typed key-name confirmation.

## What it does not change

- **No defaults change, and nothing changes with finite inputs.**
- **The Robinhood queue path is unchanged except for the HMM reason text** (see the plan's amendment). The queue defers both account-level checks to the Agentic preflight, and its context builder already maps NaN to 0.
- **Still operator items:**
  - `queue_builder._f()` writing missing values as `0.0` instead of null;
  - rejecting NaN/inf in the sizing settings themselves;
  - O5–O8 from the execution sweep.

## How it was verified

- **Both new test files were run against the old code:**
  - `tests/test_risk_gate_nonfinite_inputs.py`: 24 of 32 cases fail on the old code; the other 8 pin unchanged behaviour.
  - `tests/test_pilots_api_macro_gate_store_sync.py`: 4 of 4 fail on the old code.
- **The existing suites still pass:**
  - 128 risk-gate tests;
  - 21 pilots_api macro-gate and Observability tests;
  - 45 webapp Observability tests;
  - the webapp typecheck.
- **The quick gate and the browser check** are recorded in the PR.
