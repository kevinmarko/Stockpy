# S3: entry caps and regime levels

Status: registered 2026-11-24. The study starts on ET session 2026-11-25.
Template and rules: [README.md](README.md). Implementation plan:
`.claude/s3_entry_rule_arms_implementation_plan.md`.

## Question

Are main_pipeline's entry caps and its regime handling too strict? In
particular:

- Would it do better with looser caps: the daily-entry cap, the per-sector
  cap or the 20-day run-up cap?
- What regime sizing level works best: block, the 0.25 size-down floor, 0.5,
  or no regime sizing?

## Evidence source

The rule-study shadow ledger: table `rule_shadow_legs`, written by
`execution/rule_shadow.py` from `RuleShadowStep`, with the arms' entry
decisions made from the entry-decision log's BUY candidates. No paper capital
is used. Nothing reaches the paper account, the feature freeze, Kelly or the
Robinhood queue.

Why a shadow study and not live arms: main_pipeline made 32 trades over 4
entry days and has not entered anything since 2026-11-02. Arms that split the
paper account would each get a handful of trades a month. A shadow arm costs
no capital, so it takes every BUY candidate its rules allow, on the same
candidates, prices and days as the live rules. That pairs the comparison.

## Arms

Every arm shares the live exit rule: the 2.5×ATR stop
(`PAPER_PIPELINE_ATR_STOP_MULTIPLE`) plus the signal exits. Each treatment arm
changes one dimension from arm A. The values below are the registry values in
`execution/rule_studies.py` (`EntryArmProfile`).

| Arm | Daily cap | Sector cap | Run-up cap | Regime floor | Regime veto | The one difference |
|-----|-----------|------------|------------|--------------|-------------|--------------------|
| A | 3 | 2 | 0.10 | 0.25 | no | control, the live rules |
| B | none | none | 0.10 | 0.25 | no | no daily cap and no sector cap |
| C | 3 | 2 | none | 0.25 | no | no run-up cap |
| D | 3 | 2 | 0.10 | 0.50 | no | regime floor 0.50 |
| E | 3 | 2 | 0.10 | 1.00 | no | no regime sizing (multiplier 1.0) |
| F | 3 | 2 | 0.10 | 0.25 | yes | regime veto applied: no entry when the macro kill switch or HMM risk-off would block |

Live settings each value corresponds to:

- Daily cap: `PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY` (3).
- Sector cap: `PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR` (2).
- Run-up cap: `PAPER_PIPELINE_MAX_RUNUP_20D` (0.10).
- Regime floor: `HMM_BEAR_MIN_SIZE_MULTIPLIER` (0.25) in size-down mode.
- Regime veto: live paper skips the regime vetoes
  (`PAPER_PIPELINE_SKIP_REGIME_GATES`, default on). Arm F applies them.

Rules no arm varies (earnings blackout, stop re-entry cooldown, kill switch,
the risk-gate checks other than the regime ones) apply to every arm as they
did live.

While the live control settings no longer equal arm A's values, the study
opens no new legs (existing legs run to exit): pairs opened under a different
live rule would not be comparable.

## Mechanism

1. Arms decide entries from the cycle's BUY candidates in the entry-decision
   log, using the per-rule verdicts recorded there, walking them in the live
   loop's order. At zero capital.
2. A leg opens at the recorded decision price, net of the paper cost model.
   Its weight is the recorded sizing weight × the arm's regime multiplier
   `max(floor, HMM risk-on p)`, clamped to `MAX_POSITION_WEIGHT`. Arm E uses a
   multiplier of 1.0. A candidate with no decision price opens nothing.
3. Path-dependent caps (the daily count and the per-sector count) are counted
   from each arm's own legs plus the holdings that existed before the study.
4. Exits are the shared S2-style exit loop on the cycle's dashboard row: a
   signal exit first, otherwise the 2.5×ATR stop. A leg with no dashboard row
   for 3 sessions becomes `row_lost`. Names kept only for open legs are
   observe-only (the shared cap `RULE_STUDY_MAX_UNIVERSE_SYMBOLS`, default 25,
   counts S2 and S3 leg symbols together), as in S2.
5. Legs are stored in `rule_shadow_legs`, idempotent per (study, arm, symbol,
   decision).

## Primary metric

The paired daily difference of each treatment arm from arm A:

`D_arm(d) = R_arm(d) − R_A(d)`

