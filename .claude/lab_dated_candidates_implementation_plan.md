# Lab dated candidate list: implementation plan (2026-12-24)
Scoped in https://claude.ai/artifact/SA41iEwD8iacDSJZHcmWWK. Go-ahead: the project coordinator's call, 2026-12-24.
1. `docs/experiments/lab_dated_candidates.csv`: S&P 500 members (yearly January lists, 2016 on) missing from `price_bars`.
2. `validation/lab_candidates.py`: add them to a run's bars (dated entry, last real bar, reused tickers rejected, failures -100%).
3. `scripts/lab_candidate_compare.py`: equal-weight control, current list vs fuller list, once, offline.
4. Tests incl. a future-perturbation test and a guard that no registered study reads the list.
5. Docs: `lab_README.md` dated note, `docs/architecture/validation-and-signals.md`, `docs/architecture/testing.md`.
6. After merge, on the Mac: seed bars in bulk hours, clear of the 02:25 to 04:05 ET lab pass; run the compare; dated note.
Out of scope: any registered study, scheduler, sleeve, setting or default. Undo: revert the PR; nothing reads the list.
