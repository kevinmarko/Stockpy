# Forecast-tracker lock contention in ForecastingStep (2026-11)

**Status: fixed in code (2026-11-28, branch `forecast-tracker-bulk-io`, backlog C1). The live speedup
is not measured yet: the first daemon cycle after deploy will show it in the two log lines below.**

## Symptom

`ForecastingStep` runs `ForecastingEngine.generate_forecast` on 8 worker threads. Every call read and
wrote the shared SQLite forecast ledger (`forecasting/forecast_tracker.py::ForecastTracker`), which
sits behind one process-wide re-entrant lock. The `Forecasting phases` line of 2026-11-25 (seconds
summed over workers) showed:

| Phase | Seconds |
|---|---|
| `tracker_lock_wait` | 187–241 (810–884 contended acquisitions) |
| `tracker_read` | 144–178 |
| `tracker_write` | 91–121 (328 commits per step) |
| model work (fits + cnn_lstm + prophet + MC) | about 75 |
| total | 312–371 |

Most of the workers' time was spent waiting for each other on the ledger lock.

## Cause

Each symbol hit the ledger 6–10 times from inside the pool:

| Call | Kind | Per symbol |
|---|---|---|
| `update_actuals` | read bars, then write scores | 1 |
| `naive_gate_stats` | read | 1 |
| `mc_band_calibration` | read | 1 |
| `get_skill_weights` | read | 4 (one per horizon) |
| `record_forecasts` | write, with a commit | 4 (one per horizon) |

The lock serializes every one of them, so the ledger I/O was already serial. It just ran inside eight
threads that blocked on it.

**What was tried before.** A per-symbol `tracker.batch()` was backed out on 2026-11-24. It held the
lock and an open write transaction across each symbol's whole compute, which serialized the pool. An
error in a later horizon also rolled back actuals that had already been scored.

## Fix

The ledger I/O now runs in three phases around a pool that does no ledger I/O:

1. **Actualize (before the pool, one thread).** `ForecastingEngine.prefetch_ledger` calls
   `update_actuals` for each persisting symbol that has a price. The arguments are the ones
   `generate_forecast` used. Each symbol has its own try/except and its own commit, so one failure
   never rolls back another symbol.
2. **Read (before the pool).** Three multi-symbol queries, each chunked at 200 symbols, now do the
   work that took about 6 reads per symbol: `naive_gate_stats_many`, `mc_band_calibration_many` and
   `get_skill_weights_many` (one call per horizon). The results go into a frozen `LedgerSnapshot`
   for each symbol. The single-symbol methods now delegate to the `*_many` versions, so there is one
   copy of the SQL. If a bulk read raises, it falls back to the per-symbol helpers, which keep their
   old error fallbacks.
3. **Compute (the pool).** `generate_forecast(ledger=, record_sink=, forecast_now=)` uses the
   snapshot instead of the live reads. It skips the inline `update_actuals` and appends each
   `record_forecasts` argument tuple to the sink. Called without the new keywords (as
   `engine/advisory.py`, tests and every other caller do), it behaves exactly as before.
4. **Write (after the pool).** `flush_ledger_records` checks
   `persist_forecasts and should_persist(ctx)` **at flush time**. When the cycle was abandoned or is
   synthetic, it writes nothing and logs how many records were dropped. Otherwise it replays the
   buffered writes inside one `tracker.batch()`, which is one commit. If that batch raises, it
   retries call by call, so one bad row cannot lose the whole cycle.

**Behavior change for a timed-out step.** An abandoned (timed-out) step now writes no forecast
records at all, including symbols that finished before the timeout: their records are buffered and
the flush drops them because `should_persist(ctx)` is false. Before C1 those rows were written as
the pool went. This is kept on purpose as the conservative choice (an abandoned cycle writes
nothing). The prefetch also checks `should_persist` before each symbol's `update_actuals`, so a
timeout during the serial prefetch stops the remaining actualization.

The order is still actualize → read → compute → write. The reads see this cycle's scored actuals, as
before. Rows recorded in the same cycle never mature in that cycle, so buffering the writes changes
no read.

