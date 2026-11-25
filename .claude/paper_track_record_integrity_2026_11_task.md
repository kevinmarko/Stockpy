# Paper track record integrity (2026-11): task tracker

- [x] Branch `paper-track-record-integrity` from origin/main
- [x] Read CLAUDE.md (track record, Kelly sample, sleeve/shadow/rule-arm isolation)
- [x] Plan file (`..._implementation_plan.md`)
- [x] E2E fixture + 8 properties (`tests/test_paper_track_record_integrity_e2e.py`)
- [x] First pass: 14 passed / 1 failed; findings committed
- [ ] Fix FAIL 3: per-strategy Kelly sample goes through `execution/model_trade_policy.py`
- [ ] Regression test (fails before, passes after) in `tests/test_kelly_per_strategy.py`
- [ ] Update per-strategy tests that relied on non-allowlisted ids / pre-cutover dates
- [ ] `docs/known_issues/` write-up + README row
- [ ] `sizing/kelly.py` docstring; CLAUDE.md/AGENTS.md sizing bullet (mirrored)
- [ ] Findings file: after-fix results
- [ ] Targeted tests + `scripts/local_ci.py --profile quick`
- [ ] Walkthrough; draft PR with the CI table; report
