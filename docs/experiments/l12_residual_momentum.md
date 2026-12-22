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

- 2026-12-21 (operator go-ahead to build; nothing above is edited; written before any L12 return, rank or score
  was computed or read: the code was tested on synthetic frames only). **The operator approved building L12's books,
  runner and scheduler entry on 2026-12-21.** Code: `validation/lab_residual_momentum.py`; runner:
  `scripts/lab_backtest.py --study l12`; scheduler: `scripts/lab_scheduler.py`. Still backtest only: no sleeve, no
  paper arm, nothing adopted. The choices the file above leaves open, fixed now:
  1. **Month-end series.** Each month's close is the last session of that calendar month in the lab calendar
     (SPY's sessions), on the same dividend-adjusted bars every other lab group's returns use. A monthly return is
     close / previous month's close - 1 and needs both closes present and positive: no price is carried forward, so
     one missing month-end close costs that month and the next. SPY is the market return m, from the same bars.
  2. **Short history.** Months before a name's bars (or before the data start) count as missing, not as zero. The
     "at least 30 finite months of the 36" rule is the only warm-up rule; a month counts only when both the name's
     and SPY's returns are finite.
  3. **The sum.** The 11 summed months are the 11 months just before the latest one, within the 36. When 9 or 10 are
     present the sum is over the present ones and is not scaled up. The standard deviation is the sample deviation
     (ddof 1) of the residuals over every month used in the fit, not only the window. A residual deviation, or SPY's
     return deviation, below 1e-12 gives no score (NaN).
  4. **Ranking and selection.** Each arm ranks the names of that month's point-in-time universe it can score
     (`lab_books.rank_members`: a name with no finite score is left out, ties by symbol) and holds the top 20% of
     them (`top_selection`: the floor of 20% of the ranked count, at least one name), equal weight, fully invested,
     the whole book replaced each month, so a name is sold as soon as it leaves the top 20%. Because raw needs 252
     sessions and residual needs 30 months, raw ranks more names early on; residual's first holdings come in about
     2008, as the file says. The control's rule is L1's own: `momentum_12_1` with `L1Params`' 22 and 252 sessions and
     its 20% (a test pins both to `L1Params`).
  5. **Control book.** `raw` is rebuilt inside L12's own run on the same bars, universe, costs and timing; L1's frozen
     read is never opened. The shared `lab/control/equal_weight` and `lab/control/random` books are built beside them
     for the exploratory comparisons only.
  6. **Universe and data.** The monthly point-in-time universe is the one L5 and L6 use (`price_universe`: lab rule 1,
     FMP non-split-adjusted bars for the universe, adjusted bars for returns, from 2005-01-01 so the from2005 bars
     snapshot L1, L5 and L6 share serves it). No SPY price level is needed.
  7. **Comparison start.** `lab_price_books._later_start`: the session after the later of the two arms' first fills
     that hold names (empty warm-up fills dropped by `from_first_holding`), so d_t is never read while one arm is in
     cash. The 2015-or-later sub-period starts at the later of 2015-01-01 and that day.
  8. **Gate.** Harness verdicts are run for `residual` and `raw` only (the decision rule needs both arms to clear it;
     PBO is not measurable for a single configuration, as for every lab arm). The random control and equal-weight
     arms get no verdict.
  9. **Exploratory items, defined.** (a) each arm's Sharpe and max drawdown: the arm summaries over the comparison
     window; (b) residual's beta and annualized alpha on raw's daily returns (`beta_alpha`); (c) the five calendar
     months with raw's lowest compounded net return in the window, with residual's return in those months;
     (d) turnover: each arm's mean name turnover per fill and mean turnover of weights; (e) overlap: the mean share of
     residual's names also in raw at each fill where both hold names, and the mean Jaccard overlap; (f) each arm
     against `lab/control/equal_weight` and `lab/control/random` (d_t, Sharpe, drawdown); (g) the 2015 to 2026
     sub-period. None can change the decision.
  10. **Coverage pass.** `--coverage-only` prints each arm's names ranked, names held and name turnover per signal,
     from names alone (no return, no book), as L5 and L6 do; the scheduler freezes it before the read.
  11. **Guards.** L12 is not in the m = 8 Holm family or L9's 20-strategy table. Its wave-2 guards (Holm, m = 3, and the
     200-draw lottery guard) are separate code (PR #1715). Until `scripts/lab_guards.py` carries them the read attaches
     none and says so in `guard_status`, the draft note and the scheduler event print the guards as "unavailable"
     (never pass or fail), and the scheduler neither waits for L12 before L9's read nor asks L9 for an L12 window. No
     guard code was written here.
  12. **The nightly read.** The scheduler freezes the real read once, as for the other groups. Nothing is read before
     then; the decision rule above is unchanged.
- 2026-12-21 (later the same day; nothing above is edited; still no L12 return read). The wave-2 guard code (PR #1715) was
  merged before this build's PR, so item 11 above is superseded: `l12_residual_momentum` is in
  `scripts/lab_guards.py::WAVE2_GROUP_FILES`, the read attaches the wave-2 report (Holm, m = 3, over L11 to L13, and the
  200-draw lottery guard), and the scheduler logs it. L12's primary metric stays raw d_t (it is fully invested and long
  only). The lottery guard reads "unavailable" until a read carries its 200-draw input (the L12 lottery books are a later
  change), never pass or fail. The scheduler still does not wait for L12 before L9's read and asks L9 for no L12 window.
- 2026-12-21 (later still; nothing above is edited; no L12 read existed when this was added: the coordinator held L12's
  read until this change merged). **The lottery guard is now measured.** The read builds wave 2's 200 registered random
  strategies (`lab_lottery.draw_wave2_strategies`, seed 2026121601) through the shared builder
  `scripts/lab_backtest.py::wave2_lottery_books` and records `guard_inputs.wave2_lottery` through `wave2_lottery_block`
  (as L11 does), with the table's provenance (`table.n_strategies`, `table.strategy_ids_sha256`, `table_registered`) and
  without the 200 per-strategy alphas. **The guard measures against equal weight, not against `raw`:** lab_README.md's
  amendment (c) of 2026-12-08 and item 3 of its 2026-12-17 note define guard B as the group's alpha against the shared
  equal-weight book, "whatever its primary control", against the draws' alpha against that same book over the group's
  window. So the 200 books are built on the equal-weight book's universe and bars (this read's monthly lab universe and
  from2005 bars), and the group's alpha is residual's against `equal_weight` from L12's comparison start. The guard is
  "measured" only if all 200 draws and residual's alpha are finite (else "unavailable", never a fail). A failure building
  the books makes the run error and nothing freezes. L12's primary metric (raw d_t, residual − raw), its gate and its
  decision rule are unchanged.
- 2026-12-22 (the nightly 02:30 ET pass froze this group's backtest read; nothing above is edited; no rule, arm,
  metric, guard or gate changes). The scheduler's draft note:
  L12: "2026-12-22 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l12 --freeze`, data 2005-01-01 to 2026-12-21, comparison from 2007-08-02. d_t mean -1.14%/yr, one-sided p 0.7753, n 4878; gate: raw pass, residual pass. Guards: Holm fail [provisional (1 of 3 frozen)], lottery fail (exploratory input, not an adoption)."
  Frozen file `OUTPUT_DIR/lab_studies/l12_residual_momentum_backtest.json`, SHA-256 `f59c4084d0824755db8a704d2d8a87f128fd8e1b2e5ac0df0b81633a6ba93208`.
  1. **Holm, final: fail** (rank 3 of 3, needs 0.05). **Lottery guard: fail**: residual's alpha against equal weight is
     0.96%/yr against a 90th percentile of 2.59%/yr (68th percentile).
  2. **Decision: inconclusive, as registered.** Residual momentum did not beat raw momentum (90% interval of d_t -3.64%
     to 1.52%/yr). No paper arm, nothing adopted, no re-run.
