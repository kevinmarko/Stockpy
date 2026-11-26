# Round-trip follow-up: task tracker

- [x] 1. Exclusion at round-trip level: `filter_model_trades`, freeze `pipeline_owned`, probe gate query
- [x] 2. `kelly_pace` merges round trips
- [x] 3. Edge Ratio scoring merges round trips
- [x] 4. partial_close ALTER failure: WARNING + write the tag only when the column exists (cached probe)
- [x] 5. Any full fill clears the stuck-exit entry
- [x] 6. docs/architecture/execution.md: separate budgets → up to ~2× cap
- [x] tests/test_round_trip_followup.py
- [x] Targeted tests + every test importing a changed module
- [x] `make local-ci ARGS="--profile quick"`
- [x] Draft PR, message the orchestrating session
