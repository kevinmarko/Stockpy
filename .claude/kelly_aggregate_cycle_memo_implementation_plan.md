# Kelly aggregate cycle memo: implementation plan

Goal: compute `aggregate_kelly_lower_bound` once per distinct input per sizing cycle instead of once per symbol.
Results byte-identical; no sizing change; defaults changed: none.

1. `sizing/kelly.py`: add `aggregate_kelly_memo_key(...)` (fraction, cap, sample start date, lookback, n_bootstraps).
2. `strategy_engine.py` aggregate path and `engine/advisory.py::_compute_kelly_sizing_detailed`: wrap the call in
   `cached_cycle_value(store, key, compute)`; StrategyEngine skips the memo when the store read failed.
3. Tests: `tests/test_kelly_aggregate_cycle_memo_2026_12.py`.
4. Docs: `docs/known_issues/kelly_aggregate_per_symbol_bootstrap_2026_12.md` and its README row. CLAUDE.md unchanged.
5. Gate: targeted tests plus `make local-ci ARGS="--profile quick"` (runtime tier).
