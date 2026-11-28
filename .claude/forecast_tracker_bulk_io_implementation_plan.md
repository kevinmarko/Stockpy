# C1: forecast-tracker reads and writes out of the worker pool (`forecast-tracker-bulk-io`)

## Context

Backlog item C1, ranked #1 in `.claude/improvement_backlog_2026_11.md` and still open on `main`.
`ForecastingStep` (`pipeline/production_steps.py` ~1850-2000) runs `ForecastingEngine.generate_forecast`
for every symbol on 8 worker threads. Each call hits the shared SQLite forecast ledger
(`forecasting/forecast_tracker.py::ForecastTracker`, one process-wide `_TimedRLock`) about 6-10 times:

| Call (in `forecasting_engine.py`) | Kind | Per symbol |
|---|---|---|
| `update_actuals(symbol, horizons, price, now, cycle_bars=)` ~2452 | read bars + plan + **write** | 1 |
| `naive_gate_stats(symbol, horizons, window_days, as_of)` ~2471 | read | 1 |
| `mc_band_calibration(symbol, needed_horizons, as_of)` ~2485 | read | 1 (flag) |
| `get_skill_weights(symbol, h, window_days, min_obs)` ~2594 | read | 4 (flag) |
| `record_forecasts(symbol, h, prices, now, bounds, gate/blend meta, band scales)` ~2708 | **write** | 4 |

On 2026-11-25 the cycle's `Forecasting phases` line showed `tracker_lock_wait` 187-241 s, reads
144-178 s and writes 91-121 s, out of about 330 s of summed worker time, with 328 commits per step.
The workers spend most of their time waiting for each other on the ledger lock.

**What was tried before:** a per-symbol `tracker.batch()` was backed out on 2026-11-24 (comment at
`production_steps.py:1939`). It held the lock and an open write transaction across each symbol's
whole compute, which serialized the pool, and an error in a later horizon rolled back actuals
already scored. This plan must avoid both.

**Ordering constraint:** `update_actuals` scores matured forecasts, and `naive_gate_stats` /
`mc_band_calibration` / `get_skill_weights` read those scores. Reading before actualizing would
change published forecasts. Same-cycle `record_forecasts` rows are never matured, so they cannot
affect any read in the same cycle. The safe order is therefore: actualize → read → compute → write.

## Approach: three tracker phases around a ledger-free pool

1. **Phase A, actualize (before the pool, one thread).** For each persisting symbol with a price,
   call the existing `tracker.update_actuals(...)` with the same arguments `generate_forecast` uses
   today. Each symbol keeps its own try/except, as today, so one failure never rolls back another
   symbol's scored actuals. Each symbol commits separately (no batch() across symbols), so the
   2026-11-24 rollback failure mode cannot return. The gain here is no lock contention, not fewer
   commits.
2. **Phase B, read (before the pool, one thread).** For each symbol, call the existing
   `naive_gate_stats`, `mc_band_calibration` (when `MC_BAND_CALIBRATION_ENABLED`) and
   `get_skill_weights` per horizon (when `FORECAST_SKILL_WEIGHTING_ENABLED`, read once here). Store
   the results in a new frozen `LedgerSnapshot` dataclass per symbol. Each read keeps its current
   error fallback: `{"by_horizon": {}, "reason": "error"}`, `{}`, `{}`.
3. **Pool (compute only).** `generate_forecast` gains two optional keyword-only arguments:
   - `ledger: Optional[LedgerSnapshot]`. When given, use its values instead of the live reads, and
     skip the inline `update_actuals` (Phase A did it).
   - `record_sink: Optional[list]`. When given, append the exact `record_forecasts` argument tuple
     instead of writing.

   With neither argument (the default: `engine/advisory.py`, tests, any other caller) the behaviour
   is byte-for-byte today's.
4. **Phase C, write (after the pool, one thread).** Check
   `pipeline/cycle_abandon.py::should_persist(ctx)` **at flush time**. If the cycle was abandoned or
   is synthetic, write nothing and log the count dropped. Otherwise replay the buffered
   `record_forecasts` calls inside one `tracker.batch()`, so all the writes go in one commit.
   `batch()` already gives the "one commit for these calls" semantics, and it no longer wraps any
   compute. On an exception, fall back to per-call writes so one bad row cannot lose the cycle, and
   log it.

