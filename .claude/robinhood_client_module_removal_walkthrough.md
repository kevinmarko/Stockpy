# Walkthrough: `data/robinhood_client.py` removed (2026-11-20)

## Why it could go
- **Only reachable from a worker that never calls it.** `RobinhoodClient.login()`
  refused unless `RH_LOGIN_WORKER=1`, and only the isolated login worker sets
  that, and the worker never touched this class. So `is_authenticated` was never
  true in a normal process.
- **The Robinhood Lists branch never ran.** `build_sync_report` read Robinhood
  "Lists" only `if client is not None`, and no production caller passed one.
- **Since the 2026-08 device-approval fix**, the universe has been holdings,
  watchlist files, scan candidates and `DEFAULT_TICKERS`. Robinhood Lists were
  never part of it.

## What changed for the operator
- **Nothing in the universe.** The same production-shaped inputs (a
  held-positions snapshot, two watchlist files, no client) produced
  byte-identical `resolve_universe("all")` and sync-report output on `main` and
  on this branch.
- **Credential masking stays on.** `ROBINHOOD_USERNAME`/`ROBINHOOD_PASSWORD` are
  no longer Settings fields. If an old `.env` still has them, startup ignores
  them (`extra="ignore"`) and the settings readers still mask them (`SECRET_KEYS`).
- **Robinhood Lists would be a new feature.** Feeding them into the universe
  would need operator approval under the freeze. The `agentic-discovery` skill
  already brings Robinhood *scans* in through the MCP.

## Two lessons from the verification
1. **An empty comparison passes.** The first main-vs-branch run printed
   "IDENTICAL" because both scripts had crashed (the import path was wrong) and
   both output files were empty. Checking that each file is non-empty
   (`test -s`) turned that silent false pass into a visible error.
2. **Point a guard at the real hazard, not at a class.** The old test patched
   `RobinhoodClient.login` to prove `resolve_universe` never logs in. It now
   patches `robin_stocks.robinhood.login`, which catches any login path.
