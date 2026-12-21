# L9: the random-strategy lottery (luck benchmark)

Status: registered 2026-11-25 (operator decision of 2026-11-25, recorded in
[lab_README.md](lab_README.md)). Backtest only in phase 1. **L9 is a
reported benchmark. None of its strategies is ever adopted, promoted, or
turned into a Pilot, whatever its result.** Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

Under the lab's universe, costs, timing and gate, how good does a strategy
picked *at random* from a menu of ordinary price signals look? That is the
bar a real group's result has to clear before it reads as more than luck.

## Why a lottery

Eight groups (L1 to L8) each test one idea at a one-sided 5%. Even if none
has any edge, the chance that at least one "wins" is 1 − 0.95⁸ ≈ 34%
(lab_README.md note of 2026-11-25). A t-test answers "is this better than
zero?"; the lottery answers a more practical question: "is this better than
what I would get by grabbing a plausible-looking rule out of a hat?". It also
shows, concretely, how many pure-chance rules pass the harness gate. If
several of 20 random rules pass, the gate alone is a weak filter, and that
is worth knowing.

The menu is not pure noise: some draws resemble known anomalies (low
volatility, reversal, momentum). That is deliberate. The benchmark is a
researcher choosing at random among the kinds of signals people actually
mine, which is the right comparison for a result that was itself chosen from
that kind of menu.

## Evidence source

Backtests only, on the lab universe (lab_README.md rule 1), 2005 to 2026,
with the same bars, `TieredCostModel` costs, timing (signal at the close,
trade at the next session's close) and harness gate as every other group.
**No L9 strategy paper trades by default**: the cash note in lab_README.md
shows the $50,000 ledger is already short. If the operator later wants a
few on paper, which ones are chosen by their number (R01, R02, ...), never
by their backtest result.

## The grammar, fixed now (before any run)

Each strategy is a tuple (factor, lookback L, direction, hold H, top N):

| Field | Choices |
|---|---|
| factor | `return` (total return over the last L sessions); `volatility` (sd of daily log returns over L); `max_daily_return` (largest daily return over L); `high_proximity` (close ÷ highest close over L); `trend_gap` (close ÷ mean close over L, minus 1); `dollar_volume` (median daily dollar volume over L) |
| L (sessions) | 5, 21, 63, 126, 252 |
| direction | + (hold the highest values), − (hold the lowest) |
| H (sessions between rebalances) | 5, 21, 63 |
| top N (names) | 25, 50, 100 |

Every strategy is long only, equal weight, fully invested, replaces its whole
book at each rebalance (no band), and ranks only names with all L+1 closes in
the window. Adjusted closes for returns and the factor; as-traded closes and
volume for `dollar_volume`, the universe and costs. The first rebalance is
the first session where L+1 closes exist for the universe.

**Generator:** Python's `random.Random(2026112509)`; for each draw, in this
order: `choice(factor list)`, `choice(L list)`, `choice([+1, -1])`,
`choice(H list)`, `choice(N list)`, with the lists in the order shown above;
a tuple already drawn is skipped and drawing continues until there are 20.
Run on 2026-11-25 with Python 3.13.18 (`random.choice` has been stable for
an integer seed since Python 3.2), it gives:

| # | factor | L | direction | H | top N |
|---|---|---|---|---|---|
| R01 | dollar_volume | 252 | + | 5 | 50 |
| R02 | volatility | 21 | + | 5 | 50 |
| R03 | dollar_volume | 126 | + | 5 | 25 |
| R04 | trend_gap | 126 | − | 21 | 50 |
| R05 | dollar_volume | 21 | − | 21 | 50 |
| R06 | dollar_volume | 21 | + | 21 | 100 |
| R07 | max_daily_return | 5 | + | 63 | 25 |
| R08 | trend_gap | 5 | − | 21 | 25 |
| R09 | return | 252 | + | 5 | 50 |
| R10 | dollar_volume | 252 | − | 5 | 25 |
| R11 | return | 21 | − | 63 | 25 |
| R12 | volatility | 21 | − | 21 | 100 |
| R13 | volatility | 252 | − | 63 | 100 |
| R14 | trend_gap | 126 | − | 63 | 50 |
| R15 | return | 21 | + | 5 | 100 |
| R16 | high_proximity | 126 | + | 5 | 100 |
| R17 | volatility | 126 | − | 5 | 25 |
| R18 | high_proximity | 63 | − | 63 | 50 |
| R19 | dollar_volume | 126 | + | 21 | 25 |
| R20 | trend_gap | 63 | − | 21 | 25 |

This table is the set. It is never redrawn, extended or pruned. If the phase-1
code regenerates it, it must reproduce this table exactly (a test should pin
it); if it cannot, the table above wins.

## What is reported

For each R strategy, over the full window: net Sharpe, CAGR, max drawdown,
turnover, cost, the harness gate verdict (on DSR, Sharpe and drawdown, as
for every lab arm), and

  e_t = the strategy's net daily return − `lab/control/equal_weight`'s net
  daily return,

with its annualized mean and its Sharpe.

Then the **null distribution**: the 20 values of each statistic, their
median, and their 90th percentile, and the count of the 20 that pass the
gate. For each real group (L1 to L8), the same statistics are recomputed for
all 20 R strategies **over that group's own comparison window** (for example
2010 to 2026 for L3 and L8), and the group's treatment arm is placed in that
distribution: its rank among the 21 and whether it beats the 90th percentile
of the annualized mean e_t.

