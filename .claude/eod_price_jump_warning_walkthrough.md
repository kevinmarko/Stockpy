# Bar-store price-jump warning: walkthrough

Plan: `.claude/eod_price_jump_warning_implementation_plan.md`. Tracker: `.claude/eod_price_jump_warning_task.md`.

## What was built

- `data/eod_jump_check.py`: a pure finder for days where a symbol's adjusted and as-traded closes disagree, and the
  helpers for two tables, `eod_jump_log` and `eod_jump_checked`.
- `data/eod_bar_store.py`: the check runs at the end of a bar job, pushes one alert for new, liquid cases, and adds the
  read-only `jump-report` command. It changes no bar, manifest, target or order and makes no FMP request.
- `scripts/lab_sleeve_build.py`: the "targets written" event names new targets with an open liquid case (wording only).
- `validation/lab_books.py`: the false matmul flags are silenced on the one product, and a non-finite result raises.
- Docs: `docs/FMP_INTEGRATION.md` §33, `docs/RUNBOOK.md` §3.35, architecture, a known-issue page and a lab data note.

No setting or default changed.

## Differences from the plan

- A second table, `eod_jump_checked`: how far each symbol was checked, and a `pending` mark for a check still owed.
- Liquidity needs 50 of the 60 sessions before the day to be measured. The plan required all 60; one missing volume then
  hid a case.
- The first whole-history pass is estimated at 33-35 s for 1,500 symbols on synthetic data, against the plan's 30 s
  target. It happens on one night only; later runs take about 7 s.
- The pre-merge replay on the Mac mini's live store was **not** done, because this was built on another machine. It is a
  step after deployment (see the tracker).

## Review findings

| Finding | Outcome |
|---|---|
| A1. A failed or killed check lost the "whole history" and "new symbol" flags | Fixed: `pending` mark, written with the bars |
| A2. An alert was lost if the process died after it was marked sent | Fixed: the case stays `alert_due` until the push |
| A3. One missing value silenced a case's liquidity | Fixed: 50-of-60 rule |
| A4. The matmul warning test could not fail | Fixed: 1,200-name book (flags seen on Accelerate from about 1,000 names), plus a test that forces the flags on any platform |
| A, nit. Missing walkthrough | Fixed: this file |
| A, nit. 30 s target against 35 s | Disclosed above |
| A, nit. `_fill_ohlc` did not register the symbol | Fixed |
| A, nit. A case that later becomes liquid never alerts | No change: liquidity uses only earlier sessions, so it changes only when a gap is filled later, and the 50-of-60 rule makes that rare |
| B1. A held write lock stalled the job once per symbol | Fixed: the check stops at the first database error |
| B2. Same as A1 | Fixed |
| B3. Truncation dropped the newest cases | Fixed: newest first |
| B4. An empty report looked clean | Fixed: the report shows its coverage |
| B5. Extra columns are loaded | No change: about 0.3 of 1.5 s in the profile, not worth a second query path |

## Known limits left open

- A push that fails without raising is still marked as sent (`_alert` cannot tell). The ERROR log line and `jump-report`
  keep the case.
- A waiting symbol is checked when a later job changes its bars. One that never changes again (delisted) stays in the
  report's "waiting for a check" count.

## Verification

- `tests/test_lab_books.py`: 34 passed. Both matmul tests fail against a scratch copy of the module without the
  `np.errstate` block.
- Final gate numbers: see the PR.
