# Task tracker: nightly coverage floor and pip-audit

- [x] Tests first (step table, dependency rule, budget, wrapper `PATH`); seen failing
- [x] `pip-audit` in the nightly profile
- [x] `--cov` on the nightly step, `nightly-coverage` step, `Step.needs_ran`
- [x] Wrapper: `~/.local/bin` on `PATH`, 30 min precheck wait; 5 h step budget
- [x] Six planted faults, each caught
- [x] Docs
- [ ] First nightly run on the operator's Mac with coverage: check its duration