where `R(d)` is the sum, over that arm's legs entered on ET session d, of
weight × net return. Only completed sessions count: legs entered on the day
the report runs are left out until that session is over. A day where an arm
entered nothing has `R = 0` for that arm (no position, no return). A leg whose
return cannot be measured (`row_lost`, no price, no weight) is left out of `R`
and counted, never treated as 0. Net return is the round trip after the paper cost model;
a leg still open at the read is marked to market at its last seen price. One
metric only. Per-trade mean return, the 5th-percentile trade and the count of
extra entries are secondary and exploratory: they cannot change the decision.
The worst-week drawdown is not a second metric but a guard in the decision
rule below: it can only block an ADOPT, never cause one.

This captures both what an arm adds (more entries) and how it sizes them
(regime levels).

## Unit of analysis and inference

- **Unit:** one ET session, paired across arms. Same-day entries share market
  moves, so the effective n is closer to the number of days than the number of
  trades. That is why the study counts days.
- **Zeros:** sessions where an arm took the same entries at the same weights as
  A give D = 0, so the test makes no normality assumption.
- **Test:** week-clustered sign-flip p-values of the mean of D (clusters are ET
  ISO weeks, 10,000 seeded draws), one-sided.
- **Multiplicity:** Holm step-down across the 5 treatment arms at a
  family-wise one-sided α = 0.05. The report shows each arm's lower bound next
  to its Holm decision.

## Minimum n and power

Same-day entries are correlated, so the read point is set in days, not trades:
**60 ET sessions from 2026-11-25, with at least 40 divergent sessions** (a
session where some arm's set of (symbol, weight) entries differed from A's).
Only sessions where the study is known to have run count toward both numbers;
sessions it did not observe (paused, daemon down, shadow step failed) are
reported separately and never counted as zero-difference sessions.

Honest statement of what this can and cannot detect:

- The per-session standard deviation of D is not measured yet. No power
  figure is claimed here, because inventing one would be fabricating it.
  Most sessions will have D = 0 for an arm that differs from A rarely, so the
  effective sample is the divergent sessions, not 60.
- A week-clustered test on 60 sessions has about 12 clusters. With so few
  clusters and Holm over 5 arms, only a large and consistent daily edge can be
  detected. A small edge will come back KEEP, which means "not shown", not
  "no effect".
- Arms that rarely diverge from A (for example a run-up cap that seldom
  binds) may never reach 40 divergent sessions on their own. The divergence
  requirement is on any arm, so it does not guarantee each arm is measured; an
  arm with little divergence will simply have a wide lower bound.
- A pre-read replay of the log on stored data may estimate the variance before
  the read. It is never the verdict.

## One fixed-horizon read

- **Read point:** the first cycle after 60 ET sessions from 2026-11-25 with at
  least 40 divergent sessions.
- **Hard stop:** 26 weeks after the start date, 2027-05-26. If that comes
  first, read what exists. An arm short of the required sessions gets the
  verdict UNDERPOWERED, which means "not measured", not "no effect".
- **Before the read point**, `scripts/rule_study_report.py` prints progress
  only: sessions elapsed, divergent sessions, legs per arm, open/closed/
  `row_lost` counts, weeks elapsed and arm A's agreement. It prints no D, no
  mean, no lower bound and no verdict.
- **The read is frozen.** The first report run at or after the read point
  writes `OUTPUT_DIR/rule_studies/s3_entry_rules_read.json`; every later run
  prints that file, so legs that keep closing cannot move the verdict.
- **The read never freezes on unreadable or unavailable data.** An unreadable
  file is reported as an error and never overwritten; if the inputs are
  unavailable the read stays pending.

## Decision rule

For each treatment arm X, the verdict is ADOPT only if both hold:

1. Holm's step-down rejects the null for X, so X's daily difference from A is
   shown to be positive at the family-wise one-sided 0.05 level, with the
   lower bound shown.
2. The drawdown rule holds: X's worst week of summed D is no worse than 1.5×
   arm A's worst week. Weeks are ISO weeks of the read window. With
   `loss_D = max(0, −(worst weekly ΣD))` and `loss_A = max(0, −(worst weekly
   ΣR_A))`, the rule holds when `loss_D ≤ 1.5 × loss_A`; if arm A never lost
   a week, X must have no losing week of D. If it cannot be measured, there is
   no ADOPT.

Otherwise the verdict is KEEP: the live value stays. If several arms are
ADOPT, each is reported; the adoption step applies one change per read (see
"What happens on ADOPT").

## Shadow validity

