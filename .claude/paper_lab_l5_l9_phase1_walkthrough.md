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

## PR 2 (2026-11-27): L7 and L8 coverage-only passes

Plan approved by the operator 2026-11-27 (#1498), with L7's events in an
operator-owned cache file, never the `earnings_events` table. Built in a
subagent session; no real data was read, nothing touched FMP, SEC or any
network, and no coverage or returns pass was run. Only `--coverage-only`
exists for either study: without it, `--study l7|l8` exits 1 "not built
yet" before anything is fetched. The return books are PR 4.

**New `validation/lab_events.py`** (L7; pure functions, no I/O):
- `usable_events` gives every row one drop reason, the first rule it fails,
  in `DROP_REASONS` order: no date, after the last bar, before 1993,
  quarter-end date, null actual, null estimate, filled-in estimate (both
  exact matches, all four values present), duplicate date.
  `EventSet.drops_by_year` counts them by reason and year.
- `coverage_by_year`: an event belongs to the latest monthly rebuild on or
  before it. A year's names are every member of a rebuild in force that
  year (December carried in).
- `window_start`: the first year from 2005 on from which that year and every
  later one reach 80%; a gap year fails. The length runs to the last bar in
  365.25-day years, and under 8 means "no paper".
- `split_days` and `split_check` (L3's `split_index`, 25%): the ratio of EPS
  around each split is set against the factor (nearer on a log scale), and a
  ratio that is not positive or has no event on one side is undetermined.
  `apply_split_cutoffs` drops a flagged name's events before its latest
  flagged split (`split_unadjusted`).

**New `validation/lab_value.py`** (L8; pure functions over `companyfacts`
dicts):
- `earnings_yield_asof`: TTM net income from `edgar_flow_ttm`
  (`NetIncomeLoss`/`ProfitLoss`, latest period end, a tie to
  `NetIncomeLoss`; `ifrs-full ProfitLoss` in USD for an IFRS filer) over
  shares from `extract_shares` (its `0.0` is missing) times the as-traded
  close on the signal day. Each input is filed on or before the day and at
  most 400 days old. The count is scaled by the split factor from its filed
  date to the day.
- One status per name per day (`STATUSES`, first match). Multi-class filers
  (two dei counts in one filing) and IFRS filers with no dei count are not
  ranked and are counted.
- `l8_coverage`, `coverage_by_year`, `coverage_by_sector`: "ranked" means an
  E/P plus a `sector_peer_groups` group.
- `trim_companyfacts` keeps only the concepts L8 reads, so the cache stays small.

**`scripts/lab_backtest.py`** (one self-contained block, plus the `STUDIES`,
`STUDY_FILES`, `DEFAULT_STARTS`, `COVERAGE_STUDIES` and new
`COVERAGE_ONLY_STUDIES` entries, the CLI flags and two `main` branches):
- `--study l7 --coverage-only`: monthly universe (`price_universe`), data
  from 2004 so the universe exists all through 2005. Events come through
  `fetch_earnings_rows(strict=True)` into `--events-cache`.
- `--study l8 --coverage-only`: quarterly universe (`l8_universe`), data from
  2009. Facts come through the EDGAR client into `--facts-cache`.
- `load_symbol_cache` is shared by both. It refuses a cache file of another
  kind (an L3 facts file is never overwritten), refetches a cache older than
  the bars, caches only kept results (L7: a failed fetch is retried, an empty
  list is cached), and writes atomically.
- `events_coverage_lines` and `value_coverage_lines` print the tables.

**Readings of the study files**: in the 2026-11-27 dated notes of
`docs/experiments/l7_earnings_drift.md` and `docs/experiments/l8_value.md`,
written before any data was read. A line in `lab_README.md` points to them.

**Verification:**
- New tests: `tests/test_lab_events.py` (35), `tests/test_lab_value.py` (18)
  and `tests/test_lab_backtest_coverage_studies.py` (12).
- The L8 lookahead test files a new year, a restatement and a new share
  count after the signal day, and moves later prices and adds a later split.
  That day's E/P stays bit-identical. It is mutation-checked: a 60-day peek
  planted in the net income or the share read makes the check fail.
- The runner tests patch `simulate_book`, `compare` and `gate_book` to raise
  and check that the DB hash and table list are unchanged.
- All `tests/test_lab_*.py` plus the timeout and offline-guard pins: 219 passed.
- Quick gate: in the PR body.

**Defaults changed:** none. **Paper or real-money effect:** none. It is a
coverage printer only: no orders, sleeves, settings, queue or DB writes.
Files are written only to the operator-named caches.
