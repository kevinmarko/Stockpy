# L5: short-term reversal

Status: registered 2026-11-25 (operator decision of 2026-11-25, recorded in
[lab_README.md](lab_README.md)). Backtest in phase 1; paper trading starts
2027-01-04 only if the treatment arm passes the gate. Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

Does buying last week's biggest losers in the lab universe, held for one
week, earn more after `TieredCostModel` costs than simply holding the whole
universe at equal weight?

## Evidence source

(d) Lab sleeve `lab/l5_short_term_reversal/losers`, $5,000, plus its 2005 to
2026 backtest. Its control is the shared equal-weight universe arm
`lab/control/equal_weight` (defined below and in the lab_README.md note of
2026-11-25). Universe: the lab universe (lab_README.md rule 1), rebuilt point
in time at every monthly universe date; between universe dates the weekly
ranking uses the latest universe.

## Arms

| Arm | Rule | Role |
|-----|------|------|
| equal_weight (shared, `lab/control/equal_weight`) | Every name in the lab universe, equal weight, fully invested, rebalanced on the first regular-hours cycle of each month | control |
| losers | Each week, rank the universe by its 5-session total return to the last close of the week; hold the bottom 10% (50 names), equal weight, fully invested; replace the whole book at the next weekly rebalance | treatment |

The one thing that differs is the reversal tilt: the treatment holds a
weekly-chosen tenth of the same universe the control holds in full.

**Why this control and not "the same rule without the tilt".** A weekly
equal-weight book of the whole universe trades only the drift back to equal
weight, so it differs from the monthly equal-weight book by a few basis
points of cost a year. Sharing one equal-weight arm across L5, L6 and L8
saves $10,000 of lab cash (see the cash note in lab_README.md), and keeps
the costs of weekly trading inside the treatment, which is the honest
question: a reversal edge that its own turnover eats is not an edge. The
random control (`lab/control/random`) is reported as a secondary floor, as
for every stock group.

Nothing is tuned. The 5-session window, the bottom 10% and the one-week hold
are the textbook choice (Jegadeesh 1990; Lehmann 1990) and are fixed now.

## Timing

Signal at the last session's close of each calendar week; trade at the next
session's close (lab_README.md phase-1 choice 2, applied weekly); returns
from the session after. The one-session wait gives up part of the reversal,
which is concentrated in the first days; that loss is real for a sleeve that
trades at the close, so it is kept.

## Primary metric

d_t = losers' net daily return − equal_weight's net daily return
(lab_README.md rule 6).

Exploratory, cannot change the decision: gross d_t (to show how much the
costs take), turnover, the losers arm against `lab/control/random`, the
2015 to 2026 sub-period on its own, and the result with names that reported
earnings in the ranking week left out (reversal after news is known to be
weaker, Chan 2003).

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, one-sided
(lab_README.md rule 7).

## Minimum n, with the power math

A tenth of the universe against all of it: ρ ≈ 0.8 is assumed, to be
measured. At ρ = 0.8 the difference's Sharpe is ΔSR / √0.4.

- Backtest, about 21 years (2005 to 2026, after a one-week warm-up):
  detects ΔSR ≈ 2.487 × √0.4 / √21 ≈ 0.34 with 80% power.
- Paper, 12 months: detects only ΔSR ≈ 1.57; fidelity check only.

The literature's gross reversal profit is large, but it lives mostly in
small, illiquid names and is roughly the size of a round-trip cost in large
caps (Avramov, Chordia and Goyal 2006; De Groot, Huij and Zhou 2012). The
lab universe is the 500 most liquid names, so a net result near zero or
negative is the likely outcome, and that is a useful answer.

**Planned n: the full 2005 to 2026 backtest, and 12 months of paper days.**

## One fixed-horizon read

- Backtest read: when its phase-1 run finishes, written here as a dated note.
- Fidelity read: 2027-04-01. Edge read: 2028-01-03. Both move to three and
  twelve months after the actual start if paper trading starts later.

## Decision rule

Adopt losers only if, per lab_README.md: its backtest passes the harness
gate (DSR > 0.95, net Sharpe > 0.5, max drawdown < 30%; PBO is not
measurable for a single-configuration arm, lab_README.md note of
2026-11-25) and beats equal_weight on d_t with one-sided p < 0.05, its
12-month paper d_t is not significantly negative (one-sided p > 0.10 for
"worse"), and its fidelity read passed. Drop if paper d_t is significantly
negative or fidelity fails twice.

If the multiple-testing guard proposed in lab_README.md (note of 2026-11-25)
is signed off by the operator before this group's backtest read, the
backtest p-value must also pass it.

