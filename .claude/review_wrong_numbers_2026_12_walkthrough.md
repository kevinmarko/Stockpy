# Wrong numbers from the 2026-12-30 code review: walkthrough

What changed and why: `docs/known_issues/review_wrong_numbers_2026_12.md`.

## What was run

Written on a machine without sqlalchemy, pydantic_settings, pandera, robin_stocks, statsmodels or
node_modules. Python tests ran with stand-ins for those packages and without the root `conftest.py`; the
same files were run on the old code, and the new tests fail there. Tests that need a real database
fail the same way before and after with the stand-ins.

## What was not run

The real `pytest` environment, `make local-ci`, the webapp typecheck, vitest, the build and a browser check.
The three `.tsx` changes were only checked for syntax. Run the open items in the task file before merging.

## Watch for

- Advice changes for main-account holdings that paid dividends and were partly sold or re-bought: that is the
  point of fix 1. Until the first Robinhood login stores fills, or when they don't add up to the share count,
  dividends read "unknown" and the plain average cost is used.
- The first snapshot after a first-ever sale still shows the old dividend sum (the fill is stored after it).
- The account Sharpe changes on the Observability screen whenever snapshots have gaps.
