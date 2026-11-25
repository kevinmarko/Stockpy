# Paper track record integrity (2026-11): task tracker

- [x] Branch `paper-track-record-integrity` from origin/main
- [x] Read CLAUDE.md (track record, Kelly sample, sleeve/shadow/rule-arm isolation)
- [x] Plan file (`..._implementation_plan.md`)
- [x] E2E fixture + 8 properties (`tests/test_paper_track_record_integrity_e2e.py`)
- [x] First pass: 14 passed / 1 failed; findings committed
- [x] Fix FAIL 3: per-strategy Kelly sample goes through `execution/model_trade_policy.py`
- [x] Regression test (fails before, passes after) in `tests/test_kelly_per_strategy.py`
- [x] Update per-strategy tests that relied on non-allowlisted ids / pre-cutover dates
- [x] `docs/known_issues/` write-up + README row
- [x] `sizing/kelly.py` docstring; CLAUDE.md/AGENTS.md sizing bullet (mirrored)
- [x] Findings file: after-fix results
- [x] Targeted tests (1251 passed) + `scripts/local_ci.py --profile quick` (all PASS except ml-lookahead: 6 test_forecast_backfill failures, the same 6 fail on clean origin/main)
- [x] Walkthrough; draft PR #1445 with the CI table; report