Arm A's simulated entries must replicate what main_pipeline really took.

- **Agreement:** the Jaccard overlap of arm A's entered (symbol, ET session)
  set with the live `taken` rows of the entry-decision log (main_pipeline,
  completed sessions from the start date) must be at least 0.90. "Taken" means
  the paper broker accepted the order, not that it filled.
- **What agreement does and does not show.** Arm A starts from the same
  candidates as live, so the overlap mainly detects cycles the shadow missed
  and gross replay errors. It does not validate the run-up, cap or weight
  simulation of arms B–F, and it ignores weights; the arm-A golden test in
  `tests/test_entry_rule_arms.py` covers the replay logic instead.
- Below 0.90, every arm's verdict is SHADOW_INVALID.
- With too few live entries to measure it, agreement is unavailable and the
  read is pending: no verdict, and the read is not frozen.

## What counts as inconclusive

Each of these keeps the live value:

- KEEP: no arm meets the decision rule.
- UNDERPOWERED: the hard stop was reached short of the required sessions.
- SHADOW_INVALID: agreement is below 0.90.

An inconclusive read can lead to a new, separately registered study. It is
never a re-read of this one.

## What happens on ADOPT

Stage 3 of the plan is approved: the winning value is applied automatically to
the paper pipeline's paper-only settings.

- One change per study read.
- Every change writes an audit row, sends a push alert and has a one-step
  rollback.
- It never touches real money or the Robinhood queue (`PAPER_TRADING`,
  `ADVISORY_ONLY`, every `ROBINHOOD_*` key, queue mode, notional caps and
  credentials are outside what it may write).
- The next study starts from the new control: arm A is pinned to the adopted
  live value.

The mechanics are specified in the plan's Stage 3 section; this file
registers only the trigger.

## Honest limits

- **Shadow fills.** Legs open at the recorded decision price plus the cost
  model. There is no market impact and no cash constraint, so an arm that takes
  many more entries is credited with fills and capital the real account may not
  have.
- **Rule-skipped candidates.** A candidate a live rule skipped never reached
  the later checks (risk gate, quote). A looser arm is assumed to pass them,
  which biases the looser arms (B, C, and D's and E's larger sizes) optimistically.
  This is disclosed; how big the effect is will be reported.
- **Sizing of rule-skipped candidates.** A candidate withheld at the run-up or
  cap rules was never sized live, so the arm sizes it at the weight it would
  have had: its Kelly Target, else the paper probe for that row. The probe's
  gross budget for the cycle and the path-dependent risk checks (portfolio
  heat, gross cap, position limits) are not re-simulated for the extra names.
- **Only live candidates.** An arm can enter only names the live loop saw as
  BUY candidates that cycle; it cannot discover others.
- **Holdings sold this cycle.** Pre-study holdings are read after the cycle's
  orders, so one sold in the same cycle no longer counts toward that cycle's
  sector caps.
- **Arm F is stricter than the live risk gate when the HMM is unmeasured.**
  With no HMM reading the risk gate's `hmm_regime` check passes, but arm F
  records the regime verdict as unavailable and withholds the entry (fail
  closed). Arm F therefore measures "the regime veto, plus no entries when the
  regime cannot be read".
- **Larger regime sizes skip the gross cap.** Arms D and E scale every leg's
  weight up (clamped per position to `MAX_POSITION_WEIGHT`), but the
  cycle-wide `MAX_PORTFOLIO_GROSS` cap is not re-applied, so their total
  exposure can exceed what the real account would allow.
- **Missed live positions.** A main_pipeline position opened after the start
  date on a cycle the shadow step missed has no arm-A leg, so it never counts
  toward arm A's sector cap.
- **Candidate order.** Cap decisions replay the live loop's order. With the
  execution priority queue on (`EXECUTION_PRIORITY_QUEUE_ENABLED`, default off)
  that order is not recorded faithfully, so the study pauses instead.
- **Signal quality is fixed.** The candidates are the ones the pipeline
  produced. The study cannot say anything about better signals.
- **Survivorship.** Legs follow live decisions, so entries are not
  survivorship-biased, but names that leave the universe become `row_lost` and
  are counted and shown.
- **Pre-study holdings.** Holdings that existed before 2026-11-25 seed every
  arm's sector counts, which can make early sessions look more constrained
  than a steady state would.
- **Regime mix.** One regime may dominate the 60 sessions, so a regime level
  that wins here may not win in another regime.

## Amendments

Dated and append-only. None yet.
