# FMP parameter-value refusal must not latch the endpoint — implementation plan (2026-11-20)

## Problem (measured)
`_fmp_get` latches an endpoint for the process on any plan-restriction 402/403/200 body. FMP's
"Premium Query Parameter … value set for 'symbol'" refusal is about one value (`^VIX` on the
dividend-adjusted bars endpoint, which serves SPY/AAPL with 200), so one index request disabled
FMP bars for every later symbol in the process (reproduced live on the operator's Mac).

## Change (bug fix, freeze-allowed; no new setting)
1. `data/fmp_client.py`: `_refused_param_value(path, params, source)` detects the value wording;
   `_mark_param_value_dead` records `path?<param>=<value>` in `_fmp_dead_param_values` (INFO once,
   not persisted). `_fmp_get` checks those keys before a request and uses them instead of
   `_mark_endpoint_dead` on the 402/403 and 200-entitlement-body paths. `reset_fmp_rate_limiter`
   clears the set. Endpoint refusals ("Restricted Endpoint", bare 403) unchanged.
2. Tests: `tests/test_fmp_client_param_value_refusal.py` (verbatim measured body).

## Docs
`docs/FMP_INTEGRATION.md` (latch paragraph), `docs/architecture/data-layer.md` (entitlement
boundary), `docs/architecture/testing.md`, new `docs/known_issues/fmp_param_value_402_latched_whole_endpoint.md`
+ README row. CLAUDE.md/AGENTS.md: no rule changed.

## Verification
Targeted FMP client tests, `/verify` (ruff + `make ci`), `make local-ci`, and a live check on the
Mac loading the patched module from a temp copy (checkout untouched): `^VIX` refused, SPY/AAPL
then served by FMP in the same process.
