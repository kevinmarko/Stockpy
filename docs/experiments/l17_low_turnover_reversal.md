# L17: lower-turnover short-term reversal

Status: registered 2026-12-23 (operator decision of 2026-12-23, "Build L17 as recommended"; see the note of that
date in [lab_README.md](lab_README.md)). Backtest first. **One paper arm, `lab/l17_low_turnover_reversal/patient_losers`,
trades only if the gate passes (rule below); there is no live trading arm, and a pass adopts nothing by itself.**
Nothing here touches scoring, sizing, exits, the queue or a setting. Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

L5 replaces about 85% of its losers every week. Does keeping each one until it has recovered, instead of selling it
as soon as it leaves the bottom 10%, earn more after costs?

## Evidence source

The 2005 to 2026 backtest on the lab universe (lab_README.md rule 1), with the same bars, `TieredCostModel` costs and
timing as L5, plus the lab sleeve `lab/l17_low_turnover_reversal/patient_losers` ($5,000) if the gate passes. Its
control on paper is L5's existing sleeve, `lab/l5_short_term_reversal/losers`. Inference: `validation/lab_stats.py`.
L5's frozen read is never opened, re-run or rewritten: this group builds its own copy of the control book.

## Arms

Both arms are long only, 50 names at equal weight, fully invested, and rebalanced weekly to equal weight. Both rank the
members of the latest monthly universe that have all 6 closes of the 5-session window. No sector label is needed, so
the pool is the whole universe (not today's index members, the problem found in L3's and L14's pools).

| Arm | Rule | Role |
|-----|------|------|
| losers | L5's rule, by L5's own function: hold the 50 biggest losers of the week, replace the whole book at the next weekly rebalance | control |
| patient_losers | Keep a held name while its latest 5-session return ranks in the worse half of the ranked names. Sell it once it ranks in the better half, leaves the universe, or cannot be ranked. Fill each vacancy with the biggest loser not already held | treatment |

The one thing that differs is when a name is sold.

**The exact rule.** Rank the n names from the biggest loser (rank 1) up, ties broken by symbol, as L5 does. The book size
is L5's `losers_count(n)`: the bottom 10%, never fewer than 50. A held name is kept if its rank is at most n / 2 (with an
odd n the middle name is in the better half). If more names are kept than the book holds, the biggest losers among them
stay. Vacancies are filled in rank order. The first book is the same as the control's. If nothing can be ranked in a week,
the book is empty that week, as L5's is, and starts again the week after.

**The 50% line is copied, not tuned.** It is the "smart" rule of de Groot, Huij and Zhou (2012, section 4.2), which also
keeps the number of names constant. They check it daily; L17 checks weekly, because L5 is weekly.

**The book depends on its own past,** because what is kept depends on what was held. So the book of any week is always
recomputed from the first week of the data by the one function the backtest uses. The paper sleeve trades toward that
book; its own positions are never an input. The sleeve therefore starts with names the rule already holds.

## Timing

