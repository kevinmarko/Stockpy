# FMP company screener called a path that returns 404

**Status:** Fixed and live (PR #1175, merged 2026-11-16; running since the 2026-11-19 13:21 ET daemon restart). Found 2026-10-05; the fix sat uncommitted in a worktree until then.

## Problem
`data/fmp_client.py::company_screener` requested FMP stable `search-company-screener`. That path
returns HTTP 404 on this account, which the client turns into `FMPUnavailable`, so
`data/fmp_screener.py::screen_companies` and the webapp Symbol Screener (`GET /data/screener`,
`FMP_SCREENER_ENABLED` default on) degraded to an empty result instead of failing loudly. It had been
this way since the wrapper was added (2026-08-20). `docs/FMP_INTEGRATION.md` had disclosed the path as
never confirmed against a live account.

## Evidence
Live probes on 2026-10-05 through the repo's own `_fmp_get` (key never printed):
`search-company-screener` → 404; `company-screener` → 200, with the documented row fields plus an
extra `avgVolume` (which `screen_companies` does not forward).

## Fix
- `company_screener` calls `company-screener`. Docstrings in `data/fmp_client.py` and
  `webapp/src/api/types.ts` and `docs/FMP_INTEGRATION.md` name the real path.
- `tests/test_fmp_screener.py::TestCompanyScreenerEndpointPath` pins the path and the None-filtering,
  and parses a row recorded from the live endpoint end to end.

## Not done
- The screener's response is not re-verified on every run; a future FMP path change would again show
  up as an empty screener rather than an error.
- `.claude/scheduled_market_discovery_implementation_plan.md` (a scheduled FMP-screener discovery
  job) builds on this fix. It is a new capability and needs the operator's OK under the feature freeze.