## Primary metric

L9 has no treatment and no decision, so no primary metric in the lab_README
sense. Its reported statistic is the 90th percentile of the 20 annualized
mean e_t values (per window), used by the multiple-testing proposal in
lab_README.md.

## Unit of analysis and inference

One strategy is one draw. With 20 draws the 90th percentile is roughly the
second-highest value and has wide error: a group that beats it is "better
than about 18 of 20 random rules", not a precise p-value. The percentile is
an empirical benchmark, not a test; the Holm proposal in lab_README.md is the
formal guard.

## Minimum n

20 strategies, fixed above. More would sharpen the 90th percentile; 20 was
the operator's choice and keeps the phase-1 run time modest. Any change is a
new, dated, pre-registered draw with its own seed, never an extension of this
one.

## One fixed-horizon read

The backtest read, when the phase-1 run finishes, as a dated note here. It is
read once. Later lab notes may cite it but never re-run it with different
data.

## Decision rule

None. L9 cannot be adopted. Its only use is as a benchmark for L1 to L8.

## Data sources and point-in-time handling

Prices and volume only: the lab backtest's FMP bars, data on or before the
signal close.

## Honest data gaps

- Survivorship before 2015 flatters every long-only rule, random ones
  included; since the real groups share it, the comparison is fair, but the
  absolute numbers are too high. The 2015 to 2026 numbers are reported too.
- `volatility` and `dollar_volume` draws overlap with real groups (R12, R13
  and R17 resemble L6; R11 resembles L5; R09 resembles L1). That is part of
  the design (see "Why a lottery") and is stated so nobody reads an R
  strategy's good result as a new discovery.

## Dated notes

