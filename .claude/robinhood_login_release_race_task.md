# Robinhood login release race — task

- [x] Reproduce the nightly failure deterministically (delay the deadline thread's unlock)
- [x] Hold `_xlock_mutex` across the whole release; take it around the `flock` attempt
- [x] Regression test: fails on old code with the nightly error, passes on the fix
- [x] Login-related test files: 165 passed
- [ ] `local_ci.py --profile quick`
- [ ] Operator OK (Robinhood login code) → mark ready, merge, deploy
