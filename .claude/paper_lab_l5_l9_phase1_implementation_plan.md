# Paper lab phase 1, studies L5 to L9: implementation plan

Status: APPROVED by the operator on 2026-11-27, with the proposed answer to
each open question below (new modules per study family; L7 events in a cache
file, never the `earnings_events` table; PRs 1 and 3 before PR 4, and PR 4 only
after PR 2's coverage notes are recorded). Build order: PR 1, then 2 and 3, then 4.
("Everything else" tier: `validation/` and `scripts/`.)

Study files (registered 2026-11-25, PR #1464):
`docs/experiments/l5_short_term_reversal.md`, `l6_low_volatility.md`,
`l7_earnings_drift.md`, `l8_value.md`, `l9_random_lottery.md`; shared rules
and the two multiple-testing guards in `docs/experiments/lab_README.md`
(operator final, PR #1463: $100,000 lab ledger, $5,000 per arm, guard A
Holm with m = 8 and guard B beat-the-lottery both in force).

Builds on what L1 and L3 already have, and reuses them unchanged:
`validation/lab_books.py` (`pit_universe`, `fill_days`, `rank_members`,
`top_selection`, `banded_selection`, `random_selection`, `simulate_book`),
`validation/lab_quality.py` (`edgar_inputs_asof`, `split_index`,
`coverage_by_year`), `validation/lab_stats.py`
(`moving_block_bootstrap_mean`, `annualized_sharpe`, `max_drawdown`),
`scripts/lab_backtest.py` (`load_bars`, `compare`, `gate_book`, `freeze`,
`--coverage-only`, `--bars-cache`, `--facts-cache`, `SLEEVE_CASH = 5_000`).

## The no-peeking rule, made mechanical

- Every new study gets `--coverage-only` (or, for L5, L6 and L9, a
  `--dry-run` that prints membership counts and turnover only), which
  computes **no return** and cannot `--freeze`; the existing runner test
  pattern for L3 is copied for each study.
- The developer (agent) never runs a returns pass on real data. Tests use
  synthetic bars only. The operator runs coverage, records it as a dated
  note in the study file, and only then runs the read and `--freeze`
  (once), as for L1 and L3.
- L7 and L8: the coverage table goes into the study file **before** any
  return is computed; for L7 it also fixes the backtest start (the 80%
  rule, not before 2005).

## PR split (four code PRs, in this order)

Each PR: targeted tests + `make local-ci ARGS="--profile quick"`, draft,
stacked on main (not on each other) where possible.

### PR 1: shared control, L5, L6

`validation/lab_price_books.py` (new, pure functions, no I/O):

- `equal_weight_control`: every universe member, equal weight, monthly
  (month-end signal, next-session fill, as L1). Sleeve id
  `lab/control/equal_weight`. One book, reused by L5, L6, L8 and L9's e_t.
- `short_term_return(closes, day, 5)` and `build_l5_books`: weekly signal
  (last session of each week), bottom 10% by 5-session total return,
  at least 50 names (the file's rule), equal weight.
- `trailing_vol(closes, day, 252)` and `build_l6_books`: lowest 20% by
  252-session log-return standard deviation, 20/40 band via
  `banded_selection`, monthly.
- Names without the full lookback window are not ranked (never filled).

`scripts/lab_backtest.py`: `STUDIES += ("l5", "l6")`, `run_l5`, `run_l6`;
the control arm is computed once per invocation and its daily returns
are the d_t baseline. The random control (`lab/control/random`) is
reported as secondary, as for L1.

Tests: selection on hand-built bars; the band; the 50-name floor; the
lookahead perturbation test (bars changed from a fill day on move no pick
up to that fill), mutation-checked by planting a one-day lookahead.

### PR 2: L7 and L8 coverage-only passes (no returns at all)

L7 (`validation/lab_events.py`, new):

- `usable_events(rows)`: the registered rules. Drops: null actual or
  estimate; actual = estimate **and** revenue actual = revenue estimate;
  `event_date` before 1993-01-01; dates on 31 Mar, 30 Jun, 30 Sep, 31 Dec.
  Every drop is counted by reason and year.
- `coverage_by_year`: share of universe names with at least one usable
  event per calendar year; `window_start(table)` applies the 80% rule
  (first year from which every later year is >= 80%, floor 2005) and
  reports fewer than 8 years as "no paper".
- `split_check`: for names with a split in the window, the EPS ratio
  across the split against the split factor; flagged names lose their
  pre-split events.
- Data: a read-only backfill of FMP `/earnings` into an operator-owned
  cache file (`--events-cache`), through the existing client
  `data/fmp_client.py::earnings` and `data/fmp_feeds_company.py::
  fetch_earnings_rows`. It does **not** write the `earnings_events` table.

L8 (`validation/lab_value.py`, new):

- `earnings_yield_asof`: TTM `NetIncomeLoss` (fallback `ProfitLoss`) via
  `data/fundamentals_crosscheck.py::edgar_flow_ttm`, filed-date only;
  shares via `data/edgar_fundamentals.py::extract_shares`, where its
  `0.0` return is treated as **missing**, never as zero shares; 400-day
  age limit; split scaling from as-traded against adjusted closes
  (`lab_quality.split_index`, > 25% apart).
- Multi-class filers (more than one `dei` share class) and IFRS filers
  with no `dei` share count are **not ranked** in this PR and counted in
  the coverage table, as the study file says. Summing classes is PR 4.
- Coverage table by year and by sector (`sector_peer_groups`).

`scripts/lab_backtest.py --study l7|l8 --coverage-only`. In this PR the
non-coverage path for L7 and L8 exits with "not built yet".

Tests: each drop rule; the 80% window rule (including a dip year); the
split check; E/P with missing shares, a stale filing, a split after the
filing, a negative earner (negative E/P, still ranked); filed-date
lookahead perturbation, mutation-checked.

### PR 3: L9 generator and runs

`validation/lab_lottery.py` (new):

- `draw_strategies(seed=2026112509, n=20)`: exactly the registered
  generator (`random.Random`, `choice` in the stated field order, skip
  repeats).
- **Pinning test**: the output must equal the 20-row table in
  `l9_random_lottery.md` exactly (a copy of the table in the test, plus a
  test that parses the table out of the doc and compares, so the two
  cannot drift). If it ever differs, the doc wins and the test fails.
- The six factors (`return`, `volatility`, `max_daily_return`,
  `high_proximity`, `trend_gap`, `dollar_volume`) as pure functions of
  data on or before the signal close; `dollar_volume` from as-traded
  closes and volume.
- `build_lottery_books`: long only, equal weight, whole-book replacement
  every H sessions, top N, names with all L+1 closes only.
- `lottery_distribution(e_t by strategy, window)`: the 20 annualized mean
  e_t values, median, 90th percentile, gate-pass count; computed per
  real group's own window.

`scripts/lab_backtest.py --study l9`. No L9 strategy is ever a sleeve or
paper arm.

Tests: pinning; each factor on hand-built bars; H and N; lookahead
perturbation across all six factors, mutation-checked.

### PR 4: the guards, L7/L8 return books, share-class sums

- `validation/lab_stats.py`:
  - `holm_step_down(pvalues, m=8)`: groups L1 to L8, a group not yet read
    enters with p = 1; thresholds 0.05/8, 0.05/7, ... 0.05/1 (0.00625 up
    to 0.05); step-down stops at the first failure.
  - `beats_lottery(group_mean_e, distribution)`: guard B.
  - Both are reported next to every group's backtest read; neither
    changes a study's own rule, they are added conditions (lab_README).
- L7 event books (`all_reporters`, `top_surprise`): entry at the close
  of the first session after `event_date`, 60-session hold, clock
  restart on a new event, trailing 63-session surprise quintile, cash
  when empty; only after PR 2's coverage note is recorded.
- L8 `cheap` book: quarterly, top 20% per sector peer group, 20/40 band;
  sum of `dei` share classes for multi-class filers, with a test on a
  two-class filer.

Tests: Holm against a hand-worked example (including the p = 1 fill and
an early stop); guard B at the edges; L7 clock restart, overlap and
empty-book cash; the trailing-window quintile uses no later surprise
(perturbation, mutation-checked).

## What it never does

No orders, sleeves, Pilot, settings, queue, Robinhood or credential
changes. Databases are opened `mode=ro`. Files are written only to
operator-named caches (`--bars-cache`, `--facts-cache`, `--events-cache`)
and by `--freeze` (once). No group's backtest result is read by the agent.

## Phase 2 item (not in these PRs)

Before `lab/control/equal_weight` paper trades: check that the paper
broker supports fractional shares. At $5,000 over about 500 names the
control holds about $10 per name, so whole shares cannot track it.

## Open questions for review

1. One new module per study family (`lab_price_books`, `lab_events`,
   `lab_value`, `lab_lottery`) vs growing `lab_books.py`. Proposed: new
   modules; `lab_books.py` is already 726 lines.
2. L7's events cache as a file vs the `earnings_events` table. Proposed:
   file, so the backtest never writes the live table.
3. PR 1 and PR 3 are independent of PR 2; they can be reviewed in any
   order. PR 4 needs PR 2's coverage notes first.
