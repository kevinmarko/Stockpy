# L1: risk-managed momentum

Status: registered 2026-11-25. Backtest in phase 1 (Dec 7 to 23, 2026);
paper trading starts 2027-01-04 if both arms pass the gate. Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

Does scaling a momentum book by its own volatility, with a crash filter and a
buy/hold band, give a higher net return per unit of risk than the same
momentum rule unmanaged?

## Evidence source

(d) Lab sleeves `lab/l1_momentum/raw` and `lab/l1_momentum/managed`, $5,000
each, plus their 2005 to 2026 backtests. Universe: the lab universe
(lab_README.md rule 1), rebuilt point in time at each backtest rebalance.

## Arms

Shared rule, fixed now and not tuned again: rank by the 12-1 month return
(the return from 12 months ago to 1 month ago, skipping the latest month),
long only, equal weight, rebalanced on the first regular-hours cycle of each
month.

| Arm | Rule | Role |
|-----|------|------|
| raw | Hold the top 20% by 12-1 return, fully invested; sell a name as soon as it leaves the top 20% | control |
| managed | Enter the top 20%, exit only below the top 40% (buy/hold band); exposure = 12% ÷ trailing 6-month realized volatility of the momentum book, lagged one month, capped at 1.0; exposure halved when SPY closes below its level 12 months earlier and VIX is above 25; the rest is uninvested cash | treatment |

The one thing that differs is the risk management (band, volatility scaling
and crash filter together). They are tested as one package; which part did
the work is exploratory.

Builds on `signals/cross_sectional_momentum.py`, `sizing/vol_target.py` and
the `cross_sectional_momentum` adapter in `scripts/refresh_validations.py`
(phase 1 adds `xsec_momentum_managed`).

## Primary metric

d_t = managed's net daily return − raw's net daily return (lab_README.md
rule 6).

Exploratory, cannot change the decision: max drawdown, worst month,
turnover, Sharpe of each arm, each arm against `lab/control/random`.

## Unit of analysis and inference

One trading day, paired across the two arms. Daily differences are
autocorrelated through shared holdings, so the test is the moving-block
bootstrap of lab_README.md rule 7 (20-day blocks), one-sided.

## Minimum n, with the power math

Expected correlation between arms is high (same names, different sizing):
ρ ≈ 0.9 is assumed, to be measured in the backtest. At ρ = 0.9 the
difference's Sharpe is ΔSR / √0.2.

- Backtest, 21 years: detects ΔSR ≈ 2.487 × √0.2 / √21 ≈ 0.24 with 80% power.
  The research doc's simulation showed a Sharpe change of −0.09 with a
  drawdown cut from −22% to −14%, and the published evidence (Barroso and
  Santa-Clara 2015) is an annualized Sharpe rising from 0.53 to 0.97, so an
  effect of the published size is within reach of the backtest. Published
  effects shrink out of sample (McLean and Pontiff 2016), so a smaller one
  may be missed.
- Paper, 12 months: detects only ΔSR ≈ 1.11. It is a fidelity check, not
  an edge test (lab_README.md).

**Planned n: the full 2005 to 2026 backtest, and 12 months of paper days.**

## One fixed-horizon read

- Backtest read: when phase 1's harness run finishes, written into this
  file as a dated note.
- Fidelity read: 2027-04-01.
- Edge read: 2028-01-03.
- Hard stop: none beyond the safety stops in lab_README.md.

## Decision rule

Adopt managed only if, per lab_README.md: its backtest passes the harness
gate and beats raw on d_t with one-sided p < 0.05, its 12-month paper d_t is
not significantly negative (one-sided p > 0.10 for "worse"), and its
fidelity read passed. Drop if paper d_t is significantly negative or
fidelity fails twice.

## What counts as inconclusive

Anything else, including a backtest that beats raw at p ≥ 0.05. The group
runs 12 more months with no change and is read again by the same rule.

## Dated notes

- 2026-11-25: registered.
- 2026-11-25 (phase 1 code, before any backtest data was read): the
  comparison starts at the managed arm's first fill, after its 126-session
  volatility warm-up, so the backtest covers about 2006-07 to 2026-11
  (20.4 years, detecting a Sharpe gain of about 0.25 at rho 0.9, not 0.24).
  The 12-1 return uses closes 22 and 252 sessions back, as the existing
  `cross_sectional_momentum` adapter does. The trailing volatility is the
  band book's own daily return over the 126 sessions to the signal close.
  A month with no VIX print in the last 5 sessions does not trigger the
  crash filter and is counted in the read. The band-only book (band without
  scaling) is reported as exploratory.

