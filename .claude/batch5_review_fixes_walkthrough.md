# Batch review #5 fixes: walkthrough (2026-11-26)

The review covered #1495, #1496, #1497, #1500 and #1501. A separate reviewer
reproduced four defects, all in #1496 and #1500. Nothing touches real money.

| # | Defect | Fix |
|---|---|---|
| 1 | `pilots/paper_outcomes.py`: the SQL `exit_ts >= since` cut ran before the round-trip merge and the exclusion spread. A round trip whose partial closes fall before `since` was split, and an excluded trade's final close was counted (n 2, P&L 40 instead of 1 and 10). | The closed rows are read without the cut. `_build` keeps the merged round trips whose final exit is at or after `since`, and applies the same window to the `excluded` and `option_contracts_dropped` counts. |
| 2 | `scripts/local_ci.py::_kill_group`: a second Ctrl-C during the 45 s SIGINT grace raised `KeyboardInterrupt` before SIGTERM/SIGKILL. The step kept running after `local_ci` exited and released the suite lock. | `_kill_group` catches `KeyboardInterrupt`, SIGKILLs the group and re-raises. |
| 3 | `guarded_runner`: a memory abort waited out the SIGINT grace (up to 45 s) during a memory emergency. | A `MemoryAbort` calls `_kill_group(interrupt_grace_seconds=0)`. |
| 4 | Experiments' basis note says counts are round trips, but the lab rows (`closed_trade_stats_by_strategy`, a SQL `COUNT`) and the forward-test fallback counted close rows. Forward-test sleeves trim SPY, so `pilots/forward_tests.py`'s `closed_trades` and `wins` were per trim, which disagreed with `paper_outcomes` since #1496. | New `PaperAccountStore.closed_round_trip_stats_by_strategy(ids)` returns per-round-trip `n` and `wins`. It feeds the lab rows and the forward-tests screen; realized P&L and last exit stay the SQL figures, since the sums are equal. The stale "close rows" text in `_main_row` is fixed. |

`closed_trade_stats_by_strategy` itself is unchanged. The sleeves' per-cycle
runtime reads (module, forward-test and rule-arm sleeves) use it for equity
sums, which merging doesn't change.

## Verification

- **New tests: all 7 fail on the old code and pass now.**
  - `tests/test_round_trip_count_readers.py`: 5 tests (the `since` exclusion, a
    whole round trip by its final close, the store round-trip stats, the
    forward-tests screen, and the lab rows' source).
  - `tests/test_local_ci.py::test_second_ctrl_c_during_the_sigint_grace_still_kills_the_group`.
  - `tests/test_local_ci_memory_guard.py::test_memory_abort_skips_the_sigint_grace`.
- **Every test file touching the changed modules** (82 files, plus the pilots
  import guard): 3,273 passed, 3 skipped, 0 failed.
- **Quick gate:** results in the PR.