- 2026-11-25: registered; seed, grammar and the 20 strategies fixed above.
- 2026-11-27 (phase 1 code, before any backtest data was read): the runner is
  `scripts/lab_backtest.py --study l9` with `validation/lab_lottery.py`. The
  generator reproduces the table above exactly (checked with Python 3.12.3,
  the repository's interpreter); `tests/test_lab_lottery.py` pins it against
  a literal copy of the table and against the table parsed out of this file.
  How the registered rules are read, fixed now:
  1. Generator: each field's list is in the order of the grammar table, and
     `choice([+1, -1])` puts + first. Ids R01 to R20 follow the draw order.
  2. "Over L": the three return factors (`return`, `volatility`,
     `max_daily_return`) use the L daily returns that L+1 closes give. The
     three level factors (`high_proximity`, `trend_gap`, `dollar_volume`)
     use the last L sessions (t−L+1 to t). Every factor ranks a name only
     when all L+1 adjusted closes t−L to t are present and positive, so at a
     given L every factor ranks the same names.
  3. `volatility` is the sample standard deviation (ddof 1) of the L log
     returns. A near-zero value (below 1e-12) is not ranked.
     `max_daily_return` uses simple daily returns.
  4. `dollar_volume` is the median over the last L sessions of the as-traded
     close times the volume. A missing as-traded close or volume makes the
     day missing, so the name is not ranked that day. A reported volume of 0
     is a real zero.
  5. Universe: the lab's monthly point-in-time universe (lab_README.md
     rule 1, as for L5). Between monthly builds, a signal ranks the latest
     universe built on or before it.
  6. First rebalance: the first session on or after the first universe build
     at which the calendar (SPY's sessions) holds L+1 sessions. After that,
     every H sessions of the calendar. Each signal fills at the next
     session's close, as for every lab arm. A name without its L+1 closes
     that day is not ranked.
  7. Top N: when fewer than N names are ranked, the book holds every ranked
     name; when none is ranked, it holds cash. Empty fills before a
     strategy's first holding are dropped, as for L5 and L6, so a strategy
     never "starts" in cash. Ties break by symbol.
  8. Whole-book replacement: each fill sets every name in the new book to an
     equal weight, including names kept from the old book.
  9. Costs: `TieredCostModel` at the as-traded close with the $5,000 arm
     notional, as for every lab arm.
  10. Windows: the "full window" runs from the session after the latest
      first fill among the 20 strategies and the control (on a fill day an
      arm has earned nothing yet and pays its buy-in; the same rule as L5
      and L6, batch review #7) to the last bar, so all 20 values cover
      the same days. "2015 to 2026" starts at the later of 2015-01-01 and
      that day. A real group's window runs from the later of its frozen
      read's `comparison_start` and that day, to its d_t end. Only those two
      dates are read from a group's frozen file, never its result. Every
      statistic is computed on the days on which both the strategy and the
      control have a net return. e_t's annualized mean is the daily mean
      times 252; its Sharpe is `lab_stats.annualized_sharpe`.
  11. The 90th percentile is numpy's default (linear interpolation, Hyndman
      and Fan type 7). With 20 values it lies one tenth of the way from the
      18th to the 19th smallest, between the third- and the second-highest,
      so a value above it beats at least 18 of the 20. That is lab_README.md's
      "better than about 18 of 20 random rules". "Roughly the second-highest
      value" under "Unit of analysis" above is an approximation of it. A
      strategy with no measurable value for a statistic is left out of that
      statistic and counted, never filled in.
  12. Gate: every strategy is put through the harness gate (on DSR, Sharpe
      and max drawdown; PBO not measurable, as for every lab arm) separately
      in each window, so each window's gate-pass count covers that window's
      own days.
  13. Exit code: a random strategy failing the gate is the expected result,
      so the runner exits 2 only for a universe short of 500.
  14. A read frozen before a group's read cannot carry that group's window.
      Re-running L9 later with the same bars cache, without `--freeze`,
      prints the distribution for every group frozen by then. That uses the
      same data, so it is not a re-run "with different data".
  `--coverage-only` prints each strategy's membership counts and name
  turnover and computes no return. Run it before the read.
- 2026-11-27 (coverage pass, before any return was computed): `python -m scripts.lab_backtest
  --study l9 --bars-cache <cache> --coverage-only`, exit 0.
  Run on the operator's machine at `origin/main` `0608f9369`+, real FMP bars (dividend-adjusted
  for returns, non-split-adjusted for the universe and costs), 2005-01-01 to 2026-11-27 (the last
  bar is mid-session on the 11-27 half day), candidates = the 1,359 symbols in `price_bars` minus
  the reviewed ETF list, bars cache `~/.stockpy_local/lab_caches/lab_2005_bars.pkl` (shared by L5,
  L6 and L9, so the reads use the same bars). Universe: 260 monthly rebalances, **0 short of 500**
  (smallest 500). No return, d_t or gate was computed or read.

  | Id | Rule | Fills | First signal | Names held | Replaced per fill |
  |---|---|---|---|---|---|
  | R01 | dollar_volume L=252 + H=5 N=50 | 1,052 | 2006-01-03 | 50.0 | 0.66% |
  | R02 | volatility L=21 + H=5 N=50 | 1,090 | 2005-03-31 | 50.0 | 21.44% |
  | R03 | dollar_volume L=126 + H=5 N=25 | 1,077 | 2005-07-05 | 25.0 | 1.32% |
  | R04 | trend_gap L=126 - H=21 N=50 | 257 | 2005-07-05 | 50.0 | 45.17% |
  | R05 | dollar_volume L=21 - H=21 N=50 | 260 | 2005-03-31 | 50.0 | 41.59% |
  | R06 | dollar_volume L=21 + H=21 N=100 | 260 | 2005-03-31 | 100.0 | 9.83% |
  | R07 | max_daily_return L=5 + H=63 N=25 | 87 | 2005-03-31 | 25.0 | 82.23% |
  | R08 | trend_gap L=5 - H=21 N=25 | 260 | 2005-03-31 | 25.0 | 90.72% |
  | R09 | return L=252 + H=5 N=50 | 1,052 | 2006-01-03 | 50.0 | 12.97% |
  | R10 | dollar_volume L=252 - H=5 N=25 | 1,052 | 2006-01-03 | 25.0 | 7.99% |
  | R11 | return L=21 - H=63 N=25 | 87 | 2005-03-31 | 25.0 | 89.02% |
  | R12 | volatility L=21 - H=21 N=100 | 260 | 2005-03-31 | 100.0 | 49.52% |
  | R13 | volatility L=252 - H=63 N=100 | 84 | 2006-01-03 | 100.0 | 16.02% |
  | R14 | trend_gap L=126 - H=63 N=50 | 86 | 2005-07-05 | 50.0 | 73.81% |
  | R15 | return L=21 + H=5 N=100 | 1,090 | 2005-03-31 | 100.0 | 38.24% |
  | R16 | high_proximity L=126 + H=5 N=100 | 1,077 | 2005-07-05 | 100.0 | 39.17% |
  | R17 | volatility L=126 - H=5 N=25 | 1,077 | 2005-07-05 | 25.0 | 8.50% |
  | R18 | high_proximity L=63 - H=63 N=50 | 87 | 2005-04-05 | 50.0 | 77.88% |
  | R19 | dollar_volume L=126 + H=21 N=25 | 257 | 2005-07-05 | 25.0 | 3.30% |
  | R20 | trend_gap L=63 - H=21 N=25 | 260 | 2005-04-05 | 25.0 | 65.92% |

  Every strategy holds its full N at every fill (no signal ranked fewer than N names). The
  latest first signal is 2006-01-03 (the L = 252 strategies), so the full window starts after
  that. The equal-weight control: 260 fills, 500 names.
