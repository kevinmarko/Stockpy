# Batch review 20 fixes: walkthrough

Reviewed PRs #1642-#1645 (base 0f7bc6f6); 16 findings, 4 fixed, 12 closed with a reason (see `docs/known_issues/batch_review_20_fixes_2026_12.md`).

Code changes: `data/split_calendar.py` (shared `canonical_symbol`, non-blocking no-fetch lock, dropped-row warning), `execution/paper_corporate_actions.py` (re-export, warn-once set), `tests/_process_global_caches.py` (registry entry).

Fail-before (unchanged source, three test files): 6 failed, 159 passed. The failures were the two br001 tests in `test_split_calendar.py`, the br001 test in `test_split_basis.py`, `test_br002_no_fetch_read_does_not_wait_for_a_fetching_thread`, `test_br003_dropped_rows_are_counted_in_one_warning`, and the br004 test (two WARNINGs instead of one). `test_br002_no_fetch_read_still_serves_the_disk_copy_when_the_lock_is_free` and the br003 clean-payload test are regression pins that pass before and after. Output: scratchpad `br20/fail_before.txt`.

After: the eight targeted files give 298 passed.
