# Lab wave 2 — L13 walkthrough

## Stage 1 (coverage-only pass)
- `validation/lab_events.py`: `usable_events(..., require_estimate=True)`; `False` skips `null_estimate` and
  `filled_estimate` (L7 always uses the default). `filled_estimate_mask` factored out.
- `validation/lab_announcement.py`: `usable_announcements`, `estimate_rows_kept`, `event_ears`, `top_ear_flags`,
  `l13_intervals`, `l13_window`, `comparison_start`, `cash_days`, `l13_coverage`. Readings fixed in the study
  file's dated note of 2026-12-21.
- `scripts/lab_backtest.py`: `l13` registered as a coverage study; `run_l13_coverage` and
  `announcement_coverage_lines`; `--study l13` without `--coverage-only` exits 1.
- Tests: `tests/test_lab_l13_announcement.py` (synthetic events and bars only).

## Coverage note (real data, run by the coordinator 2026-12-21)
Study start 2005-01-01 (L13's own 80% start agrees with L7's), comparison start 2005-01-03, 0 cash days in both
arms; recorded in the study file. No return, EAR or rank was read.

## Stage 2 (books)
- `validation/lab_announcement.py`: `l13_schedules`, `l7_overlap`, `subset_schedule`, `event_keys`.
- `scripts/lab_backtest.py`: `run_l13` (raw d_t, both arms gated, exploratory overlap and disagreement books);
  `FETCHED_INPUTS["l13"]` so a freeze with a failed fetch is refused. No lottery books (L11's PR #1746 adds the
  shared `wave2_lottery_books`; a follow-up wires it in and L13's freeze is held until then), so the wave-2
  lottery guard reads "unavailable", never pass or fail.
- `scripts/lab_scheduler.py`: `l13` in `GROUP_ORDER` (from2004 bars, L7's dated events cache). Merged with main
  after L12 (#1745): L12's generic wave-2 handling (no L9 window, the group's wave-2 report as `wave2_guards`
  beside each guards-log line) covers L13, so my own `guard_report(family=)` / `log_guards` change was dropped
  in favour of main's.
- Tests: `tests/test_lab_l13_announcement.py` (incl. the lookahead perturbation and its mutation check);
  `tests/test_lab_scheduler.py` updated for L13's place in a pass.

## Review fixes (#1748, 2026-12-21)
- Events: `load_l13_events` (own dated cache, then the sleeve builder's reuse store, read only, via `l7_reuse_plan`,
  then one admitted FMP job for the rest; refusal exits 75). `fmp_client.earnings` / `fmp_feeds_company.fetch_earnings_rows`
  take an optional `job=` (default call unchanged). Scheduler: `EXTRA_CACHES["l13"] = l13_events`,
  `STORE_FILES["l13"] = --events-store l7_events_store.json`.
- Guard B: merged main with #1746 and wired `wave2_lottery_books` / `wave2_lottery_block` into `run_l13`.
- Study-file note discloses the `no_entry_session` events in the threshold pool.
