# Paper stale-quote reject hygiene: walkthrough (backlog D5)

## What changed
- `execution/stale_quote_rejects.py` (new): a per-ET-session tally of stale-quote rejects,
  keyed `(session, SYMBOL, side)`, guarded by one lock, capped at 1000 keys, with old sessions
  dropped. A quote age that cannot be measured is stored as None.
- `execution/fmp_paper_broker.py`: at the existing stale reject it calls
  `stale_quote_rejects.record(...)`. The reject itself is unchanged. The broker's own line is a
  WARNING the first time and INFO with `#N` after that.
- `execution/order_manager.py`: the "Order not accepted" line is logged with `logger.log(level, ...)`.
  The level is INFO only when the message starts with `Stale quote` and the session count is >1.
  Every other case keeps ERROR. The returned result is identical.
- `main_orchestrator.py`: a new top-level snapshot field, `paper_stuck_exits`, filled by
  `_paper_stuck_exits_for_snapshot()`. It reads the open main_pipeline long positions with
  `PaperAccountStore(readonly=True).open_positions_by_strategy` and filters the tally to SELL
  rejects made for main_pipeline. It is `[]` when nothing is stuck and `null` when the data
  cannot be read.
- Tests: `tests/test_fmp_paper_broker_stale_quote_reject_hygiene.py` (12 tests), a parity pin,
  and a `RESETTABLE` registry entry.

## Evidence
- Before the fix, with `origin/main`'s broker, OrderManager and orchestrator and the new tests:
  5 failed, 7 passed. The failures were the ERROR→INFO level, the broker recording, and the
  three snapshot tests. The 7 that passed are tally unit tests and guards that behaviour is
  unchanged.
- After the fix: 12 passed. The broker, OrderManager, snapshot-parity and cache-isolation files
  gave 240 passed. All 45 test files importing the touched modules gave 2268 passed, 3 skipped.
- `scripts/local_ci.py --profile quick`: all selected steps passed (the table is in the PR).

## Notes
- The tally is per process (the daemon), so a restart starts the count over.
- The tally stores one strategy list per key, so a sleeve's stale SELL of the same symbol shares
  the count. `paper_stuck_exits` lists only rejects that main_pipeline made.
