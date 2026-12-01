# Discovery auto-watch wording: walkthrough

## What changed
- The Discovery subtitle no longer says "not automatically": scans come from the
  agentic-discovery skill (operator or scheduled task); the app runs none.
- A note under it follows `auto_watch` from the API. It says the auto-watch also adds SELL and
  HOLD names, which the list (BUY and unscored only) does not show.
- Updated after PR 1603 merged with review fixes: limit 250 with same-or-worse rotation, the
  rating-dropped SELL removal, and `WATCHLIST` now blocking only the Watch button.
- Watch on a listed name shows that auto-watch will not remove it (`release()` in
  `post_agentic_watch`).
- Fixed in passing: the "As of" line was half clipped by a negative top margin.

## Limits of the wording
- "Will not remove it" is scoped to the auto-watch. The separate three-strike fetch-failure rule
  (`record_fetch_failures`, forecast backfill) can still drop a ticker that returns no data.
- `release()` never raises. If saving its state file or taking its lock fails, the response is
  unchanged and the name stays managed; the API does not report that case.

## Verification (after merging `main` with PR 1603)
- Vitest: screen, help, TabGuide, StrategyHealth, Models (125 passed) and the other suites using
  the discovery mock (192 passed).
- pytest: API, AST guard, auto-watch sync and step, watchlist writer, settings census/liveness/
  reference, artifact-naming and doc-sync files (765 passed, 3 skipped).
- `make local-ci --profile quick --skip webapp-build,webapp-test`: lint, webapp typecheck, bandit
  passed; ML steps skipped (no watched path).
- Not run: full offline suite, full webapp tests and build (not on the 16 GB Mac; nightly covers).
- Dev server (mock data): note and help term re-checked after the merge, no console errors. The
  Watch result lines and 375 px width were checked before it. Not checked against the live backend.
