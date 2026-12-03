# Task: queue drain skip without slot

- [x] Extract `_presubmit_skipped`; `prechecked` flag on `_submit_and_log`
- [x] Drain pops, checks, then paces
- [x] Tests (fail-before shown), targeted suites green (488)
- [x] Docs (known issue follow-up, execution.md)
- [x] local_ci quick passed
- [ ] PR, merge, deploy, verify the next cycle's execution step time
