# L6: low volatility

Status: registered 2026-11-25 (operator decision of 2026-11-25, recorded in
[lab_README.md](lab_README.md)). Backtest in phase 1; paper trading starts
2027-01-04 only if the treatment arm passes the gate. Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

Does holding the least volatile fifth of the lab universe, at equal weight,
earn more net of costs than holding the whole universe at equal weight?

## Evidence source

(d) Lab sleeve `lab/l6_low_volatility/low_vol`, $5,000, plus its backtest.
Control: the shared `lab/control/equal_weight` arm (the same arm L5 and L8
use; see [l5_short_term_reversal.md](l5_short_term_reversal.md) for why one
shared equal-weight arm). Universe: the lab universe, rebuilt point in time
at every monthly rebalance.

## Arms

Both rebalance on the first regular-hours cycle of each month.

| Arm | Rule | Role |
|-----|------|------|
| equal_weight (shared, `lab/control/equal_weight`) | Every name in the lab universe, equal weight, fully invested | control |
| low_vol | Rank by the standard deviation of daily log returns over the 252 sessions to the signal close (at least 200 returns, else the name is not ranked); enter the lowest 20% (100 names), exit only when a held name leaves the lowest 40% (buy/hold band, as L1 and L3); equal weight, fully invested | treatment |

The one thing that differs is the low-volatility selection. The 252-session
window and the 20%/40% band are fixed now and not tuned.

## Timing

Signal at the month-end close, trade at the next session's close, returns
from the session after (lab_README.md phase-1 choice 2).

## Primary metric

d_t = low_vol's net daily return − equal_weight's net daily return
(lab_README.md rule 6).

**A warning, written before any data is read.** The published low-volatility
anomaly is a *risk-adjusted* one: low-volatility stocks earn about the
market's return at a much lower risk (Ang, Hodrick, Xing and Zhang 2006;
Baker, Bradley and Wurgler 2011; Frazzini and Pedersen 2014). The lab's
primary metric is a *raw* return difference, and a low-beta book will
usually trail an equal-weight book in rising markets. So L6 can fail d_t
even if the anomaly is real. The shared metric is kept, as lab_README.md
requires; the Sharpe ratio of each arm, their difference, and the beta of
low_vol on equal_weight are reported as exploratory, and they cannot change
the decision.

Exploratory, cannot change the decision: each arm's Sharpe and max
drawdown, low_vol's beta and alpha against equal_weight, turnover, overlap
with L3's multifactor control (which also ranks on 60-session volatility),
the arm against `lab/control/random`, and the 2015 to 2026 sub-period.

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, one-sided
(lab_README.md rule 7).

## Minimum n, with the power math

A fifth of the universe against all of it, with lower beta: ρ ≈ 0.85 is
assumed, to be measured.

- Backtest, about 20 years (2006 to 2026, after the 252-session warm-up
  from the first 2005 bars): detects ΔSR ≈ 2.487 × √0.3 / √20 ≈ 0.30.
- Paper, 12 months: detects only ΔSR ≈ 1.36; fidelity check only.

**Planned n: the backtest from the first fill after warm-up, and 12 months of
paper days.**

## One fixed-horizon read

- Backtest read: when its phase-1 run finishes, as a dated note here.
- Fidelity read: 2027-04-01. Edge read: 2028-01-03. Both move to three and
  twelve months after the actual start if paper trading starts later.

## Decision rule

Adopt low_vol only if, per lab_README.md: its backtest passes the harness
gate (DSR > 0.95, net Sharpe > 0.5, max drawdown < 30%; PBO not measurable
for a single-configuration arm) and beats equal_weight on d_t with one-sided
p < 0.05, its 12-month paper d_t is not significantly negative (one-sided
p > 0.10 for "worse"), and its fidelity read passed. Drop if paper d_t is
significantly negative or fidelity fails twice. If the operator signs off
the multiple-testing guard proposed in lab_README.md before this group's
backtest read, the backtest p-value must also pass it.

