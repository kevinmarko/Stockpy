# L14: sector-adjusted short-term reversal

Status: registered 2026-12-21 (operator decision of 2026-12-21, "All three, corrected"; see the note of that
date in [lab_README.md](lab_README.md)). **Backtest only. There is no paper sleeve and no live trading arm, and
none is created unless a later dated amendment, written after a pass, says so. A pass adopts nothing by itself.**
Nothing here touches scoring, sizing, exits, the queue or a setting. Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

Among last week's biggest losers, does choosing them by how far they fell **relative to their own sector**, and
not by their raw fall, earn more net of costs over the next week?

A raw loser list is partly a list of the week's worst sectors, and sector moves tend not to reverse. Removing the
sector move should leave the part that does.

## Evidence source

Backtest only, on the lab universe (lab_README.md rule 1), 2005 to 2026, with the same bars, `TieredCostModel`
costs and timing as every other lab group. Inference: `validation/lab_stats.py`. L5's frozen read is never opened,
re-run or rewritten: this group builds its own control.

## Arms

Both arms are long only, equal weight, fully invested, and pick from the **same pool**: the members of the latest
monthly universe that have a sector label and all 6 closes of the 5-session window.

| Arm | Rule | Role |
|-----|------|------|
| raw_losers | Each week, rank the pool by its 5-session total return to the week's last close; hold the bottom 10%, never fewer than 50 names (L5's `losers_count`; with a pool of about 370 to 450 names that is 50 each week); replace the whole book at the next weekly rebalance | control |
| sector_losers | The same, ranked on the sector-adjusted return defined below | treatment |

The one thing that differs is the score. The control is L5's rule on the labelled pool, not L5's exact book: only
74% (2005) to 90% (2024) of members carry a label, and a control free to pick unlabelled names would mix a
difference in pools into d_t.

**The score.** Peer groups are `signals/sector_quality_rank.py::sector_peer_groups` of the pool (sectors with at
least 5 names, thin sectors pooled together), as L3, L8 and L11 use. Score = the name's 5-session return minus the
equal-weight mean 5-session return of its peer group's pool members, itself included. If the pooled thin sectors
still hold fewer than 5 names, those names are ranked by neither arm that week.

No market beta is estimated and the score is not divided by its volatility. Subtracting a peer mean already
removes the market's move from the ranking. The reading behind this file found support for a within-industry
adjustment, none for a daily-estimated beta on a weekly signal, and a statement that volatility scaling makes no
material difference (sources below). Nothing is tuned.

## Timing