Signal at the last session's close of each calendar week, trade at the next session's close, returns from the session
after: L5's timing. Data starts 2005-01-01, L5's bars, so the first signal comes once the universe rule has its 60
sessions (about the end of March 2005; L5's comparison starts 2005-04-05). d_t is read from the session after the later
of the two arms' first fills.

## Primary metric

d_t = patient_losers' net daily return − losers' net daily return (lab_README.md rule 6). Both arms are fully invested
and differ in selection only, so raw d_t applies (amendment (a) of 2026-12-08).

Exploratory, cannot change the decision: gross d_t; turnover and cost of each arm; average holding time; each arm's
return, beta and alpha against `lab/control/equal_weight`, and against `lab/control/random`; overlap of the two books;
the 2015 to 2026 sub-period. The control's figures are not a second read of L5: L5's result stays its frozen one.

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, one-sided (lab_README.md rule 7).

## Minimum n, with the power math

Two loser books from one pool: ρ ≈ 0.97 is assumed (L14's two loser books measured 0.98), to be measured. About 21 years
then detect ΔSR ≈ 2.487 × √0.06 / √21 ≈ 0.13 with 80% power at one-sided 0.05, and about 0.16 at 0.0167. At the 29%
volatility of L5's losers that is about 3.9% and 4.6% a year.

**Planned n: every weekly signal of the 2005 to 2026 backtest, and 12 months of paper days.**

## One fixed-horizon read

- Coverage-only pass first (names ranked, names held, name turnover; no return).
- Backtest read: frozen once by the nightly scheduler, as a dated note here. Nothing is read before then.
- Paper, only if it trades: Fidelity read: 2027-04-01. Edge read: 2028-01-03. Both are for a start on 2027-01-04 and
  move with the actual start by the dates-move rule.

## Decision rule

**Backtest pass:** only if all three hold.

1. Both arms clear the harness gate (DSR > 0.95, net Sharpe > 0.5, max drawdown < 30% or within 15 points of SPY's on
   the same days; PBO not measurable for a single-configuration arm).
2. patient_losers beats losers on d_t with one-sided **p below 0.05 / 3 = 0.01667**. This is the third loser study on
   the same bars (L5, L14, L17), so it does not get a fresh 0.05.
3. The 200-draw lottery guard holds (the registered `R01` to `R200` table, alpha against equal weight over this
   group's own window, strictly above the 90th percentile).

**Paper trading:** the gate decides it, as for L1 to L8 (rule 4), not points 2 and 3. It starts
only if the treatment arm and lab/l5_short_term_reversal/losers both pass the gate. That means both arms pass in this
group's own frozen read, and L5's sleeve is itself eligible, since without it there is nothing to compare with on paper.

**Adoption:** needs the backtest pass, a passed fidelity read, and a 12-month paper d_t that is not significantly negative
(one-sided p > 0.10 for "worse"). Even then it changes nothing without the operator's decision.

## What counts as inconclusive

Anything else. The result is recorded as it stands. **The backtest is never re-run and no other sell line is tried on it.**

There is no STOP rule: L5's coverage pass on these bars found 0 rebalances short of 500 names and at least 498 ranked at
every signal. A universe short of 500 holds the read for the operator, as for every group.

## Data sources and point-in-time handling

FMP bars only, as L5: adjusted closes for returns, as-traded closes for the universe rule and the cost model. Nothing new
is downloaded. Only closes on or before the signal day enter a book.

## What to expect, stated before any run

- **The published result is encouraging.** For the 500 largest US stocks, 1990 to 2009, the rule cut long-short turnover
  from 688% to 326% a week, and net return rose from -3.0 to 30.5 basis points a week. The long side alone earned 13.7
  net. Every sell line they tried, from 30% to 80%, was profitable net of costs.
- **We should expect much less.** Ours is long only, weekly, waits a session, and starts 15 years later. If turnover falls
  from about 85% to about half, the saving is roughly 2% of L5's 5.0% a year in costs, before any loss of reversal
  profit. (L5's frozen read: +6.87% a year against equal weight before costs, +1.90% after.)
- **The backtest is probably too weak to prove that.** It detects about 4% to 5% a year, so a real gain of 1% to 2% would
  most likely read "inconclusive". Paper cannot prove the return edge in a year either, but it can check the cost
  saving, which is much less noisy.

## Honest data gaps

- **The idea came after results on the same years:** L5 (+1.90% a year against equal weight, p 0.273) and L14 (+3.20%,
  p 0.080, on the flattered pool). Their high cost suggested it. A pass is weaker evidence than it looks; the stricter
  p is a partial answer, not a cure.
- **Survivorship before 2015** (lab_README.md rule 1). Losers that later went bankrupt are missing, and holding losers
  longer makes that worse for this arm than for its control. So, unlike in L14, the bias does not mostly cancel.
- **It holds stocks that keep falling,** so its drawdown may be deeper than L5's.
- **Guard B is a separate hurdle.** It measures alpha against equal weight, not against the control, so the group can beat
  its control and still fail it.
- **Not a replication.** De Groot, Huij and Zhou trade long-short and daily.
- **Cost sensitivity.** The result leans on the cost model's large-cap spread tier: if real costs are lower than the
  model's, the saving is smaller.

## Disclosure: what was known when this was written

Written after the frozen reads of L1 to L9 and L11 to L15 were public in the repo. No L17 return, rank, count or turnover
has been computed or read. The operator chose the build, the paper arm and the stricter p from a draft
(`.claude/lab_l17_low_turnover_reversal_draft_registration.md`) with the alternatives stated.

## Source read

De Groot, Huij and Zhou, "Another Look at Trading Costs and Short-Term Reversal Profits", Journal of Banking & Finance
36(2), 2012. Accepted manuscript, https://repub.eur.nl/pub/25718. Sections 4.2, 5.2 and 5.3 and Table 5 read in full.

## Dated notes

- 2026-12-23: registered, before any code and before any data was read.
- 2026-12-23, L17 built (code only; before any real data was read, and no return, rank, count or turnover of L17 has been
  computed). No rule changes. The build and its two reviews settle these points:
  1. **One ranking.** L5 and L17 rank through the same function, and L5's schedules are unchanged.
  2. **The book is always rebuilt from the first signal on 2005-01-01 bars,** in the read and every live night, because it
     depends on its own past. The candidate and exclusion lists are the write-once snapshots. The bars are not: if the
     vendor restates an old price, the rebuilt book can differ for some weeks. The builder logs a difference only for a week whose
     target was already written, so a restatement between the read and the first live night would not be seen. On
     synthetic prices one 30% restatement changed the book for 1 to 11 weeks, after which it was identical again.
  3. **If L5's sleeve has no readable decision** on the night before L17's start, L17 is not decided that night. Once it
     is, L17 starts at the next session, never in the past, and both paper reads move by the same number of days.
  4. **If L5's sleeve is paused** by a safety stop, the rules for a paused sleeve apply unchanged (a pause is never a
     verdict): it keeps its positions and its days stay in the paper comparison, and L17 neither stops nor waits. On those days
     the control is not following its weekly rule, so a paper read that contains any must say how many.
  5. "Return, beta and alpha against `lab/control/random`" is computed for both arms, as against equal weight.
- 2026-12-29 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l17 --freeze`, data 2005-01-01 to 2026-12-28, comparison from 2005-04-05. Frozen file: `/Users/kevinlee/.stockpy_local/output/lab_studies/l17_low_turnover_reversal_backtest.json`.
  d_t mean 1.79%/yr, one-sided p 0.0665, n 5468; gate: losers pass, patient_losers pass.
  Guards: Holm fail, lottery fail (exploratory input, not an adoption).