## What counts as inconclusive

Anything else. Run 12 more months with no change, read again by the same
rule.

## Data sources and point-in-time handling

- Prices: the FMP bars the lab backtest already uses (adjusted closes for
  returns, as-traded closes for the universe rule and the cost model,
  lab_README.md phase-1 notes). Only closes on or before the signal day
  enter the ranking.
- Earnings dates (exploratory cut only): FMP `/earnings` rows, read as in
  [l7_earnings_drift.md](l7_earnings_drift.md); never an input to the primary
  rule.

## Honest data gaps

- Before 2015 the universe candidates are names that still exist
  (lab_README.md rule 1, survivorship caveat). Losers that later went
  bankrupt are missing, which flatters a buy-the-losers rule more than most:
  the 2015 to 2026 sub-period is reported on its own for this reason.
- The cost model's spread tier is the large-cap tier. Weekly turnover near
  200% a month makes the result sensitive to that assumption; the fidelity
  read's "realized cost within 50% of the model" check is the guard.

## Dated notes

- 2026-11-25: registered, with the shared `lab/control/equal_weight` control.
- 2026-11-27 (phase 1 code, before any backtest data was read): the runner is
  `scripts/lab_backtest.py --study l5` with `validation/lab_price_books.py`.
  How the registered rule is read, fixed now:
  1. A week is Monday to Sunday; its signal day is its last real session (a
     Friday holiday moves it to Thursday). The last, unfinished week is
     never a signal.
  2. "The bottom 10% (50 names)" is held as the bottom 10% of the names
     ranked, but never fewer than 50 (and never more than were ranked), so
     a universe short of 500 does not shrink the book below the registered
     50 names. With the full 500 the two readings agree.
  3. A name is ranked only when all 6 closes of its 5-session window are
     present; a gap is never a return.
  4. The read starts the session after the later of the two arms' first
     fills, so d_t is never read while one arm is still in cash (corrected
     the same day by batch review #7, still before any data was read: the
     first version started on the fill day itself, when the arm had not yet
     earned anything and was paying its buy-in cost).
  5. The earnings-week cut (exploratory) needs the FMP `/earnings` events
     cache that L7's coverage pass builds; until then the report says it
     was not computed.
  `--coverage-only` prints each arm's membership counts and name turnover and
  computes no return; run it before the read.
- 2026-11-27 (coverage pass, before any return was computed): `python -m scripts.lab_backtest
  --study l5 --bars-cache <cache> --coverage-only`, exit 0.
  Run on the operator's machine at `origin/main` `0608f9369`+, real FMP bars (dividend-adjusted
  for returns, non-split-adjusted for the universe and costs), 2005-01-01 to 2026-11-27 (the last
  bar is mid-session on the 11-27 half day), candidates = the 1,359 symbols in `price_bars` minus
  the reviewed ETF list, bars cache `~/.stockpy_local/lab_caches/lab_2005_bars.pkl` (shared by L5,
  L6 and L9, so the reads use the same bars). Universe: 260 monthly rebalances, **0 short of 500**
  (smallest 500). No return, d_t or gate was computed or read.

  | Arm | Fills | Names held (mean / fewest) | Names replaced per fill |
  |---|---|---|---|
  | losers | 1,130 weekly | 50.0 / 50 | 84.69% |
  | equal_weight | 260 monthly | 500.0 / 500 | 1.49% |

  Names ranked per weekly signal: 498 to 500 of 500 (a name needs all 6 closes of its window).
  The 50-name floor and the 10% rule agree at every signal. Weekly turnover near 85% of names
  is in line with the study's "near 200% a month" cost warning; the fidelity read's realized-cost
  check is the guard.
- 2026-11-27, later (operator decisions recorded in
  [lab_README.md](lab_README.md), items 1 and 2; nothing above is edited by
  this note).
  1. Gate: this group's control is `lab/control/equal_weight`, and rule 4
     stops a group whose control fails. So L5 paper trades from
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
     day. L5's primary d_t is already against equal_weight, but over its own comparison window, which starts before L9's (L9's slowest strategies first fill in 2006), so `scripts/lab_guards.py` could never match the two windows. This is guard B's input only. The primary d_t, the gate and the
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
  L5: "2026-11-28 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l5 --freeze`, data 2005-01-01 to 2026-11-27, comparison from 2005-04-05. d_t mean 1.90%/yr, one-sided p 0.2730, n 5448; gate: control pass, equal_weight pass, losers pass. Guards: Holm fail, lottery fail (exploratory input, not an adoption)."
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
