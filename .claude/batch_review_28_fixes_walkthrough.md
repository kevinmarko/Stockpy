# Batch review 28 fixes: walkthrough

Review: Message Batches API, two lenses, batch `msgbatch_01QqGS9FsptHvGSZZDFyD5de`; worst case $13.66, actual
$6.22. Findings in `docs/known_issues/batch_review_28_fixes_2026_12.md`.

- **br001.** `run_job` went through `ensure()` (manifest 1) and built its own (manifest 2). `_ensure_outcomes`
  is the shared loop. Test: a spy on `_manifest` sees one call; a second test pins the unreadable-store mapping.
- **br002.** `cache_put` prunes by `stored_at`. Test: an old entry is gone, a fresh and an unparseable one stay.
- **br003.** One `get_alert_provider()` per batch. Existing generator fakes in the dispatcher tests gained
  `**_kw` for the new keyword.
- **br004.** `remaining_orders` adds trims only for entries. Test: free cash of -$0.03 and no entry gives no order.
- **br005/br012.** `wait_turn` credits lock-wait time. Tests use a fake clock and a `fcntl` stand-in that
  advances it while "blocked".
- **br008/br009.** Semaphore resized per batch (peak concurrency 4 then 8 observed); `is_set()` read once
  (an event that flips mid-loop is counted as a deadline).
- **br010.** The unreadable-ledger reject text no longer starts with `participation cap (`. `OrderManager`
  is the only prefix consumer (`git grep`); the capped-exit record is unchanged.
- **br011.** `get_cik_status` returns the map flag from inside `get_cik`'s branches; a fill that lands during
  the failure branch no longer reads as `no_cik`.