- 2026-11-25 (phase 1 code review, still before any backtest data was
  read): the crash filter reads SPY's as-traded close, its price level, as
  the managed arm's rule says ("SPY closes below its level 12 months
  earlier"). The first version read the dividend-adjusted series, whose
  close a year back is scaled down by a year of dividends (about 1.5 to 2%),
  so it missed months when the price sat just below its level a year
  earlier. The adjusted series stays the trading calendar and the source of
  returns.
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
     day. L1's read compares managed against raw, so before this note it carried no e_t against the equal-weight control at all and guard B could never be measured for it. This is guard B's input only. The primary d_t, the gate and the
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
  L1: "2026-11-28 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l1 --freeze`, data 2005-01-01 to 2026-11-27, comparison from 2006-09-01. d_t mean -7.58%/yr, one-sided p 0.9996, n 5091; gate: control pass, managed pass, raw pass. Guards: Holm fail, lottery fail (exploratory input, not an adoption)."
  The gate decides paper-trading eligibility only; the Holm and lottery guards are adoption
  conditions for later reads, never trading conditions. Paper trading therefore starts
  2026-12-01 (Planned start 2026-12-01, instead of 2027-01-04), earlier than the registered
  phase-1 window, because the read had frozen on 2026-11-28. The fidelity and edge reads move
  by the same amount (34 days, per the dates-move rule in lab_README.md):
  Fidelity read: 2027-02-26. Edge read: 2027-11-30. They replace 2027-04-01 and 2028-01-03
  above.

- 2026-11-30, later (live review fixes; no rule, arm, metric, gate or decision rule changes, and
  the frozen backtest read is not re-run or rewritten). Two notes:
  1. **Same-day VIX for the live managed target (the backtest's own reading).** The backtest's
     crash filter reads VIX on the signal day itself. The live sleeve builder runs at about
     02:30 ET, before FRED publishes that day's VIXCLS, and the 5-session staleness allowance
     above silently used the previous session's print. Now, only when the crash filter can
     bind (SPY's as-traded close on the signal day below its close 252 sessions earlier), the
     managed arm's target needs a finite VIX print dated on the signal day; a NULL row (FRED left
     2026-11-27, a half day, NULL) counts as none. Without it the target is held with an error and
     retried next pass, as missing SPY bars are, and is written late when the print arrives. When
     SPY is at or above its level a year earlier, VIX cannot change the target, so nothing waits.
     The raw arm never waits. The 5-session allowance stays as registered for the backtest.
  2. **"Worst month" (exploratory) was not computed by the frozen read.** The read frozen on
     2026-11-28 reports max drawdown but no worst month: for that read the worst month is "not
     computed", and the frozen file is not rewritten to add it. Arm summaries now carry
     `worst_month` (the worst calendar month's compounded net return in the comparison window; a
     partial first or last month counts the days it has) and `worst_month_period`, for the
     fidelity and edge reads and any later backtest. It remains exploratory and cannot change the
     decision.

- 2026-12-02 (operator decision from batch review 16; no rule, arm, metric, gate or decision rule
  changes, nothing above is edited, and the frozen backtest read is not re-run or rewritten).
  **The wait for the signal day's VIX print is bounded.** The 2026-11-30 note above holds the
  managed arm's target while SPY is below its level a year earlier and VIX has no finite print
  dated on the signal day, and nothing ended that wait: a NULL FRED row (as on the 2026-11-27
  half day) would have held the target forever, while the backtest's own rule (`lab_books._asof`,
  at most 5 sessions old) would simply have used the last earlier print. Now the builder still
  waits for the signal day's print, but once 2 NYSE sessions after the signal day have passed
  (the build's bars end is at least the second session after it) with no finite print dated on it,
  the target builds on the latest finite VIX print dated before the signal day, the backtest's
  as-of rule with its 5-session staleness limit, and the target record, the rehearsal summary and
  an info event carry `vix_asof_fallback` (the print's date and value). With no such earlier
  print the target stays held (fail closed). Unchanged: everything else in the same-day VIX rule
  (it applies only when SPY is below its level a year earlier; a NULL row counts as no print; the
  raw arm never waits), the arms, the gate, the guards and the dates. SPY is above its level a
  year earlier at this writing, so this changed no target so far.
