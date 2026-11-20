# FMP parameter-value refusal — walkthrough (2026-11-20)

Plan: `.claude/fmp_param_value_refusal_implementation_plan.md`. Found while diagnosing why the
agentic burn-in had 0 completed cycles (that turned out to be the HMM regime gate blocking every
queued buy since 2026-11-16 during a real selloff — SPY −6.3 % over 20 days, VIX 17.5 → 31.5 —
which is the gate working, not a bug; nothing changed there).

## What was measured
- `historical-price-eod/dividend-adjusted?symbol=^VIX` → 402 "Premium Query Parameter: 'Special
  Endpoint : This value set for 'symbol' is not available under your current subscription …";
  the same endpoint → 200 for SPY. `batch-quote` → 402 "Restricted Endpoint …".
- Before the fix, on the operator's Mac: after one `^VIX` bars request, SPY and AAPL were refused
  with zero network ("out of plan; request skipped") and served by yfinance; in a fresh process
  both came from FMP. The daemon (pid 39874) had not latched the bars endpoint at the time.

## Fix
`data/fmp_client.py::_refused_param_value` recognises the value wording on a 402/403 or a 200
entitlement body; `_mark_param_value_dead` skips only `path?<param>=<value>` for the process
(`_fmp_dead_param_values`, INFO once, not in `fmp_plan_skips.json`), checked in `_fmp_get` before
each request; `reset_fmp_rate_limiter` clears it. Endpoint refusals are unchanged.

## Verification
- `tests/test_fmp_client_param_value_refusal.py` (12 after the news case) + `tests/test_fmp_client.py` +
  `tests/test_fmp_client_key_redaction.py`: 139 passed.
- `/verify`: ruff F821/F822/F823/E9 clean; `make ci` 15314 passed, 29 skipped, 0 failed.
- Live on the Mac, patched module loaded from `/tmp` (checkout untouched): `^VIX` refused once
  and then skipped with zero network; SPY and AAPL served by FMP in the same process; endpoint
  not out of plan; stats calls 3 / successes 2 / failures 1 / skipped 1.
- `make local-ci`: lint, offline (15314 passed), coverage, slow, webapp typecheck/test/build, bandit, pip-audit PASS; ml-audit and ml-lookahead SKIPPED (no watched path changed).

## Not done / disclosed
- (Confirmed after the PR opened) `news/stock` was the same bug: `from=2024-01-01` → 402 "value
  set for 'from'" while recent news is 200; the old code latched company news for the process.
  Covered by the same fix; test added.
- A running daemon keeps the old behavior until it restarts (operator's call).
