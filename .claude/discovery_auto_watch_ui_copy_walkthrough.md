# Discovery auto-watch wording: walkthrough

## What changed
- The Discovery subtitle no longer says "not automatically": scans come from the
  agentic-discovery skill (operator or scheduled task); the app runs none.
- A note under it follows `auto_watch` from the API. It says the auto-watch also adds SELL and
  HOLD names, which the list (BUY and unscored only) does not show.
- Watch on a listed name shows that auto-watch will not remove it (`release()` in
  `post_agentic_watch`).
- Fixed in passing: the "As of" line was half clipped by a negative top margin.

## Limits of the wording
- "Will not remove it" is scoped to the auto-watch. The separate three-strike fetch-failure rule
  (`record_fetch_failures`, forecast backfill) can still drop a ticker that returns no data.
- `release()` never raises. If saving its state file fails, the response is unchanged and the name
  stays managed; the API does not report that case.

## Verification
- Vitest: screen, help, TabGuide, StrategyHealth, Models (124 passed) and the other suites using
  the discovery mock (191 passed).
- pytest: `test_pilots_api`, `test_pilots_strategy_matrix`, `test_discovery_watchlist_sync`,
  `test_measure_settings_census` (518 passed, 2 skipped).
- `make local-ci --profile quick --skip webapp-build,webapp-test`: lint, webapp typecheck, bandit
  passed; ML steps skipped (no watched path).
- Not run: full offline suite, full webapp tests and build (not on the 16 GB Mac; nightly covers).
- Dev server (mock data): note, both Watch result lines, help term, 375 px width, no console
  errors. Not checked against the live backend.