Signal at the last session's close of each calendar week, trade at the next session's close, returns from the
session after (L5's timing, lab_README.md phase-1 choice 2). The one-session wait gives up part of the reversal.
d_t is read from the session after the later of the two arms' first non-empty fills on or after the start date.
Lookbacks may read earlier data, so there is no warm-up inside the window.

## Primary metric

d_t = sector_losers' net daily return − raw_losers' net daily return (lab_README.md rule 6). Both arms are fully
invested and differ in selection only, so raw d_t applies (amendment (a) of 2026-12-08).

Exploratory, cannot change the decision: gross d_t; turnover of each arm; each arm against
`lab/control/equal_weight` and `lab/control/random`; sector_losers' beta and alpha on raw_losers and on equal
weight; the mean largest-sector share of each book; overlap of the two books; the 2015 to 2026 sub-period.

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, one-sided (lab_README.md rule 7).

## Minimum n, with the power math

Two loser books from one pool: ρ ≈ 0.85 is assumed, to be measured. About 21 years detect
ΔSR ≈ 2.487 × √0.3 / √21 ≈ 0.30 with 80% power at one-sided 0.05; the first Holm step (0.0167) needs about 20%
more. A 12-month paper run would detect only about 1.4, which is why the group is backtest only.

**Planned n: every weekly signal of the 2005 to 2026 backtest.**

## One fixed-horizon read

- Coverage-only pass first (pool size, names ranked, name turnover; no return).
- Backtest read: frozen once by the nightly scheduler, as a dated note here. Nothing is read before then.

## Decision rule

The group **passes** only if: both arms clear the harness gate (DSR > 0.95, net Sharpe > 0.5, max drawdown < 30%
or within 15 points of SPY's on the same days; PBO not measurable for a single-configuration arm), sector_losers
beats raw_losers on d_t with one-sided p < 0.05, and wave 3's two guards hold (Holm across L14 to L16, m = 3, and
the 200-draw lottery guard; lab_README.md, note of 2026-12-21, wave 3). A pass allows a dated amendment adding a
paper arm. It adopts nothing.

## What counts as inconclusive

Anything else. The result is recorded as it stands; no parameter is changed and the read is never re-run.

**STOP (coverage, before any return):** if fewer than 10 full calendar years have a median pool of at least 250
names, the read does not run.

## Data sources and point-in-time handling

FMP bars only, as L5. Sector labels are today's `forecasting/data/ticker_sectors.csv` applied to all of history,
the approximation L3, L8 and L11 already use. That is a mild lookahead for a company that changed sector.

## Honest data gaps

- **Guard B is a separate hurdle.** It measures the treatment's alpha against equal weight, not against its control,
  and the bar comes from concentrated random books. The group can beat its control and still fail it. That rule was
  fixed for wave 2 "and any later group" before this file existed, and is kept.
- **Not a replication.** Blitz, Huij, Lansdorp and Verbeek remove Fama-French exposures monthly and trade
  long-short; this removes a sector mean weekly and is long only. A null here does not refute them.
- **The published edge may not survive here.** For the 500 largest US stocks, a closely related weekly rule's long
  leg earned about 3.5 bp a week net (de Groot, Huij and Zhou, 1990 to 2009). A net result near zero is likely.
- **Unlabelled names are left out,** more of them in early years, and they are more often companies that no longer
  exist.
- **Survivorship before 2015** (lab_README.md rule 1) flatters any buy-the-losers rule, both arms alike.
- **Cost sensitivity.** Weekly turnover near 85% of names makes both arms depend on the large-cap spread tier.

## Disclosure: what was known when this was written

Written after the frozen reads of L1, L3 to L7 and L9 were public in the repo, including L5's, whose raw rule this
control resembles. No L11, L12 or L13 read existed. No L14 return, rank or score has been computed or read.

## Sources read

- Blitz, Huij, Lansdorp, Verbeek, "Short-Term Residual Reversal" (2012 working paper, full text).
- Da, Liu, Schaumburg, "A Closer Look at the Short-Term Return Reversal" (NY Fed Staff Report 513, main text).
- De Groot, Huij, Zhou, "Another Look at Trading Costs and Short-Term Reversal Profits" (working paper, key sections).
- Dai, Medhat, Novy-Marx, Rizova, "Reversals and the Returns to Liquidity Provision" (NBER 30917, sections).

## Dated notes

- 2026-12-21: registered, backtest only, in wave 3 (L14 to L16).
- 2026-12-21, later (build note; nothing above is edited). Written with the code and before any backtest data was
  read for this group: **no real bar, sector row, count, return or rank has been read by this code; every test uses
  synthetic data.** The registered rule is unchanged. Code: `validation/lab_sector_reversal.py`, `scripts/lab_backtest.py::run_l14`
  (`--study l14`), and its entry in `scripts/lab_scheduler.py`. Choices the text leaves open:
  1. **Data start 2004-01-01, comparison from 2005-01-01.** The universe rule needs 60 earlier sessions and "there is
     no warm-up inside the window", so the bars are L7's and L13's existing from2004 set (nothing new is downloaded).
     No fill of either loser arm is before 2005-01-01; the signal of the week before may supply the first one.
  2. **Pool**: members of the latest monthly universe with a sector label and all 6 closes of the 5-session window.
     Sector groups are formed afresh from each week's pool: a sector with at least 5 names stands alone, thinner ones
     are pooled together, and names left in a pooled group that still has fewer than 5 are ranked by **neither** arm.
     A group's mean includes the name itself. Both arms rank the same names, so they differ only in the sort key.
  3. **STOP** counts full calendar years only (every weekly signal of the year is present) whose median weekly pool
     is at least 250. It is decided from the coverage pass and re-applied by the read before any book is built.
  4. **The largest-sector share** uses each name's own sector label, not the pooled group. The overlap is the share of
     `sector_losers`' names that `raw_losers` also holds. The sector map is today's, applied to all of history (stated
     above); the read records its SHA-256 and is not frozen when the map is empty.
  5. **Every listed exploratory item is isolated**: one that fails is reported "unavailable" with its error and changes
     nothing else. The read also carries the wave-2 reads' lottery-null diagnostics. None of these decides anything.
- 2026-12-21, freeze integrity (after two code reviews; appended, nothing above is edited, and no rule, arm, window, STOP
  limit or metric changes). **No real data has been read.** Every point below only makes the platform refuse and ask:
  1. **A sanity floor on the input.** A coverage pass or read is refused when, on average over the monthly universe
     signals, fewer than **60% of that month's members** have a sector label. It is a check that the
     sector map was read properly, not a STOP rule: a STOP is never judged below it. The registered yearly lows are
     about 74%. A map giving every labelled member one sector is refused too, and a blank sector cell is no label.
  2. **A STOP counted on a short universe is not final.** The coverage is kept, the group is held, and it counts as p = 1
     only once the operator accepts that coverage (`--release-short l14`).
  3. **The read is held to its frozen coverage.** It is refused without a readable coverage whose STOP verdict is exactly
     false, or when its window start or data end differs from the coverage's.
  4. **A read refused twice in a row for the same reasons** on the same code and inputs is not re-run until one of them
     changes or the operator releases it (`--release-refused l14`).
- 2026-12-23 (the nightly 02:30 ET pass froze L14's coverage, STOP not triggered, and then its backtest read; nothing
  above is edited; no rule, arm, metric, guard or gate changes). The scheduler's draft note:
  L14: "2026-12-23 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l14
  --freeze`, data 2004-01-01 to 2026-12-22, comparison from 2005-01-04. d_t mean -0.21%/yr, one-sided p 0.5890, n 5527;
  gate: raw_losers pass, sector_losers pass. Guards: Holm fail [provisional (1 of 3 frozen)], lottery fail (exploratory
  input, not an adoption)."
  Frozen file `OUTPUT_DIR/lab_studies/l14_residual_reversal_backtest.json`, SHA-256
  `2d3a378c530e1679ca3848ab09d39a2f9c0800be393143d1de4f9eda2b76179c`.
  1. **Primary metric: no measurable difference.** d_t (sector_losers minus raw_losers) -0.21%/yr, 90% interval -1.90%
     to 1.53%, one-sided p 0.589. It misses the group's own p < 0.05, so L14 cannot pass whatever L16 shows.
  2. **Harness gate: pass on both arms**, on the relative drawdown leg (within 15 points of SPY's on the same days).
     Sharpe 0.753 (sector_losers) and 0.733 (raw_losers).
  3. **Guards.** Holm fails and stays provisional until L16 is read. Lottery: fail; sector_losers' alpha against equal
     weight is 0.31%/yr against a 90th percentile of 2.98%/yr (54.5th percentile).
  4. **Decision: inconclusive, as registered.** No paper arm, nothing adopted, no re-run.
  5. Exploratory, decides nothing: the arms are nearly the same book (correlation 0.98, against 0.85 assumed; 72% of
     sector_losers' names are also in raw_losers), so the adjustment had little to act on. From 2015 d_t is -0.06%/yr
     (p 0.533). sector_losers led equal weight by 2.99%/yr (p 0.066), but with a beta of 1.18, which is why its alpha
     is only 0.31%/yr.
- 2026-12-24 (wave-3 Holm is final now that L16 is read; nothing above is edited): fail, p 0.589 against 0.0167. The
  decision does not change.
