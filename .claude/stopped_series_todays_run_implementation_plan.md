# Plan: a stopped price series must not fail every validation run

Asked for: the thread offered the fix after the 2026-12-28 re-run; the project coordinator said to go ahead.

1. Failing tests: a series with no bar for weeks, a run ending today (cold, top-up, empty answer), the 5/6 session
   boundary, SPY unchanged, and the WARNING that names the ticker.
2. `data/eod_bar_store.py`: `stopped_updating` and `_covered_through`. `scripts/refresh_validations.py`: the warning.
3. Docs: `docs/FMP_INTEGRATION.md`, a known-issue note and its index row.
