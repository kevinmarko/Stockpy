# Round-trip count readers: implementation plan

Source: batch review #4 (2026-11-26), findings 4, 6 and 7, plus making the
#1490 Experiments readers use the same count. Operator instruction for the
review cycle: "fix any issues found".

1. **Shared helper.** `execution/model_trade_policy.py::excluded_round_trip_flags(rows)`
   applies `filter_model_trades`' per-round-trip exclusion rule to dict rows.
2. **`pilots/paper_outcomes.py`.**
   - SELECT `side`, `qty`, `entry_price`, `exit_price` and `partial_close`, each
     only when the column exists.
   - main_pipeline: drop option contracts and exclude per round trip.
   - Every strategy: merge round trips.
   - Report `excluded` in round trips and add `option_contracts_dropped`.
3. **`observability/trade_postmortem.py`.**
   - Exclusion reasons per round trip; main_pipeline options excluded.
   - The aggregate collapses round trips; add `n_round_trips_in_scope`.
   - Count each entry once in the entry-day clump.
4. **`pilots/experiments.py`.** Detail exclusion per round trip; update
   `BASIS_NOTE` and its mock fixture.
5. **`main_orchestrator.py`.**
   - Keep option rows out of the exclusion frame (no double subtract).
   - Run the count with `asyncio.to_thread` on a shared, released read-only
     store.
6. **Tests.**
   - New `tests/test_round_trip_count_readers.py`. It must fail on the old code
     and includes a randomized freeze == probe == outcomes agreement test with
     excluded options.
   - An off-the-event-loop test.
   - Update the two tests whose fakes used the old seams, and the webapp
     caption test.
7. **Docs.** `docs/architecture/observability-and-apis.md` (paper_outcomes and
   post-mortem entries) and the walkthrough. CLAUDE.md/AGENTS.md need no change
   (no rule changed).
8. **Gate.**
   - Targeted tests: every test importing a changed module.
   - `make local-ci ARGS="--profile quick"`.
   - Browser check of the Experiments caption.

Out of scope, traced and recorded in the walkthrough:
- `execution/rule_study_read.py`'s S2 agreement inputs (a frozen study's read);
- `pilots/strategy_report_card.py` (Pilot catalog view).
