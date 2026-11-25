# Task: daemon reliability (Area 4 of the 2026-11-23 review)

- [x] Verify each finding in code (all four confirmed on origin/main 9c3b0796c)
- [x] Plan: `.claude/fix_daemon_interval_wake_and_run_rows_implementation_plan.md`
- [x] 1. `set_interval` no-op on unchanged value; waits measured from `_last_tick`
- [x] 2. RUNNING row from the run thread; `start()` marks leftovers `interrupted`; webapp state union + badge + mock row
- [x] 3a. stale discovery: one WARNING per cycle, one alert per ET day, sent only by the cycle step after its synthetic decision
- [x] 3b. `live_trade_proposals`: read-only missing table → DEBUG; table created at daemon start + `database_setup`
- [x] 3c. `HistoricalStore.get_fundamentals[_raw]`: no write-back on a read-only store
- [x] 4. frozen primary bars: one alert per ET day (universe-wide key) at ≥ 5 completed sessions frozen
- [x] Regression tests (timer anchor, run rows, log noise, frozen bars, production step)
- [x] `/code-review high` + independent Fable review; confirmed findings fixed
- [x] Docs: timer known-issue + README row, RUNBOOK run states, architecture daemon notes
- [x] `make local-ci`
- [ ] PR, merge, sync main checkout
