# Batch review 16 fixes: task tracker

- [x] Four reviewers (Sonnet, in-session) on #1618 #1619 #1620 #1625 #1575 #1568
- [x] Verify each finding on main; classify (2 important, 17 minor, 3 not a bug)
- [x] Operator decisions: br001 hold out of queue; br015 bound at 2 sessions
- [x] br001 fix + 12 tests (fail on main, pass after); fixtures state price_source; golden regenerated (diff = one reason x 3)
- [x] Lab fixes (agent) br014 br015 br017 br019, mutation-proven
- [x] Reader fixes (agent) br004 br005 br008 br009 br010, mutation-proven
- [x] Known-issues doc, README row, architecture notes, study notes
- [ ] Targeted tests + local_ci quick, PR, merge, deploy, four counts
- [ ] Follow-ups: br002 br003 br011 br012 br013 br016 br018 br019(load) br020 br022
