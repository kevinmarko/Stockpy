# Aggregate Kelly recomputed once per symbol instead of once per cycle (2026-12)

**Status:** Fixed (2026-12-04, branch `kelly-aggregate-cycle-memo`). Severity 4 (performance: per-symbol loop
doing per-cycle work, CLAUDE.md Performance rule 1 and `docs/BUG_HUNTING_PROCESS.md` §4.E). No sizing change.

## What was wrong

`sizing/kelly.py::aggregate_kelly_lower_bound` is called once per symbol by `StrategyEngine`'s aggregate path
(`strategy_engine.py`) and by `engine/advisory.py::_compute_kelly_sizing_detailed`, with the same closed-trades
frame (`cached_closed_trades` pins it per cycle) and the same fraction/cap per caller. The result is identical
for every symbol, yet each call re-filtered and re-grouped the model trades, re-cleaned the returns, and logged
the same INFO line. Live evidence, 19:09 ET cycle of 2026-12-03: 264 identical lines
"aggregate Kelly: N model trades since ... -> bootstrap 5th pct ...".

The 1000-resample bootstrap itself was already process-memoized (`_BOOTSTRAP_MEMO`, keyed by the returns bytes
and parameters), so what repeated per symbol was the filtering/grouping/cleaning around it, not a fresh bootstrap.

## Fix

`sizing.kelly.aggregate_kelly_memo_key(fraction=, cap=, n_bootstraps=, lookback_trades=)` builds the key; both
callers wrap the call in the existing `cached_cycle_value(store, key, compute)` (#1651). The key holds every
argument that changes the result plus `KELLY_SAMPLE_START_DATE`, and the memo is keyed by store, so the advisory
path (CONFIG fraction/cap) and StrategyEngine (settings) share an entry only when their inputs are equal. Outside
`sizing_cycle_cache()` every call computes, as before; the memo is cleared when the outermost cycle exits (also
on an exception). A failed store read in StrategyEngine is not memoized. The tuple and tag string are unchanged,
and the INFO line is logged once per computation. `main_orchestrator._kelly_ledger_has_model_history` (one call
per cycle) is left alone. No new module-level state (`_CYCLE_MEMO` is already registered in
`tests/_process_global_caches.py`). Defaults changed: none.

## Measured

One `aggregate_kelly_lower_bound` call on a 60-trade frame: ~24 ms cold (bootstrap computed), ~7 ms with the
bootstrap memo warm, which is what the 263 repeat calls cost per cycle. Saving about 1.8 s of main-thread work per
cycle (263 x ~7 ms), plus 263 log lines.

Tests: `tests/test_kelly_aggregate_cycle_memo_2026_12.py`.