Two smaller changes:

- **One timestamp per step.** All symbols use the one `now_utc` taken at the start of the step.
  Before, each symbol took its own, a few seconds apart. That only matters for a row sitting exactly
  on a window boundary.
- **Flags are read once per step.** `MC_BAND_CALIBRATION_ENABLED` and
  `FORECAST_SKILL_WEIGHTING_ENABLED` are now read once instead of on every call. That only matters
  if a flag changes partway through a step.

A `ForecastingEngine` subclass that overrides `generate_forecast` with the old signature is detected
by `_accepts_ledger_kwargs`; it keeps the inline path and the prefetch is skipped. No settings were
added and no defaults changed.

## Evidence (local, synthetic; not a live measurement)

The step was run on 40 synthetic symbols with 8 workers on a 4-core container, OLD and NEW
alternated over 3 repeats. OLD is the inline path, forced by `_accepts_ledger_kwargs → False`.

**Ledger of 202,400 rows (5,060 per symbol, scored over 14 months, every model and horizon):**

| | OLD | NEW |
|---|---|---|
| Step wall time | 11.51 / 11.64 / 11.86 s | 11.03 / 10.94 / 10.94 s |
| `tracker_read` (summed) | 38.90 s | 3.99 s |
| `tracker_write` (summed) | 38.41 s | 0.22 s |
| `tracker_lock_wait` | 62.00 s (478 contended) | 0.00 s (0 contended) |
| commits | 200 | 41 |
| prefetch / flush | none | 4.16 s / 0.12 s |

**Tiny fixture (about 10 rows per symbol):** 6.6–6.9 s both ways, with no difference beyond noise.

How to read these numbers:

- **The ledger work fell about 18×**: 77 s of read and write time spent holding the lock, down to
  4.3 s.
- **Step wall time fell only about 6%.** On 4 cores the model compute is CPU-bound, and the old
  path's ledger I/O partly overlapped with it.
- **Per-thread compute phases (`fits`, `garch_sigma`) read higher under NEW.** These are seconds
  summed over threads. With no lock to wait on, 8 threads compete for 4 cores, so each phase's
  per-thread wall time grows. It is not extra work.
- **Where to expect a bigger gain.** The live ledger is about 6× larger per symbol (about 30k rows),
  has about twice as many symbols, and runs on a different machine. The gain there should be bigger,
  because read cost grows with ledger size. That has **not** been measured.
- **The new serial cost.** The prefetch now sits on the critical path before the pool: 4.16 s for 40
  symbols on this ledger. Compare it against the live `Forecast ledger phases` line.

## Where to look on the live daemon

- `Forecast ledger phases: prefetch=…s (N symbols) flush=…s (W records written, D dropped, F failed)`:
  a new INFO line, once per step.
- `Forecasting phases (…)`: the existing line. `tracker_lock_wait` should be near 0, and commits
  should be about the number of symbols + 1.

## Tests

`tests/test_forecasting_step_ledger_phases.py`:

- **Identity.** The buffered path's outputs and ledger rows are bit-identical to the inline path,
  with the gate in shadow mode and in live mode.
- **Ordering.** Every symbol is actualized before the bulk reads, with one call each to
  `naive_gate_stats_many` and `mc_band_calibration_many` and four to `get_skill_weights_many`.
- **Live reads.** After actualization, the snapshot equals a live read.
- **Multi-symbol reads.** They equal the single-symbol reads, including a sub-$1 symbol and one with
  no rows, and when the symbols are split across chunks. A failed bulk query marks every symbol
  `error`.
- **Failures and abandonment.**
  - The non-persisting prefetch never actualizes.
  - One failing actualize doesn't roll back the others.
  - A flush with `persist=False` writes nothing.
  - A failing batch falls back to per-call writes.
  - A step abandoned before the flush writes no new rows.
- **The step itself.** It logs one `Forecast ledger phases` line at 1 and at 3 workers, with at most
  symbols + 1 commits.
