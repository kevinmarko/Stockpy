# L12: residual momentum

Status: registered 2026-12-08 (operator decision of 2026-12-08: draft the top
three shortlist groups, with the scoring fixes first; see the note of that
date in [lab_README.md](lab_README.md)). **Backtest only. There is no paper
sleeve and no live trading arm, and none is created unless a later dated
amendment, written after a pass, says so. A pass adopts nothing by itself.**
Nothing here touches scoring, sizing, exits, the queue or a setting. The books,
runner and scheduler entry for this group are a later PR and need the
operator's go-ahead as a new strategy. Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

Does ranking the lab universe on 12-1 month momentum after removing each
name's market exposure, scaled by the residual's volatility, and holding the
top fifth at equal weight, earn more net of costs than the same rule on raw
12-1 returns?

## Evidence source

Backtest only, on the lab universe (lab_README.md rule 1: top 500 by 60-session
dollar volume, rebuilt point in time at each rebalance), 2005 to 2026. The
control is L1's `raw` arm rule, run here as this group's own control book from
the same adapter (see [l1_momentum.md](l1_momentum.md)); L1's frozen read is
never re-run or rewritten. Same bars, `TieredCostModel` costs and timing as
every other lab group. Inference: `validation/lab_stats.py`.

## Arms

Both arms are long only, equal weight and fully invested, so they carry
similar risk and the primary metric is a raw return difference (it is not a
risk-changing treatment; lab_README.md's note of 2026-12-08).

| Arm | Rule | Role |
|-----|------|------|
| raw | L1's raw arm: rank by the 12-1 month return (from 12 months ago to 1 month ago, skipping the latest month); hold the top 20%, fully invested; sell a name as soon as it leaves the top 20%; rebalanced on the first regular-hours cycle of each month | control |
| residual | The same selection mechanics (top 20%, exit when a name leaves the top 20%, monthly, equal weight, fully invested) on the residual score defined below | treatment |

The one thing that differs is the score: market-adjusted and volatility-scaled
instead of raw. The 36-month window, the 11-month sum and the 20% cut are
fixed now and not tuned.

## The residual score

At each signal close (the last session of the month), from month-end adjusted
closes:

1. Take monthly returns r for the name and m for SPY over the 36 months ending
   with the latest completed month. A name needs at least 30 finite months of
   the 36, or it is not ranked.
2. Fit r = α + β·m by ordinary least squares over those months. Residuals are
   ε = r − α − β·m.
3. Score = (sum of ε over the 11 months before the latest month, that is the
   12-1 window) ÷ (sample standard deviation of ε over all months used,
   ddof 1). At least 9 of the 11 window months must be present. A deviation
   below 1e-12 is not a score.

Every input is dated on or before the signal close. The regression includes
the latest month because it is already known at the close; the score does not
sum it, matching the 12-1 skip.

## Timing

Signal at the month-end close, trade at the next session's close, returns from
the session after (lab_README.md phase-1 choice 2). The residual arm needs 36
months of bars, so its first ranks come in 2008; the comparison starts at the
first fill on or after the later of the two arms' first holdings.

## Primary metric

d_t = residual's net daily return − raw's net daily return (lab_README.md
rule 6).

Exploratory, cannot change the decision: each arm's Sharpe and max drawdown,
residual's beta and alpha against raw, the worst five months of the raw arm
(the momentum-crash months) compared across arms, turnover, overlap between
the two books, each arm against `lab/control/equal_weight` and
`lab/control/random`, and the 2015 to 2026 sub-period.

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, one-sided
(lab_README.md rule 7).

## Minimum n, with the power math

Two momentum books on the same universe: ρ ≈ 0.85 is assumed, to be measured.

- Backtest, about 18 years (2008 to 2026): detects
  ΔSR ≈ 2.487 × √0.3 / √18 ≈ 0.32.
- A 12-month paper run would detect only ΔSR ≈ 1.36, so paper trading could
  only check fidelity. That is why the group is backtest only until a pass.

The published edge is modest and has faded since the early 2000s, and a
five-factor replication found better risk-adjusted returns but no clear cut in
crash risk. A null result is a plausible and real answer.

**Planned n: the 2008 to 2026 backtest from the first fill with both arms
holding names.**

## One fixed-horizon read

- Backtest read: frozen by the nightly scheduler once the group's code exists,
  as a dated note here. Nothing is read before then.

## Decision rule

The group **passes** only if: both arms clear the harness gate (DSR > 0.95,
net Sharpe > 0.5, max drawdown < 30% or within 15 points of SPY's on the same
days; PBO not measurable for a single-configuration arm), residual beats raw
on d_t with one-sided p < 0.05, and the wave-2 guards in lab_README.md's note
of 2026-12-08 hold (Holm across L11 to L13, m = 3, and the lottery guard on
its 200-draw definition once that exists; until then the lottery guard is
reported as "unavailable", never as pass or fail). A pass allows a dated
amendment adding a paper arm. It adopts nothing.

## What counts as inconclusive

Anything else. The result is recorded as it stands; no parameter is changed
and the read is never re-run.

## Honest data gaps

- **One factor only.** The published residual momentum removes the Fama-French
  size and value exposures as well as the market's. This group removes the
  market beta only, because only price bars are available. It is a weaker test
  of the published idea, and a null here does not refute it.
- **Not independent of L1.** The control is L1's raw rule, so L1 and L12 share
  most holdings and the same bull-market sample; the wave-2 Holm family does
  not include L1 (it is in the first family of eight), and the lab-wide count
  is reported beside it.
- **Survivorship before 2015** (lab_README.md rule 1): names that no longer
  exist are missing, which flatters both arms alike.
- **Another momentum test.** Momentum has already used part of the lab's
  multiple-testing budget through L1.

## Disclosure: what was known when this was written

Written on 2026-12-08 after the frozen reads of L1, L3, L4, L5, L6 and L7 were
public in the repo, including that L1's raw arm cleared the gate. No L12
return or ranking has been computed or read. The rule above comes from the
published residual-momentum literature (Blitz, Hanauer and Vidojevic 2020), not
from any lab result.

## Dated notes

- 2026-12-08: registered, backtest only, with L1's raw rule as its control.
