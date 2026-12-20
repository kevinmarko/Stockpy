# Batch review 31 minors: task tracker

- [x] br004: signal trap, `running` marker, and killed/unfinished pushes
- [x] br005: counts line tied to the failing step; error-only summaries matched
- [x] br008: gate activity counts every decided day; `unscorable_days`; label in the report
- [x] br018: sector heat deadline; `SECTOR_HEAT_MAX_SECONDS_PER_CYCLE`
- [x] Regression tests (written in session, not by a subagent: the context was already loaded)
- [x] Docs: known-issues doc and README row, RUNBOOK §5.1b, sector_heat_factor.md, data-layer.md
- [x] Targeted tests green
- [x] Quick gate (`make local-ci ARGS="--profile quick"`) green: lint, webapp typecheck/test/build, bandit PASS; ML steps skipped (no watched path)
- [ ] PR, merge, sync the local and live checkouts
