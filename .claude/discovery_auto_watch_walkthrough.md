# Discovery auto-watch: walkthrough

Operator request (2026-12-01): scan, then add the candidates to the watchlist automatically; keep at
most 400 active names, rotating by signal; remove names that read SELL for a week.

## What changed
- `pilots/discovery_watchlist_sync.py` (new): release, SELL-day count, SELL removal, scan import with
  the limit. State and removal log: `OUTPUT_DIR/discovery_watchlist_state.json`.
- `DiscoveryWatchlistStep` runs just before `StateSnapshotStep`, so a change applies next cycle.
- Only names the step added, still listed once under its own header, can be removed. Everything on
  the watchlist before this ships (including the 2026-12-01 hand-added block) is permanent.
- Holdings unknown (snapshot failed, or any paper ledger unreadable): nothing is removed.

## Defaults that change (ships on)
`DISCOVERY_AUTO_WATCH_ENABLED=True`, `DISCOVERY_AUTO_WATCH_MAX_ACTIVE=400`,
`DISCOVERY_AUTO_WATCH_SELL_DAYS=5`. The universe grows toward 400 active names; new names can be
paper-traded, and a BUY can reach the Robinhood queue under its existing gates. No real-money
setting changes.

## Known limits
- The limit counts watchlist names minus rating auto-drops. Held, discovered and retained symbols are
  extra, so the cycle's universe can exceed 400.
- If the rating store cannot be read it reports no drops, so more names count as active.
- A shell append to `watchlist.txt` during the step's rewrite (a few milliseconds) could be lost.
- Removal leaves empty header blocks in the file.
- The Discovery screen's wording is not updated here (separate task).

## Dry run on copies of the live files (2026-12-01)
- Current watchlist and today's scan: 0 added, 0 removed, file byte-identical.
- Watchlist without today's hand-added block: 25 added under one header, BUY first.
- Replaying today's actions over five trading days: the 15 SELL names removed on the fifth; the 10
  others stay. Live watchlist unchanged; no live state file created.
