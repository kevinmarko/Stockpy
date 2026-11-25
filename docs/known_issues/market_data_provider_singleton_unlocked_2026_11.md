# `get_provider()` singleton was built without a lock (2026-11)

**Status:** Fixed (2026-11-25, branch `bug-sweep-data-layer`). Severity 3 (concurrency / wasted work).
Found by the T4 `data/` bug sweep (`.claude/bug_sweep_data_layer_2026_11_findings.md`, D-03).

## What was wrong

`data/market_data.py::get_provider()` did an unlocked `if _default_provider is None: _default_provider =
CompositeProvider()`. `data_engine.py`'s fetch pool (8 threads) and the FastAPI worker threads call it, so
on a cold process several threads could each build a `CompositeProvider`. Each one has its own quote, bars
and fundamentals caches, its own `FMPProvider` (static cache, bars store) and its own SPY benchmark cache,
and logs the startup banner. A thread that got a losing instance kept using it for the call, so its fetches
missed the winner's caches and `invalidate_quote` / `clear_*_cache` on the singleton never reached it
(`docs/BUG_HUNTING_PROCESS.md` §4.E, "Lazy Shared Init Is Locked").

## Fix

Double-checked locking with a module lock; `reset_provider()` takes the same lock.
`get_options_provider()` has the same shape but its constructor holds no cache or I/O, so it was left alone.

## Regression test

`tests/test_market_data.py::TestSingleton::test_concurrent_cold_start_builds_one_provider` (6 threads behind a
barrier and a slow constructor; the old code builds 6 providers).
