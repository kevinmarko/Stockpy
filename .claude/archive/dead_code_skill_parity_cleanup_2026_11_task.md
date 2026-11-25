# Task: Track 2c cleanup

- [x] Item 5: agentic-discovery `.agents` block synced; parity test covers all 10 shared skills
- [x] Item 9a: `build_universe_fn` removed (field, 4 production stubs, 23 test constructions)
- [x] Item 9b: `Gravity_Verification_Report.json` fossil, its `.gitignore` negation and 2 fallback readers removed
- [x] Item 10: README rows fixed, 5 write-ups indexed
- [x] Merge onto main 8a2fdb46 (#1242): text-clean, but a **semantic conflict**: `tests/test_hmm_calibration_raw_pbull_snapshot.py` (from #1237, after this branch's base) still passed `build_universe_fn` → `TypeError`. Fixed the same way as the other 23.
- [x] Paper-losses README row updated for #1236 (earnings blackout, run-up filter)
- [x] Settings census + liveness regenerated (line-number shifts only)
- [x] Targeted: 24 touched test files + guards: all pass after the regeneration
- [ ] `make local-ci --profile pr` table in PR
- [ ] Squash-merge, sync
