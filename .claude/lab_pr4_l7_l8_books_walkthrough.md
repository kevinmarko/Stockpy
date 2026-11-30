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
Dry runs (nothing frozen), reusing the scheduler's 2026-11-27 caches:

    python -m scripts.lab_backtest --study l7 --end 2026-11-27 \
      --candidates-file ~/.stockpy_local/output/lab_studies/lab_candidates.txt \
      --exclude-file ~/.stockpy_local/output/lab_studies/lab_exclusions.txt \
      --bars-cache ~/.stockpy_local/lab_caches/scheduler/from2004_bars_2026-11-27.pkl \
      --events-cache ~/.stockpy_local/lab_caches/scheduler/l7_events_2026-11-27.pkl

    python -m scripts.lab_backtest --study l8 --end 2026-11-27 \
      --candidates-file ~/.stockpy_local/output/lab_studies/lab_candidates.txt \
      --exclude-file ~/.stockpy_local/output/lab_studies/lab_exclusions.txt \
      --bars-cache ~/.stockpy_local/lab_caches/scheduler/from2009_bars_2026-11-27.pkl \
      --facts-cache ~/.stockpy_local/lab_caches/scheduler/l8_facts_2026-11-27.pkl \
      --mcap-cache ~/.stockpy_local/lab_caches/scheduler/l8_mcaps_2026-11-27.pkl

The frozen reads are made by the nightly scheduler (`python -m scripts.lab_scheduler`), which
adds `--freeze` and `--guard-window-start`.
