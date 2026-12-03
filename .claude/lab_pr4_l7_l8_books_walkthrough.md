# Lab PR 4: L7 and L8 books (walkthrough)

## What changed
- **L7** (`validation/lab_events.py`, end of module): `l7_schedules` builds `all_reporters` and
  `top_surprise` from the coverage pass's usable events. Membership is the latest monthly rebuild
  on or before the report; the surprise divides by the split-adjusted close of the session before
  (`split_adjusted_close`, no dividend adjustment); entry at the next session's close; 60-session
  holds, restarted by a qualifying new event, never doubled (`holding_intervals`); equal weights
  reset only on sessions the set changes (`event_schedule`); top = s > 0 at or above the numpy
  80th percentile of the trailing 63-session window including the event's own session
  (`top_surprise_flags`).
- **L8** (`validation/lab_value.py`): `earnings_yield_asof(..., market_cap=, check_market_value=)`
  adds the share-class screen (`mv_mismatch`, `no_mv_check`); `l8_schedules` ranks E/P within each
  peer group and bands 20/40 per group (`round_count` half up, at least one;
  `group_banded_selection`); `build_l8_books` simulates it net of `TieredCostModel`.
- **FMP**: `data/fmp_client.py::historical_market_cap` (4-year windows, raises on any failed
  window, never a partial history).
- **Runner** (`scripts/lab_backtest.py`): `run_l7`, `run_l8`, `l7_event_inputs`,
  `fmp_fetch_market_caps`, `--mcap-cache`; `COVERAGE_ONLY_STUDIES = ()`. L7 gates its two arms;
  L8 gates `cheap` and `equal_weight`. Neither gates the random control. Both carry guard B's
  `e_t_vs_equal_weight`.
- **Scheduler**: L8's market-value cache (`MORE_CACHES`); the `"<group> frozen"` guard-log line is
  written by `freeze_read` itself, so a failed L9 window no longer holds back or moves a group's
  read date (the coordinator's audit claim was true: `finish_group` returned before `log_guards`
  when `freeze_window` failed). The later line is `"<group> lottery window"`.
- **Live**: `LIVE_GROUPS` += L7, L8; cadence `event` for L7 (`no_change` records on quiet
  sessions, ignored by planning/replay/stops, counted by the missing-target check); L8 quarterly;
  builder families `l7`/`l8`; L7's paper leg reads pre-report estimate snapshots
  (`OUTPUT_DIR/lab_sleeves/l7_estimates/`).

## Verification
See the commit message / report: targeted tests and `scripts/local_ci.py --profile quick`.

## How to run on the Mac
Nothing is run on the Mac before merge (operator, 2026-12-02). Do **not** run the L7 or L8 read
(with or without `--freeze`) before it freezes: that computes the group's returns before the
pre-registered read. The nightly scheduler freezes both reads on its first pass after merge, and
L8's freeze enforces the point-in-time check itself (below).

## Follow-up, 2026-11-30 (later): operator decisions 3 and 4, review fixes
- **Start (decision 3).** `execution/lab_registry.py`: L7 and L8 carry `START_AFTER_FREEZE_RULE`
  and no planned dates; `reads_from_start(start)` moves the registered 2027-04-01 / 2028-01-03 by
  `start - 2027-01-04`. `execution/lab_eligibility.py::first_fill_after` gives the first fill day
  of the group's cadence after the read date (never before `PAPER_LAB_START_DATE`); the record
  carries `fidelity_read` / `edge_read`; `decided_groups()` feeds `pilots/lab_scoreboard.py`
  (payload `lab_decided`); `pilots/experiments.py` rows say "set when decided". The builder's
  first fill buys the book open that day.
- **Fail closed (4(a)).** `scripts/lab_backtest.py`: `fetch_failures`, `report["fetch"]`,
  `_refuse_freeze` before any return (exit `FREEZE_REFUSED_EXIT` = 3), `edgar_fetch_value_facts`
  returns `None` on a failure and `{}` only for "no facts"; `scripts/lab_scheduler.py::
  log_freeze_refused` (guard-log `"<file> freeze refused"`, an error push, retried);
  `scripts/lab_sleeve_build.py::FetchIncomplete` (no L7/L8 target on such a night).
- **PIT check (4(b)).** `validation/lab_value.py::mv_check_by_year`, `pit_verdict`, `PIT_*`;
  `--coverage-table`; thresholds in `l8_value.md` written before any run.
- **Exploratory (4(c)).** `lab_events.split_check(bounded=True)`,
  `lab_backtest.bounded_split_d_t` -> `exploratory.d_t_bounded_split_flag`.
- **Snapshots from merge (4(d)).** `SleeveBuilder.snapshot_l7_estimates` on every pass (all
  candidates, the reads' cache name), until L7 is decided not to trade.
- **Review.** lr004/lr028 (ET date + actual guard), lr008/lr022 (event books compared with the
  frozen book going in: `catch_up` targets), lr010 (rehearsal `symbol_cache_dir`), lr011 (freeze
  needs gate and registered start, L7/L8), lr012 (write-once freeze), lr025-lr027 tests;
  lr005/lr029 disclosed in the L7 note; lr006/lr013 (draft-note UTC date) left to
  `lab-live-review-fixes`, which owns the scheduler's ET dates.
- **Webapp.** `webapp/src/api/mock.ts`: L7/L8 scoreboard rows have no read date until decided
  (honest fixture); no type change.

## Follow-up, 2026-12-02: the PIT check gates L8's freeze (operator decision)
- `scripts/lab_backtest.py::_refuse_freeze_pit`: `--study l8 --freeze` computes `pit_verdict`
  (via `run_l8_coverage`, before any book or gate) and refuses, writing nothing, unless it is
  `pass` or `bring_to_operator`. `unmeasurable`, missing or unknown exits `FREEZE_REFUSED_EXIT`
  (3, retried next pass); `abort` exits `PIT_ABORT_EXIT` (4).
- `scripts/lab_scheduler.py::log_pit_abort`: an abort writes the `.pit_abort_<file>` marker, one
  `"<file> freeze refused (pit abort)"` guards-log line and one push; later passes skip the group
  (no re-fetch). Removing the marker is the retry.
- Thresholds (`PIT_*`) unchanged. Tests: `tests/test_lab_backtest_l7_l8_books.py` (abort,
  unmeasurable, real-check-unmeasurable, missing, pass, dry-run/L7 untouched) and
  `tests/test_lab_scheduler.py` (abort recorded once and not retried; unmeasurable retried).
- Docs: dated 2026-12-02 notes appended to `docs/experiments/l8_value.md` and `lab_README.md`.
- **Amendment (operator, same day).** `bring_to_operator` no longer freezes: `lab_backtest` exits
  `PIT_REVIEW_EXIT` (5) unless `--accept-pit-coverage`; the scheduler records it once
  (`.pit_review_<file>` marker with verdict, reasons and by-year table; guards-log line
  `"<file> freeze refused (pit coverage, with the operator)"`; one push) and skips the group.
  `python -m scripts.lab_scheduler --release-pit-coverage l8` writes the write-once
  `.pit_release_<file>`; the next pass freezes with `--accept-pit-coverage`. A release never
  overrides abort, unmeasurable or missing. Only `pass` freezes without a release.
