# Batch review 32 fixes: implementation plan

Operator request (2026-12-21): "Start batch review 32".

## Review
- **Set:** #1737 (re-read), #1736, #1738, #1739, #1741, #1742, #1743, #1715, #1749, #1745, #1746, #1748, #1744.
  The test-only PRs #1724 and #1740 were dropped.
- **Reviewers:** in session (§2b), eight Sonnet subagents, given the code only, with the defects and speed lenses.
- **Result:** 32 findings, each verified on current main. br001 was also verified against the live
  scheduled-login state file.

## Fixes (11)
- **br001** `data/robinhood_portfolio.py`: the unattended-login gate reads the daemon's scheduled-login state.
  An unanswered or failed 08:40 prompt today holds unattended logins for the day.
- **br003** the cached snapshot served without a login logs its age (a WARNING past 24 h).
- **br004** `RobinhoodLoginInProgress` is not recorded as the day's unanswered attempt.
- **br007** `scripts/nightly_local_ci.sh` writes `exit=unfinished` for a dead run;
  `pilots/testing_health.py` reads it as bad/failed with the reason (the webapp's result union is unchanged).
- **br009** the wrapper ignores stop signals while recording its result and removing its marker.
- **br014 / br016** the advisory HMM SPY read and `scripts/scoring_parity_diff.py` use `serving_lookback_days()`.
- **br017 / br018** digest groups are ordered by highest member priority then size; counts are distinct symbols.
- **br020** the wave-2 lottery block records `draw_window` (late-starting draws), as measurement only.
- **br021** the wave-2 lottery block is unavailable with no comparison start.

## Open / follow-up
br024 (dated caches not pruned) and br029 (L11's window flag), as task card "Fix two lab wave-2 housekeeping items".

## Tests
`tests/test_batch_review_32_fixes.py` (20). Each fails on unfixed main (checked).

## Docs
- `docs/known_issues/batch_review_32_fixes_2026_12.md` and its README row
- a dated note in `docs/experiments/lab_README.md`
- a follow-up section in `docs/known_issues/robinhood_auto_refresh_prompts_2026_12.md`
- `docs/RUNBOOK.md` (nightly)

## Defaults changed
None.
