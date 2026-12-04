# Kelly aggregate cycle memo: walkthrough

What changed: `aggregate_kelly_memo_key` in `sizing/kelly.py`; `strategy_engine.py` and `engine/advisory.py` wrap
their `aggregate_kelly_lower_bound` call in `cached_cycle_value`. Outside `sizing_cycle_cache()` nothing changes.

Fail-first: with `strategy_engine.py` and `engine/advisory.py` reverted to origin/main, 4 of the 8 new tests fail
(StrategyEngine once-per-cycle, advisory once-per-cycle, INFO line once, memo cleared incl. exception). The other 4
(equality with the uncached result, separate keys for different fraction/cap, outside-cycle computes, failed read
not memoized) are regression guards that also hold on main by design.

Measured: ~24 ms cold / ~7 ms bootstrap-memo-warm per call on 60 trades; the bootstrap was already memoized, so the
saving is the ~7 ms of filtering per repeat call, about 1.8 s per 264-symbol cycle.

Defaults changed: none.
