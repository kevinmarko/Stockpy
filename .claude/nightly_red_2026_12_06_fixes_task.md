# Nightly red 2026-12-06: fixes — task

- [x] Read the nightly log (`~/.stockpy_local/logs/nightly_ci/nightly_ci_20261206_203008.log`): 3 failed, 26,566 passed
- [x] Reproduce each in the container on `d8335ac2` (#1 always; #2 and #3 pass on Monday)
- [x] #2: replay under `faketime` (Sat/Sun fail, Mon pass); trace the two provider calls (11-day top-up, then 22-day refetch after the drift guard)
- [x] #3: prove the release race by delaying the deadline thread's unlock 0.5 s (same error, "owner unknown")
- [x] Fix #1: classify the two quote-reuse keys in `ALLOWED_KEYS`
- [x] Fix #2: weekday-proof top-up fixture
- [x] Targeted tests + `ALLOWED_KEYS` walkers: 670 passed
- [ ] `local_ci.py --profile quick`
- [ ] PR, merge, sync; deploy only with the next runtime deploy (test-only + key classification)
- [ ] #3 to the operator for an OK (Robinhood login code)