## What counts as inconclusive

Anything else. Run 12 more months with no change, read again.

## Data sources and point-in-time handling

Prices only: the lab backtest's FMP bars, closes on or before the signal day.
Volatility uses adjusted closes (so a split is not a 50% "return"); the
universe rule and the cost model use as-traded closes, as in phase 1.

## Honest data gaps

- Survivorship before 2015 (lab_README.md rule 1). Here it probably works
  against the treatment a little: the missing names are mostly failed,
  volatile ones that the control would have held and low_vol would not.
- Overlap with L3: L3's control ranks on short-window volatility plus size,
  so L3 and L6 results are not independent. The lab_README.md multiple-
  testing note treats the groups as possibly dependent for that reason.

## Dated notes

- 2026-11-25: registered, with the shared `lab/control/equal_weight` control.
- 2026-11-27 (phase 1 code, before any backtest data was read): the runner is
  `scripts/lab_backtest.py --study l6` with `validation/lab_price_books.py`.
  How the registered rule is read, fixed now:
  1. Volatility is the sample standard deviation (ddof 1) of daily log
     returns of adjusted closes over the 252 sessions ending on the signal
     close, from at least 200 finite returns; a near-zero deviation
     (< 1e-12) is not a score.
  2. The arm starts at its first month with any name ranked, and the read
     starts the session after the later of the two arms' first fills
     (corrected the same day by batch review #7, before any data was read).
     `--coverage-only` counts membership and turnover from that first
     holding, so the empty warm-up months are not reported as 0 names held.
  3. Beta and alpha of low_vol on equal_weight (exploratory) are an OLS fit
     on the common days of the read window, alpha annualized by 252.
  4. Overlap with L3's multifactor control (exploratory) needs L3's books,
     which an L6 run does not build; the report says it was not computed.
  `--coverage-only` prints membership counts and name turnover and computes
  no return; run it before the read.
- 2026-11-27 (coverage pass, before any return was computed): `python -m scripts.lab_backtest
  --study l6 --bars-cache <cache> --coverage-only`, exit 0.
  Run on the operator's machine at `origin/main` `0608f9369`+, real FMP bars (dividend-adjusted
  for returns, non-split-adjusted for the universe and costs), 2005-01-01 to 2026-11-27 (the last
  bar is mid-session on the 11-27 half day), candidates = the 1,359 symbols in `price_bars` minus
  the reviewed ETF list, bars cache `~/.stockpy_local/lab_caches/lab_2005_bars.pkl` (shared by L5,
  L6 and L9, so the reads use the same bars). Universe: 260 monthly rebalances, **0 short of 500**
  (smallest 500). No return, d_t or gate was computed or read.

  | Arm | Fills | Names held (mean / fewest) | Names replaced per fill |
  |---|---|---|---|
  | low_vol | 253 monthly (from its first month with names ranked) | 140.5 / 99 | 2.85% |
  | equal_weight | 260 monthly | 500.0 / 500 | 1.49% |

  Names ranked per signal: 0 to 500. The first 7 signals rank none (the 200-return warm-up from
  the first 2005 bars) and are not counted as fills (batch review #7). The 20/40 band holds
  between 20% and 40% of the ranked names, so the mean of 140.5 sits inside 100 to 200. The
  fewest, 99, is a month with fewer than 500 names ranked (20% of 498 rounds down to 99).
- 2026-11-27, later (operator decisions recorded in
  [lab_README.md](lab_README.md), items 1 and 2; nothing above is edited by
  this note).
  1. Gate: this group's control is `lab/control/equal_weight`, and rule 4
     stops a group whose control fails. So L6 paper trades from
     2027-01-04 only if the treatment arm and lab/control/equal_weight
     both pass the gate, not on the treatment arm alone: without its
     control on paper the group's paper d_t could not be measured.
     `lab/control/random` is a sanity floor only; its gate result never
     stops this group.
  2. Guard: the multiple-testing guard the decision rule above calls
     "proposed" was signed off on 2026-11-25, before any backtest read, so
     its condition is met. The backtest p-value must also pass (A) Holm with
     m fixed at 8, and the treatment arm must pass (B) beat the L9 lottery's
     90th percentile.
- 2026-11-27, relative drawdown leg (operator decision recorded in
  [lab_README.md](lab_README.md); nothing above is edited by this note). The
  backtest gate's drawdown leg (rule 4, "max drawdown < 30%") now also
  passes when the arm's max drawdown is no more than 15 points deeper than
  SPY's over the same days.
  The other legs are unchanged, and the decision rule is otherwise as
  written. Recorded before any return of this group was computed.
- 2026-11-27, lab scheduler (before any backtest return of this group was computed;
  nothing above is edited by this note):
  1. **Guard B's input.** The read now also reports
     `guard_inputs.e_t_vs_equal_weight`: the treatment's net daily return minus
     `lab/control/equal_weight`'s (the shared monthly book L5, L6 and L9 use, on this read's
     own bars), from the later of the comparison start and L9's common start
     (`--guard-window-start`, read from L9's frozen coverage) to the read's end. That is the
     window L9's lottery distribution is computed on, so the two can be compared day for
     day. L6's primary d_t is already against equal_weight, but over its own comparison window; when that starts before L9's common start, `scripts/lab_guards.py` could not match the two windows. This is guard B's input only. The primary d_t, the gate and the
     decision rule above are unchanged (a test pins that the primary read is identical with
     and without it). If the equal-weight book is not invested before that window starts,
     the input says "unavailable" and guard B fails closed.
  2. **The read is run by `scripts/lab_scheduler.py`** ([lab_README.md](lab_README.md),
     operator decision "Auto-run and push"): coverage first where the study has a coverage
     pass, then the one `--freeze` read in the same pass (`LAB_COVERAGE_COOLING_DAYS` = 0),
     both on one candidate list snapshot (`lab_studies/lab_candidates.txt`) and one end date
     (the last NYSE session before the pass, so no forming bar). A coverage short of the
     500-name universe holds the read for the operator. The frozen file's draft dated note is
     written for an agent to add here.

- 2026-11-30 (operator: the paper start moves to 2026-12-01; no rule, arm, gate or statistic
  changes). The backtest read named under "One fixed-horizon read" is frozen; the scheduler's
  draft note, recorded verbatim:
  L6: "2026-11-28 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l6 --freeze`, data 2005-01-01 to 2026-11-27, comparison from 2005-11-02. d_t mean -3.83%/yr, one-sided p 0.9775, n 5300; gate: control pass, equal_weight pass, low_vol pass. Guards: Holm fail, lottery fail (exploratory input, not an adoption)."
  The gate decides paper-trading eligibility only; the Holm and lottery guards are adoption
  conditions for later reads, never trading conditions. Paper trading therefore starts
  2026-12-01 (Planned start 2026-12-01, instead of 2027-01-04), earlier than the registered
  phase-1 window, because the read had frozen on 2026-11-28. The fidelity and edge reads move
  by the same amount (34 days, per the dates-move rule in lab_README.md):
  Fidelity read: 2027-02-26. Edge read: 2027-11-30. They replace 2027-04-01 and 2028-01-03
  above.

- 2026-12-01 (the FMP bar store, PR 2b; nothing above is edited by this note): the bars cache named
  above, `lab_caches/lab_2005_bars.pkl`, is **not** imported into the new store
  (`data/eod_bar_store.py`): its last bar is mid-session. The store is seeded from the scheduler's
  `from2005_bars_2026-11-27.pkl` instead, and later runs read the store (`docs/experiments/lab_README.md`,
  2026-12-01). The frozen coverage and read above are unchanged and are not re-run.
