# Paper-store and cost-model NaN guards: task tracker

- [x] Re-locate B8 sites on main (already fixed by #1407; one residual found)
- [x] Reproduce B10 ($1.50 vs $0.55) and the residual (NaN spot -> 0.0)
- [x] Read the tier's consumers (broker, harness, replay) to pick the intended unknown tier
- [x] Regression tests, red before the fix (14 failed)
- [x] Fixes, tests green (22 passed)
- [x] known_issues write-up + README row
- [x] Targeted tests + quick local-ci gate (clean HEAD 30bed4e, all selected steps passed)
- [x] Draft PR
