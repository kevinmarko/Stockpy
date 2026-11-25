# Data-layer sweep fixes: paper ledger NaN inputs, RAG index markers, Jules lock, sector heat, SNEQR assets (2026-11)

**Status: Fixed (2026-11-25), all latent.** Five items (P4, P7, P8, P15c, P16) from the
2026-11 `data/` bug sweep (`.claude/bug_sweep_data_layer_2026_11_findings.md`). None was
seen in production: the paths involved are default-off features, the archived options
desk, or inputs no production feed sends today. Each fix has a regression test that failed
on the old code.

## P4. Paper ledger: NaN multi-leg/roll inputs, NaN spot at option expiry

Files: `data/paper_account_store.py`, `execution/fmp_paper_broker.py`. FMP paper ledger only.

- **Symptom.** `apply_multi_leg_fill` and `apply_roll_fill` checked each leg with
  `price <= 0.0`, which is False for NaN. A NaN leg price, leg qty, `net_cash_impact` or
  fee got through validation, and `acc.cash_balance += net_cash_impact` would make cash NaN
  for good. On SQLite the NaN is stored as NULL, so in practice the write died with
  `IntegrityError: NOT NULL constraint failed: paper_account.cash_balance` (or
  `paper_positions.avg_entry_price`) instead of rejecting the order cleanly.
  `settle_expired_options` used `if quote and getattr(quote, "price", None)`: a NaN spot is
  truthy, and `max(0.0, nan - strike)` is `0.0`, so an in-the-money option settled
  `EXPIRED` worthless. The broker's `leg_price <= 0` check had the same NaN hole.
- **Root cause.** Exact `<= 0` comparisons instead of the `not (isfinite(x) and x > 0)` form
  that `apply_fill` already uses (CLAUDE.md: NaN never passes a clamp).
- **Fix.** Each leg's price and qty must be finite and > 0, and the order-level
  `net_cash_impact`, `commission_and_fees` (finite, >= 0) and `collateral_required` (finite
  when given) are checked by `_invalid_option_order_inputs`. Any failure rejects the whole
  order through the existing REJECTED path, with cash and positions untouched. A spot that
  is not finite or is <= 0 now means "spot unknown": the option is skipped this run and
  logged, never settled at zero. The broker's leg-price check is now
  `not (math.isfinite(leg_price) and leg_price > 0)`. The FILLED-row no-downgrade guard in
  `_insert_order` and the duplicate check stay as they were.
- **Tests.** `tests/test_paper_account_store.py::test_apply_multi_leg_fill_rejects_non_finite_inputs`
  (8 cases), `::test_apply_roll_fill_rejects_non_finite_inputs` (6),
  `::test_settle_expired_options_unknown_spot_skips_never_settles_worthless` (NaN, inf, -5, 0);
  `tests/test_fmp_paper_broker.py::test_submit_order_rejects_non_finite_option_leg_price`.
- **Before/after.** Before: 17 of the new store cases failed (the IntegrityErrors above, and
  `assert [{'symbol': 'AAPL 2023-01-20 $150.00 CALL', ...}] == []` for the NaN/inf/-5
  spot). The broker test failed with `'missing price for option leg' in 'insufficient funds
  or collateral for multi-leg order'`: the NaN reached the ledger. After: all pass, along
  with the rest of `tests/test_paper_account_store.py` and `tests/test_fmp_paper_broker*.py`
  (199 passed).

## P7. RAG index: "indexed" DB rows for documents the index file does not hold

File: `data/rag_index.py` (only reachable through the MCP tool gated by
`RAG_PORTFOLIO_CONTEXT_ENABLED`, default off).

- **Symptom.** `index_new_documents` wrote a `rag_indexed_docs` row for each document as it
  was added, then wrote the FAISS index once at the end, straight to its final path. A crash
  or a failed write left rows saying "indexed" for vectors that never reached disk. A
  truncated or corrupt file made the next load log a warning and start an empty index while
  every row stayed marked, so `get_unindexed_sentiment_documents` never returned those
  documents again and they were never searchable.
- **Fix.**
  - `_save_index` writes to a temp file in the same directory and `os.replace`s it in. It
    returns True only once the file is in place, and removes the temp file on failure.
  - DB markers are batched and recorded only after the save succeeds. Eviction now removes
    vectors in memory and returns the evicted ids, and their markers are deleted only after
    the save too. If the save fails, nothing is marked and the in-memory index is dropped,
    so the next run reloads what is really on disk.
  - The index is loaded before the pending query runs. If the file is missing or unreadable
    while rows claim documents are indexed, those markers are cleared
    (`_clear_indexed_markers`, using the store's `get_oldest_rag_indexed_docs` /
    `delete_rag_indexed_docs`), so the documents are re-indexed in the same run.
  - Before each add, the id is removed first (`remove_ids`), so re-adding a document whose
    marker write failed replaces its vector instead of duplicating it.
- **Tests.** `tests/test_rag_index.py::TestIndexMarkersMatchTheOnDiskIndex` (4 tests). faiss-cpu
  is not loadable in pytest workers (root `conftest.py` blocks it), so these tests install a
  fake in-memory `faiss` module into `sys.modules` for one test only.
- **Before/after.** Before: all 4 failed. A failed write returned `2` with 2 rows marked
  (`assert 2 == 0`). The write went to the final path (`writes == ['.../index.faiss']`).
  Corrupt-file and missing-file recovery re-indexed nothing (`assert 0 == 2`,
  `assert 0 == 1`). After: all pass, along with the rest of `tests/test_rag_index.py` and
  `tests/test_portfolio_context.py`. The real-faiss subprocess classes are skipped here
  because faiss-cpu is not installed in this venv, so the real `remove_ids` call is not
  exercised.

