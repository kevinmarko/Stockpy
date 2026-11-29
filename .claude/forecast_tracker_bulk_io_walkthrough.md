# forecast-tracker-bulk-io: walkthrough (backlog C1)

## What changed

- `forecasting_engine.py`
  - New `LedgerSnapshot`, a frozen dataclass.
  - Shared `_ledger_*` helpers. The inline path and the prefetch both call them, so the error
    fallbacks are written once.
  - `prefetch_ledger(items, now_utc)` does the actualize phase, then the bulk read phase.
  - `flush_ledger_records(records, *, persist)` writes the buffered records.
  - `generate_forecast` gains keyword-only `ledger=`, `record_sink=` and `forecast_now=`.
- `forecasting/forecast_tracker.py`
  - New `naive_gate_stats_many`, `mc_band_calibration_many` and `get_skill_weights_many`. They run
    the same SQL with `symbol IN (...)`, chunked at 200 symbols.
  - The single-symbol methods now delegate to them, so there is one copy of each query, and the
    original comments are kept.
- `pipeline/production_steps.py` (`ForecastingStep.run`)
  - Prefetches before the pool, passes each symbol its snapshot and the sink, and flushes after the
    pool.
  - The flush checks `should_persist(ctx)` at flush time.
  - Logs the new `Forecast ledger phases` line.
  - `_accepts_ledger_kwargs` keeps any engine subclass with the old signature on the inline path.

## Why it is safe

- **The order is unchanged.** It is still actualize → read → compute → write.
- **Buffering changes no read.** Rows recorded in a cycle never mature in that cycle.
- **Same results.** Outputs and ledger rows are bit-identical to the inline path. This was tested
  with the gate in shadow mode and in live mode.
- **The ordering tests can fail.** Moving the actualize after the reads breaks two tests (checked
  by mutating the code).
- **No new rollback risk.** Each symbol's actualize commits on its own. The 2026-11-24 failure mode,
  where an error in one horizon rolled back scored actuals, cannot come back. The only batch is the
  final flush, and it falls back to per-call writes.
- **Abandoned and synthetic cycles write nothing.** `should_persist` is read at flush time.

## Measured (local, synthetic; live unmeasured)

| Run | OLD | NEW |
|---|---|---|
| 40 symbols, 8 workers, 202k-row ledger: step wall time | 11.5–11.9 s | 10.9–11.0 s |
| Same run: tracker read + write, summed over threads | 77 s | 4.3 s |
| Same run: lock wait | 62 s | 0 s |
| Same run: commits | 200 | 41 |
| Tiny ledger (about 10 rows per symbol) | no difference | no difference |

On 4 cores the compute is CPU-bound, so the wall-time gain is small. The live ledger is about 6×
larger per symbol and has twice as many symbols. Check the first live `Forecast ledger phases` line
before claiming any gain.

## Not done

- **CNN-LSTM worker count.** That item in `daemon_cycle_bottleneck_review_2026_11_24.md` can now be
  decided, because the lock wait no longer masks the per-worker cost.

- **Timed-out step writes no records.** Records are buffered and the flush drops them when `should_persist` is false, so symbols finished before a timeout are no longer written (before C1 they were, as the pool went). Kept as the conservative choice; the prefetch also checks `should_persist` per symbol before `update_actuals`.
