# Paper lab phase 1, studies L5 to L9: walkthrough

2026-11-26: plan only. No code, no data read, no backtest run. The plan
splits the work into four PRs so each is reviewable, and puts the L7/L8
coverage passes before any return book, as the study files require.
Checked on main before writing: no L5 to L9 code exists
(`scripts/lab_backtest.py` has `STUDIES = ("l1", "l3")`);
`extract_shares` returns 0.0 for missing shares, so the plan treats 0 as
missing.

## PR 1 (2026-11-27): shared equal-weight control, L5, L6

Plan approved by the operator 2026-11-27 (#1498). Built in the orchestrating
session; no real data was read and no returns pass was run.

**New `validation/lab_price_books.py`** (pure functions, no I/O). It is split
into schedules and books:
- *Schedules* compute no return: `equal_weight_schedule` (`lab/control/equal_weight`),
  `random_schedule`, `l5_schedules` and `l6_schedules`.
- *Books* wrap `lab_books.simulate_book` unchanged: `build_l5_books` and `build_l6_books`.

Scores:
- `short_term_return` needs all 6 closes of its window.
- `trailing_vol` uses log returns, ddof 1, at least 200 returns, and the
  `< 1e-12` degenerate guard.

Rules:
- `losers_count` holds 10% of the ranked names, at least 50, capped at the
  number ranked.
- `week_end_signal_days` uses Monday-to-Sunday weeks, takes the last real
  session, and drops the open week.
- `universe_asof` takes the latest monthly universe on or before a weekly signal.
- `_from_first_holding` stops an arm still in its warm-up from "starting" in
  cash, which would pull the read window earlier.

Exploratory helpers: `name_turnover` (from names only) and `beta_alpha`.

**`scripts/lab_backtest.py`:**
- `STUDIES += l5, l6`; `price_universe` builds the monthly point-in-time
  universe, as L1 does.
- `run_price_study` reports the primary d_t against `equal_weight`, the
  2015+ check, gross d_t, the treatment against the random control, L6's
  beta/alpha, and the three-arm gate.
- `--coverage-only` now also works for l5/l6. It prints membership counts and
  name turnover (`membership_lines`) and returns before any book is simulated.

**Readings of the study files** were fixed in their dated notes before any
data was read:
- the 50-name floor;
- the week definition;
- the 6-close window;
- the later first fill as the read's start;
- the two exploratory cuts that need other data (L5's earnings week, L6's
  overlap with L3) reported as "not computed" rather than left out silently.

**Verification:**
- New tests: `tests/test_lab_price_books.py` (17) and
  `tests/test_lab_backtest_price_studies.py` (8).
- The lookahead test shocks every price from a treatment fill day on and
  checks that every earlier holding and return is unchanged. It is
  mutation-checked: a one-day peek planted in each score makes it fail.
- All `tests/test_lab_*.py`: 105 passed.
- Quick gate: in the PR body.

**Defaults changed:** none. **Paper or real-money effect:** none. It is a
backtest runner only: no orders, sleeves, settings or queue changes.
Databases are read with `mode=ro`, and nothing is written without `--freeze`.