## P8. Jules dispatch lock with no stale-lock recovery

File: `data/jules_client.py` (gated by `JULES_ENABLED`, default off).

- **Symptom.** `_dispatch_lock` is an `O_CREAT|O_EXCL` lock file. A process killed while
  holding it left the file behind, and every later dispatch and approval raised
  `JulesUnavailable("Timed out waiting ...")` after 10 s until someone deleted the file by
  hand.
- **Fix.**
  - The holder writes `"<pid> <unix time>"` into the lock.
  - When acquisition fails, `_try_break_stale_lock` treats the lock as stale if its pid no
    longer exists (`os.kill(pid, 0)` raises `ProcessLookupError`) or if the file is older
    than `_lock_stale_after_seconds()`: `max(300 s, 4 × JULES_REQUEST_TIMEOUT_SECONDS + 60 s)`.
    An empty file, from a holder between `os.open` and its write, is judged by age alone.
  - A stale lock is removed at most once per acquisition, and then acquisition is retried.
  - Race safety: the lock is removed only while holding a separate `.break` lock
    (`O_CREAT|O_EXCL`). Staleness is re-checked under that lock, and the inode is compared
    just before the unlink. So two processes that saw the same stale lock cannot both break
    it and both acquire: the second finds the first one's fresh, live lock and leaves it. A
    `.break` file older than 30 s comes from a breaker killed mid-break and is removed.
  - A fresh lock held by a live process still blocks and times out as before.
- **Remaining window.** If a live holder runs past the age bound and releases its lock in
  the microseconds between the breaker's inode check and its unlink, a third process's
  brand-new lock could be removed. The holder would have to overrun the bound by minutes
  for that to happen.
- **Tests.** `tests/test_jules_client.py::TestDispatchLockStaleRecovery` (6 tests: dead pid
  recovered, over-age live pid recovered, fresh live lock still blocks, pid and timestamp
  recorded, break serialised by the `.break` lock, a non-stale lock never removed).
- **Before/after.** Before: 5 of 6 failed. The dead-pid case raised `JulesUnavailable: Timed
  out waiting for the Jules dispatch ledger lock`, the lock file was empty (`ValueError: not
  enough values to unpack`), and the helpers did not exist. The live-lock-still-blocks case
  passed both before and after. After: all 59 tests in `tests/test_jules_client.py` pass.

## P15c. Sector Heat Factor from a placeholder 0.5 midpoint; DB errors reported as "no volume"

File: `data/sector_selection_heat.py`.

- **Symptom.** `_finalize` used `x = 0.5 if hi == lo else ...`. With one sector of observed
  volume, or every observed sector tied, each one got a real-looking SHF from the placeholder
  midpoint and could be ranked and selected on it. Separately, the outer `except Exception:`
  of `compute_spec_sector_heat` returned `no_volume_observed` for every sector and logged
  nothing, so a DB error looked like an empty sentiment archive.
- **Fix.** If `hi - lo < 1e-12` (or either bound is not finite), every observed sector gets
  `shf=NaN` with `degraded_reason="no_cross_sector_range"`, and its real `news_volume` and
  `review_volume` are kept. The exception path logs at WARNING and returns
  `degraded_reason="read_failed"`. The caller,
  `sector_selection_engine._rank_one_target`, already handles a NaN SHF: the coefficient is
  NaN, the row's fields are `None`, and the row is unranked and unselected. The webapp's
  `SectorSelection.tsx` shows any reason it has no label for as the raw string, so the two
  new reasons appear verbatim. Adding labels for them would be a separate UI change.
- **Tests.** `tests/test_sector_selection_heat.py`: `test_single_sector_has_no_cross_sector_range`
  (formerly `test_single_sector_degenerate_midpoint`, which pinned the 0.5 midpoint),
  `test_all_sectors_tied_have_no_cross_sector_range`,
  `test_single_sector_without_review_channel_reports_no_range`,
  `test_store_exception_is_logged_and_not_reported_as_no_volume`, and
  `test_store_exception_degrades_to_unrankable_never_raises` (now `read_failed`). Tests that
  only needed some finite SHF now seed two sectors with different volumes: here,
  `tests/test_sector_selection_heat_lookahead.py` and
  `tests/test_sector_selection_review_populated.py`.
- **Before/after.** Before: 6 failed. For example, `assert 'no_volume_observed' ==
  'read_failed'`, and the single-sector and tied cases returned `_gaussian(0.5)`. After: all
  sector-selection test files pass (75 tests).
- **Docs.** `docs/signals/sector_selection.md` describes both new reasons.

## P16. SNEQR accepted a negative or near-zero Assets divisor

File: `data/sneqr_quality_facts.py::sneqr_quality_ratios_asof`.

- **Symptom.** `has_assets = ... and assets != 0.0` is an exact-zero check. A negative
  `Assets` value (a bad tag or a sign error) produced sign-flipped ratios, and a near-zero one
  produced exploding ratios.
- **Fix.** `math.isfinite(assets) and assets >= 1e-12` (`_DEGENERATE_ASSETS`). Anything else is
  missing, and both ratios are NaN.
- **Tests.** `tests/test_sneqr_quality_facts_periods.py::test_non_positive_or_degenerate_assets_give_nan_ratios`
  (-1200, 1e-15, 0) and `::test_positive_assets_still_divide`.
- **Before/after.** Before: the -1200 and 1e-15 cases failed, because they returned finite
  ratios. The 0 case already passed. After: all pass, along with
  `tests/test_sneqr_live_quality_facts.py`.
