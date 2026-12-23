# DRAFT, not registered: L17, lower-turnover short-term reversal

Status: draft of 2026-12-23 for the operator's review. Nothing is registered, built or run. On approval this becomes
`docs/experiments/l17_low_turnover_reversal.md`. No L17 return, rank, count or turnover has been computed.

## Question

L5 replaces about 85% of its losers every week. Does keeping each one until it has recovered, instead of selling it as
soon as it leaves the bottom 10%, earn more after costs?

## Arms

Both arms use L5's universe, 5-session return, timing (signal at the week's last close, fill at the next session's close),
costs and book size (50 names, equal weight, fully invested, rebalanced weekly to equal weight).

| Arm | Rule | Role |
|-----|------|------|
| losers | L5's rule: hold the 50 biggest losers of the week; replace the whole book weekly | control |
| patient_losers | Keep a held name while its latest 5-session return ranks in the worse half of the universe. Sell it once it ranks in the better half, leaves the universe or cannot be ranked. Fill each vacancy with the biggest loser not already held | treatment |

The one thing that differs is when a name is sold. **The 50% line is copied, not tuned:** it is the "smart" rule of
de Groot, Huij and Zhou (2012, section 4.2), which also keeps the number of names constant. They check it daily; L17
checks weekly, because L5 is weekly.

The pool is the whole universe, with no sector label needed. That matters: L14's loser books could hold only labelled
names, i.e. today's S&P 500, which flatters them (see the L3 note of 2026-12-23).

## Primary metric and decision rule

d_t = patient_losers' net daily return - losers' net daily return, 2005 to 2026, 20-day moving-block bootstrap, one-sided.

Passes only if both arms clear the harness gate, the one-sided **p is below 0.0167**, and the 200-draw lottery guard holds.
0.0167 is 0.05 / 3: this is the third loser study on the same bars (L5, L14, L17), so it should not get a fresh 0.05.
Anything else is inconclusive. No re-run and no other sell line is tried afterwards.

Exploratory only: gross d_t, turnover and cost of each arm, average holding time, each arm's return, beta and alpha
against equal weight, and 2015 to 2026 on its own.

## What to expect, stated before any run

- **The published result is encouraging.** For the 500 largest US stocks, 1990 to 2009, the rule cut long-short
  turnover from 688% to 326% a week, and net return rose from -3.0 to 30.5 basis points a week. The long side alone
  earned 13.7 net. Every sell line they tried, from 30% to 80%, was profitable net of costs.
- **We should expect much less.** Ours is long only, weekly, waits a session, and starts 15 years later. If turnover falls
  from about 85% to about half, the saving is roughly 2% of L5's 5.0% a year in costs, before any loss of reversal
  profit. (L5's frozen read: +6.87%/yr against equal weight before costs, +1.90%/yr after.)
- **The backtest may be too weak to prove that.** If the two books correlate at 0.97, 21 years can detect a gain of about
  4% a year at one-sided 0.05 (L5's losers have 29% volatility), and more at 0.0167. So a real 1% to 2% gain would probably read "inconclusive".

## Known problems

- **This idea came after seeing results on the same years:** L5 (+1.90%/yr against equal weight, p 0.273) and L14
  (+3.20%/yr, p 0.080, but on the flattered pool). Their high cost suggested it. A pass is weaker evidence than it looks.
- Losers that later went bankrupt are missing before 2015, and holding losers longer makes that worse for this arm.
- It holds stocks that keep falling, so its drawdown may be deeper than L5's.

## Decisions for the operator

1. **Build it?** Recommended: yes. It reuses L5's code and needs no new data.
2. **Paper trading.** Recommended: if both arms pass the gate, add one $5,000 paper arm next to L5's `losers`, which has
   been eligible since 2026-12-01, the same rule L1 to L8 follow. Paper can't prove the return edge in a year, but it can
   check the cost saving, which is much less noisy. Alternative: backtest only, as L10 to L16.
3. **The stricter p < 0.0167.** Recommended. Alternative: the usual 0.05, which I think is too lenient here.

## Source

De Groot, Huij and Zhou, "Another Look at Trading Costs and Short-Term Reversal Profits", Journal of Banking & Finance
36(2), 2012. Accepted manuscript, https://repub.eur.nl/pub/25718. Sections 4.2, 5.2 and 5.3 and Table 5 read in full.
