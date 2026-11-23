# Fix: daemon interval wake + durable run rows + log noise (Area 4, 2026-11-23)

Branch `fix-daemon-interval-wake-and-run-rows`. Bug fixes + observability only (allowed under the
feature freeze). No change to which symbols trade, which bars persist, or any execution path.

## Findings verified in code (origin/main 9c3b0796c)

1. `OrchestratorDaemon.set_interval()` always sets `_wake_event`; `_timer_loop` uses
   `wait = interval` (from now) after the first completed wait (`anchor_pending=False`). So every
   PUT /interval or PUT /automation/schedule/interval (always calls it, even unchanged) restarts a
   full wait; 3600→1800 at minute 50 fires at minute 80. Store path already guarded (#1281
   `_apply_interval_from_store`).
2. `record_run` only runs at the end of `_run_one_cycle`; a cycle killed by a restart (shutdown
   budget ~25 s, cycles 80–666 s) leaves no `pipeline_runs` row.
3. a. `_warn_if_discovery_stale` runs on every `build_universe_detailed` call — the cycle's
      `AsyncDataFetchStep` and the daemon's Google Trends universe both call it → 2 WARNs/cycle.
   b. `LiveTradeProposalStore.get_pending/get_by_token` WARN with the full SQL on "no such table"
      from read-only API engines (table is created only by a write-mode store).
   c. `HistoricalStore.get_fundamentals[_raw]` upsert on a read-only engine → WARN each call.
4. Frozen primary bars (ET): each cycle takes the `_is_substituted` path in `get_bars`, logs
   "serving STALE bars", and nothing escalates.

## Changes

1. `desktop/daemon_runtime.py`
   - `set_interval`: when the value equals the current one AND a timer thread exists → debug log,
     return (no wake).
   - Replace `anchor_pending` with `self._last_tick` (monotonic, via module `_monotonic()` so tests
     use a fake clock). Reset to None at the start of each `_timer_loop`; seeded once from
     `_anchored_first_interval_wait` (`_last_tick = now - (interval - anchored_wait)`). Set to now
     whenever a wait elapses (before the market-hours gate, so gated ticks count). Every wait =
     `_next_interval_wait(interval) = clamp(interval - (now - _last_tick), min(60, interval), interval)`.
2. Durable RUNNING rows
   - `RunHistoryStore.record_started(record)`: insert-only (never overwrites an existing row).
   - `RunHistoryStore.mark_interrupted(exclude_run_ids)`: RUNNING rows → `interrupted`
     (finished_at=None, error explains). Returns count.
   - `trigger_run` writes the RUNNING row after releasing the lock and BEFORE starting the run
     thread (so the final `record_run` upsert can never be overwritten by a late placeholder).
     Best-effort; failure is a warning. Store lazy-init gets its own lock.
   - `start()` calls `mark_interrupted(exclude=in-memory run ids)` — the Control API is served
     before `start()`, so a run accepted before start belongs to this process and is excluded.
   - Readers: `GET /runs/history` passes state through; webapp `RunRecord.state` union gains
     `"interrupted"`, `StateBadge` shows it red; mock history gets one interrupted row.
3. Log noise
   - `build_universe_detailed(..., warn_stale_discovery=True)`; the Google Trends universe passes
     False → one WARN per cycle. Stale discovery also raises an operator alert at most once per ET
     day, via a new persistent daily guard (`observability/daily_alert_guard.py`, state file under
     `OUTPUT_DIR`, survives restarts), dispatched on a daemon thread (the caller is inside an
     `async def`). Stale candidates are still merged (trading unchanged; dropping them is the
     operator's call).
   - `LiveTradeProposalStore` read failures: a missing table on a read-only engine → one DEBUG
     line; table created at daemon `start()` and in `database_setup.initialize_database()`.
   - `HistoricalStore.get_fundamentals[_raw]`: skip the upsert on a read-only store (debug).
4. Frozen primary: on the `_is_substituted` path, count completed NYSE sessions since the last
   STORED bar (persistent — survives the 29 restarts an in-process counter would not). At
   ≥ `_FROZEN_PRIMARY_ALERT_SESSIONS` (3) send a WARNING alert, at most once per symbol per ET day
   (daily guard). Persisted data unchanged.

## Tests
- `tests/test_daemon_timer_anchor_last_run.py`: set_interval(same) leaves `_wake_event` clear;
  fake clock +3000 s → set_interval(1800) ⇒ 60 s, set_interval(7200) ⇒ 4200 s; gated ticks reset
  the anchor; existing anchor tests adjusted.
- `tests/test_run_history_store.py` / daemon test: simulated kill leaves RUNNING row; new daemon
  `start()` marks it interrupted; own pre-start run excluded; record_started never overwrites.
- discovery staleness: one alert per day across repeated builds; trends path doesn't warn.
- live_trade_proposals: read-only missing table → no WARNING; historical_store read-only skip.
- frozen primary: alert fires at N sessions, not before, once per day.

## Docs
- `docs/known_issues/daemon_timer_reset_on_restart_2026_11.md` + README row: early-wake half fixed.
- `docs/RUNBOOK.md`: `interrupted` run status.
- `docs/architecture/webapp-and-gui.md`: daemon notes (timer anchor, RUNNING/interrupted rows).
- `.claude/fix_daemon_interval_wake_and_run_rows_{task,walkthrough}.md`.

Takes effect at the next daemon restart (do not restart the live daemon from this session).
