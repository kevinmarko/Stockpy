# Batch review 29 fixes: task tracker (2026-12-18)

- [x] Pick the PR set: #1701 (review 28's fix PR, re-read), #1703, #1583, #1704, #1709, #1710, #1711, #1712
- [x] Plan the Batches job (worst case $11.04); the submit was refused by the Mac's classifier, so in-session mode
- [x] Four Sonnet reviewers (defects + speed); #1704 checked by hand
- [x] Verify each finding on main `bed42749`; live bar store read read-only for br002
- [x] br001 and br003 fixed, with tests that fail before and pass after
- [x] Known-issues doc, README row, artifacts
- [ ] Full `make local-ci` (shared test infra touched)
- [ ] PR, merge, then deploy with the operator's OK (the daemon imports `data/eod_bar_store.py`)
- [ ] Operator: decide br004; br007 follow-up
