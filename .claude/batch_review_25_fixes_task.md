# Batch review 25 fixes: task tracker

- [x] br001 verified (fails on d58b267), fixed in `close_cycle`, tested
- [x] br002 verified (fails on d58b267), fixed in `get_fundamentals._fetch_ratios`, tested
- [x] br003 mutation-tested: review 24 br003 pinned (not a bug), br006 unpinned; new wiring test
- [x] existing pr8 test updated to warm the ratios cache (intent unchanged)
- [x] known-issues doc + README row
- [x] targeted families: 2,526 passed
- [ ] `local_ci --profile quick`
- [ ] PR, merge, deploy-and-verify
