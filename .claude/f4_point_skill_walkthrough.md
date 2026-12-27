# F4 point-forecast skill study: walkthrough

Plan: `f4_point_skill_implementation_plan.md`. Study: `docs/experiments/f4_point_skill.md`. How to run: `docs/RUNBOOK.md` §3.41.

## What was built

| File | What it does |
|---|---|
| `docs/experiments/f4_point_skill.md` | The registration, committed before the code, and amendment 1, before any price was loaded |
| `validation/lab_point_skill.py` | Forecasts at one origin, the loss, the tests, the decision rule, the size check. Pure functions |
| `scripts/lab_point_skill_replay.py` | `--coverage-only`, `--forecasts`, `--size-check`, `--read` (refused before 2027-01-22) |
| `tests/test_lab_point_skill.py`, `tests/test_lab_point_skill_replay.py` | Lookahead, parity with the live engine, verdict cases, date lock, resume, write-once |

`forecasting_engine.py`, `forecasting/`, `settings.py`, `validation/lab_forecast.py` and F1/F2's files are unchanged.

## Different from the plan

- The plan pinned the code commit. The run pins a hash of the forecast-making code and the library versions instead, so an
  unrelated `git pull` between two nights does not end it. The commit is recorded too. The scoring code has its own hash.
- Amendment 1 of the study file lists the rule details settled after the reviews.

## What the reviews found (all fixed before any price was loaded)

Statistics (advisor and review 1):
- The size check set its skill strengths on 40 random histories, so it could pass or fail by the luck of the seed. It now uses
  each history with its mirror image.
- A later dividend changed the last binary digit of old prices and moved Prophet by up to 0.9%. Closes are rounded.
- A missing as-traded close fell back to a level that depends on later dividends. It now gives no forecast.
- A model identical to naive blocked the size check and the bounded no. "Cannot tell" and "bounded no" could both apply.
- Dropped forecasts were not naive in the lean control. The controls depended a little on which names survived ten days.
- The simulated noise had one origin day more than the read.

Runner (review 2 and advisor):
- The size check accepted an unfinished forecast run, for good. It now waits for every name.
- A silently broken model was saved as final. A probe runs first and such a name counts as failed.
- A damaged forecast file was never remade. Files from other code or inputs could be mixed in; each file now carries a stamp.
- The scoring code was not tied to the size check. An FMP stop during dividends looked like failing names.
- Stan's log lines and temporary files piled up over the run.

Final reviews of the whole diff:
- No error in the numbers. One side result ranked names on a day when a model said the same about all of them.
- 14 deliberate breaks of the rules and 9 of the runner passed the tests. Each rule now has a test that fails without it.
- A `git pull` during the first download could have mixed two code versions. The fingerprint is now taken first and checked again.
- Names that failed twice had no way back (`--retry-failed`). A crash between two writes made the run "unfinished" for ever.
- Comment edits no longer count as changed code. Each finished run prints how often a model gave no output. Stan's empty
  folders are removed too.

## Checks

- 29 deliberate breaks of the rules and the runner: every one makes a test fail.

- Replay forecasts equal the live engine's on the same prices. Changing every later bar leaves them bit-identical.
- A full dry run on made-up prices with the real models: forecasts (stopped and resumed), size check, read, refused repeats.

## Not done here

The forecast run on the Mac (after 2026-12-31, about nine hours on one core), the size check, and the read on 2027-01-22. Each
needs the operator's go-ahead.