**One timestamp.** Phases A and B and every symbol use one `now_utc` taken at step start. That
needs a third optional argument, `now_utc`, on `generate_forecast`, defaulting to `datetime.now`.
Today each symbol takes its own `now` a few seconds apart, which only matters for a row sitting
exactly on a window boundary. The PR will say this.

**Settings.** No new settings and no defaults changed. The flag reads move from per-call to
once-per-step, which matters only if a flag changes mid-step.

## Files

- `forecasting_engine.py`:
  - `LedgerSnapshot` dataclass.
  - `ForecastingEngine.prefetch_ledger(symbol_inputs, now_utc)`, which runs phases A and B and
    reuses the existing `_read_naive_gate_settings()`, `_phase("tracker_read"/"tracker_write")`
    timers and the same exception fallbacks.
  - `flush_ledger_records(records, *, persist)` for phase C.
  - New keyword arguments on `generate_forecast`.
- `pipeline/production_steps.py` `ForecastingStep.run`: call prefetch before the
  `ThreadPoolExecutor`, pass `ledger=` / `record_sink=` / `now_utc=` per symbol, and flush after.
  `target_days` per symbol: request `{10,30,60,90} ∪ {_fallback_target_days(fe, row)}`, reusing the
  existing helper, so the `mc_band_calibration` horizons match what `generate_forecast` computes.
  The rule-study observe-only pass and synthetic cycles already set `persist_forecasts=False`; they
  run phase B (reads only) and skip phases A and C, exactly as today.
- `forecasting/forecast_tracker.py`: no query changes in this PR. True multi-symbol SQL is a
  possible second step, once the phase line shows what remains.

## Tests (new and existing; nothing hits the network or the real DB)

- `tests/test_forecasting_step_ledger_phases.py` (new):
  - **Identity:** on a fixture ledger (temp DB) seeded with scored and pending rows for 3 symbols,
    run the old path (`generate_forecast` with no new arguments) and the new path
    (prefetch → `ledger=`/`record_sink=` → flush) with the same `now_utc`. Assert every forecast
    output is bit-identical, and that the ledger tables after both runs (actuals stamped, rows
    recorded) are identical.
  - **Ordering:** a backlog row that matures this cycle is actualized before the gate read in both
    paths.
  - **Abandonment:** `should_persist` becomes False after the pool and before the flush, so
    nothing is written and the dropped count is logged.
  - **Failure isolation:** one symbol's `update_actuals` raises; other symbols are still
    actualized and none are rolled back. A failing batch flush falls back to per-call writes.
  - **Defaults:** `generate_forecast` without the new arguments still calls the tracker inline
    (mock-call order unchanged).
- Existing: `tests/test_forecasting_engine.py`, `tests/test_forecast_tracker.py`,
  `tests/test_forecasting_step_bottlenecks_2026_11_24.py`,
  `tests/test_forecasting_step_fallback_disclosure.py`, run with `-n 3`.
- Gate: `make local-ci ARGS="--profile quick"`.

## Measurement (honest)

Phases A, B and C get their own `tracker_prefetch=` / `tracker_flush=` seconds in the existing
`Forecasting phases` line. I'll report before and after only from a local run I actually measure
(synthetic data, `persist` forced on against a temp ledger). I won't claim any live speedup; the
first real cycle after deploy will show it.

## Docs

- `docs/architecture/signal-engines.md`: the forecasting section, covering the ledger phases.
- A known-issues write-up, `docs/known_issues/forecast_tracker_lock_contention_2026_11.md`, plus a
  README row.
- The backlog C1 entry marked done.
- Plan, task and walkthrough files in `.claude/forecast_tracker_bulk_io_*.md`.
- No CLAUDE.md change.

## Risks

- A forecast value changes: covered by the bit-identity test, and by the ordering constraint above.
- A late-cycle write after abandonment: `should_persist` is checked at flush.
- Memory: the buffered rows are about 82 symbols × 4 horizons of small dicts, which is negligible.
