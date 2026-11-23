# Walkthrough: daemon interval wake, durable run rows, log noise (2026-11-23)

Bug fixes and observability only (allowed under the feature freeze). Nothing changes which symbols
trade, what bars are served or stored, or any order path. **Takes effect at the next daemon
restart**; the live daemon was not restarted from this work.

## 1. Interval wait resets (`desktop/daemon_runtime.py`)
- `set_interval()` returns early (DEBUG log, no wake) when the value is unchanged and the timer
  thread exists. `PUT /automation/schedule/interval` always calls it; `PUT /interval` too.
- `anchor_pending` → monotonic `self._last_tick` (module `_monotonic()` so tests use a fake clock).
  Reset at the top of each `_timer_loop`; seeded once in `_next_interval_wait` from the true age of
  the last persisted cycle start (`_anchor_elapsed_seconds`, split out of
  `_anchored_first_interval_wait`); set to now when a wait runs out (including gated ticks) and
  after a delayed overrun trigger; cleared while parked.
- Wait = `clamp(interval - (now - _last_tick), min(60, interval), interval)`. At +3000 s,
  `set_interval(1800)` → 60 s, `set_interval(7200)` → 4200 s.

## 2. Killed cycles leave a row (`desktop/run_history_store.py`, daemon)
- `RunHistoryStore.record_started` (insert-only) is called first thing on the run thread, so it
  never delays `POST /run` and always precedes that run's final `record_run` upsert.
- `RunHistoryStore.mark_interrupted(exclude_run_ids, started_before)` at `start()`: excludes runs
  already in this process's ring (the Control API serves before `start()`) and rows started after
  this process started. `finished_at`/`duration_seconds` stay NULL (CONSTRAINT #4).
- Store lazy-init now has its own lock (`_get_run_history_store`).
- Readers: `GET /runs/history` passes the state through. Webapp `RunRecord.state` gains
  `"interrupted"` (red badge in `PipelineDashboard`, a "bad" row in `SystemHealthWidget`), and the
  mock durable history has one honest interrupted row (null duration).

## 3. Log noise
- Stale `scan_candidates.json`: `build_universe_detailed(..., warn_stale_discovery=True)`; the
  daemon's Google Trends universe passes False → one WARNING per cycle. The builder only reports
  the alert text (`UniverseBuild.stale_discovery_alert`); `AsyncDataFetchStep` sends it after its
  synthetic decision via `observability/daily_alert_guard.send_once_per_day` (persistent ET-day
  claim in `OUTPUT_DIR/daily_alert_guard.json`; file I/O and send on a background thread).
  Scripts, `make verify` and synthetic cycles never push it. Stale candidates are still merged.
- `LiveTradeProposalStore`: a read-only engine's "no such table" → one DEBUG line (no SQL dump);
  other read errors stay WARNING. The table is created at daemon `start()` and by
  `database_setup.initialize_database()`.
- `HistoricalStore.get_fundamentals[_raw]` skip the upsert on a read-only store.

## 4. Frozen primary bars (`data/historical_store.py`)
- On the substituted-frame path, `_alert_if_primary_frozen` counts completed NYSE sessions since
  the primary vendor's last bar (from the substitution info, so it survives restarts, unlike an
  in-process cycle counter). At ≥ `_FROZEN_PRIMARY_ALERT_SESSIONS` (5) it sends one alert per ET
  day under a universe-wide key (a vendor-wide freeze is one alert, not one per symbol) and logs
  one WARNING per symbol per day (INFO otherwise). Served/stored data unchanged.
- Deviation from the brief: "N cycles" became "N completed sessions frozen". Cycle counts reset on
  every restart (29 in 11-20..11-23) and depend on the interval; sessions measure the real lag.

## Test isolation
Root `conftest.py` gains `_isolate_run_history_db_in_tests`, `_isolate_live_trade_proposals_db_in_tests`
(both via `_redirect_default_db_url`, so a test's own `DATABASE_URL` still wins) and
`_isolate_daily_alert_guard_in_tests`.

## Reviews
- `/code-review high`: 8 findings. Fixed: overrun cadence (re-anchor after the delayed trigger),
  seed from true elapsed, frozen-bars WARNING only once per symbol per day, guard file I/O moved
  off the caller's thread, stale-discovery alert honours the synthetic gate. Not changed
  (documented): claim-before-send (a failed send now logs WARNING; not retried that day), a
  second daemon process on the same DB can briefly mark the live run interrupted (self-heals
  when its final row lands).
- Independent Fable review: 9 items. Fixed: honest `INTERRUPTED_ERROR` wording (also covers a
  failed final write), parked → re-enabled reseeds, universe-wide frozen-bars key, alert only
  from the cycle step, `RunHistoryStore` root isolation, `started_before` filter, guard failure
  falls back to an in-memory claim instead of silencing, send failure at WARNING, extra tests.

## Tests
`tests/test_daemon_timer_anchor_last_run.py`, `tests/test_daemon_run_rows_interrupted.py`,
`tests/test_daemon_log_noise_fixes_2026_11.py`,
`tests/test_historical_store_stale_primary_substitution.py::TestFrozenPrimaryAlert`,
`tests/test_production_steps_universe.py::TestStaleDiscoveryAlertFromTheCycle`.
