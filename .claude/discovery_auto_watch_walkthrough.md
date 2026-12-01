# Discovery auto-watch: walkthrough

Operator request (2026-12-01): scan, then add the candidates to the watchlist automatically; keep at
most 400 active names, rotating by signal; remove names that read SELL for a week. After review the
operator chose to start the limit at 250 (data-fetch timeout risk) and that a candidate may only
replace a name rated the same or worse.

## What changed
- `pilots/discovery_watchlist_sync.py` (new): release, SELL-day count, SELL removal, scan import with
  the limit. State and removal log: `OUTPUT_DIR/discovery_watchlist_state.json`.
- The webapp's Watch action and the agentic-discovery skill's "track" claim the name (`release`),
  before and after the file write.
- `pilots/watchlist_writer.py`: appends and rewrites hold a thread lock plus an `fcntl.flock` sidecar
  (`watchlist.txt.lock`, gitignored), since `ml/forecast_backfill.py` rewrites the file from another
  process. The state file is locked the same way. Rewrites are atomic.
- Root `conftest.py`: the loader and every writer redirect the repo's own `watchlist.txt` to a
  per-test file.
- `DiscoveryWatchlistStep` runs just before `StateSnapshotStep`, so a change applies next cycle.
- Only names the step added, still listed once under its own header, can be removed. Everything on
  the watchlist before this ships (including the 2026-12-01 hand-added block) is permanent.
- Holdings unknown (account snapshot failed or stale, Agentic holdings stale or corrupt, a paper
  ledger unresolved or unreadable): nothing is removed.

## Removal and safety rules (after review)
- SELL removal needs the full count AND this cycle's measured reading to be SELL. Days keep counting
  while a name is held.
- "In a row": the count starts again when the last counted day is more than 3 NYSE sessions back.
- A rating-dropped, unheld name whose last reading was SELL is removed (`rating_dropped_sell`, same
  cooldown); without this it would get no readings and stay forever.
- Rating drops unreadable (`excluded=None`): SELL-count removals only; the import is deferred.
- The state records the watchlist path. Another path, or a missing file with managed names, means the
  run does nothing, so another checkout cannot release names or consume the scan.
- A strategy-engine failure or a `coverage_floor` "insufficient data" HOLD is no reading.
- At the limit a newcomer replaces only a name rated the same or worse.
- `WATCHLIST` env var: the universe is the union of it and the file
  (`data/portfolio_sync.py::load_env_watchlist`), so the file is managed regardless. The earlier
  "env var takes precedence" skip was wrong. The Watch endpoint's 409 is unchanged.

## Defaults that change (ships on)
`DISCOVERY_AUTO_WATCH_ENABLED=True`, `DISCOVERY_AUTO_WATCH_MAX_ACTIVE=250`,
`DISCOVERY_AUTO_WATCH_SELL_DAYS=5`. The universe grows toward 250 active watchlist names (more with
held and paper names); new names can be
paper-traded, and a BUY can reach the Robinhood queue under its existing gates. No real-money
setting changes.

## Known limits
- 250 is not proven safe either: the data step took 137 s at 235 symbols against a 180 s fetch
  limit. Watch it before raising the limit.
- Today about 212 names are active, so about 38 slots are free before rotation starts.
- A deliberately switched-off paper ledger is not consulted for held names.
- The limit counts watchlist names minus rating auto-drops. Held, discovered and retained symbols are
  extra, so the cycle's universe can exceed 400.
- Names only in the `WATCHLIST` env var do not count toward the limit, and one listed in both places
  stays in the universe after its file line is removed.
- A shell append or editor save to `watchlist.txt` during the step's rewrite (a few milliseconds)
  could be lost: it takes no lock.
- Removal leaves empty header blocks in the file.
- The Discovery screen's wording is not updated here (separate task).

## Dry run on copies of the live files (2026-12-01, rerun with the final code, limit 250)
- Current watchlist and today's scan: 0 added, 0 removed, file byte-identical.
- Watchlist without today's hand-added block: 25 added under one header, BUY first.
- Replaying today's actions over five trading days: the 15 SELL names removed on the fifth; the 10
  others stay. Live watchlist unchanged; no live state file created.
- Rating drops read: 41. Held and paper-held symbols protected: readable.
