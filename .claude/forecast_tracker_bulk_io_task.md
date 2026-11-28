# forecast-tracker-bulk-io: task tracker

- [x] Plan (approved 2026-11-27)
- [x] LedgerSnapshot + prefetch/flush + generate_forecast kwargs
- [x] ForecastingStep wiring
- [x] Tests: identity, ordering, abandonment, failure isolation, defaults
- [x] Measured local before/after: tiny fixture showed no gain (CPU-bound) -> operator chose to add bulk SQL reads
- [x] Multi-symbol reads (`*_many`), single-symbol methods delegate; equality + chunking + error tests
- [x] Re-measured on a 202k-row ledger: step 11.7 s -> 11.0 s, ledger read+write 77 s -> 4.3 s, lock wait 62 s -> 0
- [x] Docs: known-issues write-up + README row, signal-engines.md, backlog C1 status
- [x] local-ci quick, draft PR
- [ ] Operator: read the first live `Forecast ledger phases` / `Forecasting phases` lines after deploy
