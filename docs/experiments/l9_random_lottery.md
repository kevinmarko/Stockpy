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
