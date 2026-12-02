# Lab PR 4: L7 and L8 books (task tracker)

- [x] Worktree `lab-pr4-l7-l8-books` from origin/main
- [x] L7 books (`validation/lab_events.py`) + perturbation tests
- [x] L8 books and share-class screen (`validation/lab_value.py`) + perturbation tests
- [x] FMP historical market cap wrapper + tests
- [x] Runner wiring (`scripts/lab_backtest.py`), coverage-only list emptied
- [x] Scheduler: L8 market-value cache; read-date line at freeze (audit item) + test
- [x] Eligibility live groups; sleeve cadence `event`; builder families, no-change records,
      pre-event estimates
- [x] Existing lab tests updated (eligibility, coverage studies, scheduler, rehearsal)
- [x] Dated notes and architecture docs
- [x] Targeted tests and `local_ci --profile quick`
- [x] Commit (no push, no PR)

## Follow-up, 2026-11-30 (later): operator decisions 3 and 4 and the review findings
- [x] Rebase onto origin/main (#1561 `_REGISTERED_*`, PAPER_LAB_START_DATE 2026-12-01, #1572
      scoreboard, #1573): conflicts in `docs/experiments/lab_README.md` (both notes kept, main's
      first) and `tests/test_lab_scheduler.py` (both tests kept)
- [x] Decision 3: L7/L8 start at the first fill after the read freezes and passes (registry
      `START_AFTER_FREEZE_RULE`, `lab_eligibility.first_fill_after`, moved reads in the record,
      scoreboard and Experiments rows); the first fill buys the open book
- [x] Decision 4(a): `--freeze` refused (exit 3) on a failed member fetch; `fetch` counts in every
      read; scheduler `"<group> freeze refused"` line; builder `FetchIncomplete` (no target)
- [x] Decision 4(b): PIT thresholds registered in `l8_value.md` before any run;
      `mv_check_by_year` / `pit_verdict`; `--coverage-table`
- [x] Decision 4(b), 2026-12-02: the PIT verdict gates `--freeze` (abort exit 4, scheduler records once and
      stops; unmeasurable/missing exit 3, retried; bring_to_operator exit 5, held until
      `--release-pit-coverage l8`); the manual Mac pre-run is dropped
- [x] Decision 4(c): exploratory bounded-split d_t (non-gating)
- [x] Decision 4(d): L7 estimate snapshots every pass from merge
- [x] Findings: lr004/lr028, lr007/lr023, lr008/lr022 (catch-up), lr009/lr024, lr010 (L7/L8
      caches), lr011, lr012, lr025-lr027 (pinning tests); lr005/lr029 disclosed; lr006/lr013
      deferred to `lab-live-review-fixes`
- [x] Regression tests proven by reverting each module with `git checkout -- <file>` or mutation
- [x] Docs: L7/L8/lab_README dated notes; architecture execution, validation-and-signals, testing
- [x] Targeted tests; `scripts/local_ci.py --profile quick`
- [x] Commit additively, force-with-lease push, PR body (still draft, HOLD)
