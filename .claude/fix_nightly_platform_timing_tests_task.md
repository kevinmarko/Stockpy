# Fix nightly platform/timing tests: task tracker

- [x] Worktree `fix-nightly-platform-timing-tests` from origin/main ed860000
- [x] Linux proof: live run hashes to `fdb80b7c…` (the #1506 digest)
- [x] Golden fixture captured; tolerance measured (±4-ulp noise: 2.7e-14 abs / 1.6e-12 rel) → rtol=atol=1e-12
- [x] Golden re-hash test added; live-vs-golden comparison with exact explanations
- [x] Cross-path proof: `NPY_DISABLE_CPU_FEATURES` (no AVX2/FMA3) flips the old digest; the new test passes
- [x] `shutdown()` read: no 0.2 s constant/sleep/join; not a production overshoot
- [x] `_TestThreadClock` fake clock; shutdown test asserts sleep slices; wait-out test asserts deadline sizing and hook count
- [x] Mutation checks: flat 0.1 s slice → fails; deadline restarted after hook → fails
- [x] Load evidence: burners alone don't reproduce on Linux; late-timer plugin reproduces both; before 0/10, after 10/10
- [x] Required test files pass in full
- [x] Known-issue doc + README row + fixtures README
- [ ] First Mac nightly after merge green (operator)