- 2026-11-27, later (operator decision recorded in
  [lab_README.md](lab_README.md), item 3; nothing above is edited by this
  note). The lab ledger is $100,000, not $50,000, with $5,000 per arm; the
  15 possible paper arms commit $75,000. "No L9 strategy paper trades by
  default" is unchanged: putting any on paper still needs its own dated
  note, and they are chosen by number (R01, R02, ...), never by result.
- 2026-11-27, relative drawdown leg (operator decision recorded in
  [lab_README.md](lab_README.md); nothing above is edited by this note). The
  gate-pass count above reads each strategy by the lab's gate, whose
  drawdown leg now also passes a strategy no more than 15 points deeper than
  SPY's over the same days. No return was computed before this note.
- 2026-11-27, lab scheduler (before any L9 return was computed; nothing above is edited by
  this note). How item 14 is carried out, so guard B is available for every group whatever
  order the reads happen in:
  1. The coverage pass now reports `common_start`, the session after the latest first fill
     among the 20 strategies and the control, from their schedules alone (a book starts on its
     first scheduled fill day, so this is the read's `comparison_start`; a test pins the
     match). It computes no return. `scripts/lab_scheduler.py` freezes L9's coverage before
     any group read and passes `common_start` to each group read, whose guard input is then
     measured on L9's window (see each group's note of today).
  2. After a group's read is frozen, the scheduler runs `--lottery-window-for <group>`: the
     same 20 strategies, same candidate snapshot, ending on that group's own end date, with
     only that group's window, and writes it once to `lab_studies/l9_windows/<group>.json`.
     `scripts/lab_guards.py` uses L9's own frozen read's window for a group when it has one
     and this file otherwise, with the same checks (same start and end, or unavailable).
  3. L9's own benchmark read is frozen once every group that can be read (L1, L3, L5, L6
     today) has been.

- 2026-12-01 (the FMP bar store, PR 2b; nothing above is edited by this note): the bars cache named
  above, `lab_caches/lab_2005_bars.pkl`, is **not** imported into the new store
  (`data/eod_bar_store.py`): its last bar is mid-session. The store is seeded from the scheduler's
  `from2005_bars_2026-11-27.pkl` instead, and later runs read the store (`docs/experiments/lab_README.md`,
  2026-12-01). The frozen coverage and read above are unchanged and are not re-run.
- 2026-12-17: wave 2 (L11 to L13) has its own 200-draw lottery table (`lab_lottery.draw_wave2_strategies`, seed
  2026121601) scored on alpha against equal weight, registered in [lab_README.md](lab_README.md)'s note of this
  date. **This file's 20-strategy table, its seed, its reads and its bar for L1 to L8 are unchanged.**
