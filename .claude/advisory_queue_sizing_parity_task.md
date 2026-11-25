# Task: live-queue BUY sizing parity + SNEQR doc correction (2026-11-25)

Plan: `.claude/advisory_queue_sizing_parity_implementation_plan.md` (approved by the operator 2026-11-25).

- [x] SNEQR docs and docstrings: "ships OFF / default False" changed to on (separate commit, no behaviour change)
- [x] `engine/advisory.py`: cold-start fallback via `cold_start_vol_target_weight`
- [x] `engine/advisory.py`: Step 10 composes through `size_position()` (regime × meta-label, 5% cap)
- [x] Unmeasured multiplier → 0, with an honest rationale and the `advisory_sizing_unmeasured` key
- [x] Bear factor no longer double-counted (note only)
- [x] `cold_start_kelly_cap` reported, not counted as `sizing_was_capped`
- [x] New `tests/test_advisory_queue_sizing_parity.py` (8 of 10 fail on the old code)
- [x] Updated cold-start expectations and strategy fakes in existing tests
- [x] Daemon golden regenerated; every diff traced to the intended effects
- [x] Docs: known-issue item 4, index, `signal-engines.md`, `CLAUDE.md`/`AGENTS.md`
- [x] `make ci` green
- [ ] Draft PR (GitHub API returned 500 earlier in the session; retry)
- [ ] Operator: review, merge, restart the daemon, check one `primary` cycle's BUY `target_notional`
