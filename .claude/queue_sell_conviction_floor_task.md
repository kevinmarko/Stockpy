# Queue SELL conviction floor: task tracker
- [x] Add `conviction_floor` and `min_conviction_sell` to queue_builder
- [x] Composer uses the per-action floor
- [x] Tests (5 of 10 fail on the old code), golden regenerated (+1 KO exit)
- [x] Docs: execution.md, known issue, README row
- [x] `local_ci.py --profile quick`: all selected steps PASS (lint, webapp typecheck/test/build, bandit; ML steps skipped)
