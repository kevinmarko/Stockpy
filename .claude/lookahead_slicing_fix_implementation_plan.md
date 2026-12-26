# Lookahead tests that cut the data first: implementation plan (approved by the operator, 2026-12-25)

**Problem.** 24 tests sliced the data to day t before calling the code, so the rows the harness then
changed never reached it. 24 planted lookahead bugs passed all of them.

**Design.**
- Functions with a value per day: pass the whole series, read day t.
- `ProcessingEngine` indicator columns: read the engine's own table (`engine_indicator_frame`), and
  require the value the engine reports on data up to t to match it.
- One-number results "as of the last bar": end the stock at t and change the benchmark's later bars.
- `verify_no_lookahead` raises when the value is missing in both runs.

No production code changes. **Documentation:** `docs/architecture/testing.md`.
