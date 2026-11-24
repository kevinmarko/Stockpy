# S3: entry caps and regime levels

Status: registered 2026-11-24, amended 2026-11-24 before the start (see
Amendments). The study starts on ET session 2026-11-25.
Template and rules: [README.md](README.md). Implementation plan:
`.claude/s3_entry_rule_arms_implementation_plan.md`.

## Question

Are main_pipeline's entry rules, as deployed, the right ones? Since
2026-11-23 the live paper control runs with the daily-entry cap and the
20-day run-up cap off (runtime flags), the per-sector cap at 2, the regime
size-down floor at 0.25, and the regime vetoes skipped on paper. In
particular:

- Would it do better with the one cap still on (the sector cap) removed, or
  with either cap the operator turned off put back?
- What regime handling works best: the 0.25 size-down floor, 0.5, no regime
  sizing, or the block-mode regime vetoes?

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
changes one rule from arm A. The values below are the registry values in
`execution/rule_studies.py` (`EntryArmProfile`); "off" is `None` in the
registry and 0 in the live setting.

| Arm | Daily cap | Sector cap | Run-up cap | Regime floor | Regime veto | The one difference |
|-----|-----------|------------|------------|--------------|-------------|--------------------|
| A | off | 2 | off | 0.25 | no | control, the deployed live rules |
| B | off | off | off | 0.25 | no | sector cap off |
| C | off | 2 | 0.10 | 0.25 | no | run-up cap 0.10 back on |
| D | off | 2 | off | 0.50 | no | regime floor 0.50 |
| E | off | 2 | off | 1.00 | no | no regime sizing (multiplier 1.0) |
| F | off | 2 | off | 0.25 | yes | block-mode regime vetoes applied |
| G | 3 | 2 | off | 0.25 | no | daily cap 3 back on |

Live setting each column maps to (arm A's value, which the live setting must
equal or the study pauses):

- Daily cap: `PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY` (0 = off; field default 3).
- Sector cap: `PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR` (2).
- Run-up cap: `PAPER_PIPELINE_MAX_RUNUP_20D` (0 = off; field default 0.10).
- Regime floor: `HMM_BEAR_MIN_SIZE_MULTIPLIER` (0.25), with
  `HMM_REGIME_GATE_MODE` = `size_down`. The arm's multiplier is
  `max(floor, HMM risk-on p)`; arm E uses 1.0.
- Regime veto: live paper skips the regime vetoes
  (`PAPER_PIPELINE_SKIP_REGIME_GATES` on). Arm F applies the block-mode
  regime vetoes: no entry when the macro kill switch would force a hold
  (the rule of `strategy_engine._kill_switch_forces_hold`: always while
  `MACRO_REGIME_GATE_ENABLED` is on; with it off, when the macro inputs are
  missing or the regime is RECESSION or CREDIT EVENT), or when the HMM
  risk-off probability is above `HMM_RISK_OFF_BLOCK_THRESHOLD`.

The shipped field defaults (daily cap 3, run-up cap 0.10) are not arm A, so a
deployment without the 2026-11-23 runtime flags pauses the study.

**Arms D and E are scalar multiples of arm A.** The caps count entries, not
weights, so D and E take exactly A's names on every session; only the size
changes. Each leg's weight is A's weight × `r`, with
`r = max(floor, p) / max(0.25, p)` (before the `MAX_POSITION_WEIGHT` clamp).
So `D_D(d) = Σ (r − 1) × w_A × excess` over A's legs, which is
`(r − 1) × R_A(d)` when p is the same for the day's legs. For D, `r = 1`
whenever p ≥ 0.5 (no divergence), up to 2 when p ≤ 0.25. For E,
`r = 1 / max(0.25, p)`, above 1 unless p = 1. Their test is therefore:
"is A's own market-adjusted return on the low-p sessions above zero?" The
metric and the drawdown guard stay as registered for them; the consequence
for the guard is stated under the decision rule.

Rules no arm varies (earnings blackout, stop re-entry cooldown, kill switch,
the risk-gate checks other than the regime ones) apply to every arm as they
did live.

While the live control settings no longer equal arm A's values, the study
opens no new legs (existing legs run to exit): pairs opened under a different
live rule would not be comparable.

## Mechanism

1. Arms decide entries from the cycle's BUY candidates in the entry-decision
   log, using the per-rule verdicts recorded there, walking them in the
   recorded order. At zero capital.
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
6. The ledger records each ET session on which the entry study actually ran
   unpaused (`RuleShadowStore.observed_sessions`). Only those sessions are
   **observed**.

## Primary metric

The paired daily difference of each treatment arm from arm A, over observed
sessions:

`D_arm(d) = R_arm(d) − R_A(d)`, with `R(d) = Σ weight × excess` over that
arm's legs entered on ET session d, and
`excess = net return − SPY return over the leg's own holding window`.

- **Market adjustment, beta 1.** The SPY return runs from SPY's stored close
  on the leg's entry ET session (the decision session) to its stored close on
  the exit ET session, or on the session of the last mark for a leg still
  open (a leg never marked is valued at its entry price over an empty window,
  SPY return 0). Closes come from `HistoricalStore.read_stored_bars`, the
  same stored bars `scripts/fill_entry_decision_outcomes.py` uses; no new
  data source and no fetch. Beta is fixed at 1, not estimated.
- **Why adjust.** A leg's whole multi-week return is booked to its entry day,
  so neighbouring cohorts share market moves, and the extra long exposure of
  B, D and E (and the exposure the tighter C and G give up) moves with the
  market. A
  simulation in review showed the unadjusted test over-rejecting: up to
  about 14% at a nominal 5% with zero edge, and 34% with market drift. In
  this repo's test (`test_null_rejection_with_overlapping_holds_and_a_market_factor`:
  zero rule edge, a common market factor with drift, beta 1, 10–15 session
  holds, about 12 week clusters, 500 seeded trials) the market-adjusted test
  rejected 4.0% at 5% and the unadjusted one 27%; a 3,000-trial run of the
  same design gave 5.0% at 5% and 0.9% at 1%.
- A leg whose excess cannot be measured (`row_lost`, no price, no weight, no
  stored SPY close on its window) is dropped from BOTH sides of that
  session's pair and counted, never treated as 0. A SPY close missing after
  SPY's last stored bar may not be stored yet: the read then stays pending.
- Only completed observed sessions count: legs entered on the day the report
  runs are left out until that session is over. An observed session where an
  arm entered nothing has `R = 0` for that arm (no position, no return).
  Net return is the round trip after the paper cost model; a leg still open
  at the read is marked to market at its last seen price.
- One metric only. Per-trade mean return, the 5th-percentile trade and the
  count of extra entries are secondary and exploratory: they cannot change
  the decision. The worst-week drawdown and the row_lost share are guards in
  the decision rule below: they can only block an ADOPT, never cause one.

This captures both what an arm adds (more entries) and how it sizes them
(regime levels).

## Unit of analysis and inference

- **Unit:** one observed ET session, paired across arms. Same-day entries
  share market moves, so the effective n is closer to the number of sessions
  than the number of trades.
- **Clusters:** the ET ISO weeks of the entry sessions (entry-cohort weeks).
  A week cluster is the sum of D over that week's observed sessions. It is not
  the arm's concurrent calendar P&L for that week.
- **Zeros:** sessions where an arm took the same entries at the same weights as
  A give D = 0, so the test makes no normality assumption.
- **Test:** one-sided week-clustered sign-flip p-value of mean D ≤ 0, on the
  raw week sums. With at most 16 non-zero week clusters the p-value is exact:
  all 2^k sign patterns of the k non-zero week sums are enumerated (zero weeks
  cannot change the total). Above 16 it is a seeded Monte Carlo of 10,000
  draws.
- **Multiplicity:** Holm step-down across the 6 treatment arms (B–G) at a
  family-wise one-sided α = 0.05. An arm with no p-value stays in the family.
- **The lower bound shown is not the test.** The report prints a centred,
  unadjusted 95% wild-bootstrap lower bound next to each arm, labelled
  "unadjusted display bound, not the test". It plays no part in any verdict
  or in choosing the recommended arm.

## Minimum n and power

**Read point: 60 observed ET sessions from 2026-11-25, or the hard stop.**
Sessions the study did not observe (paused, daemon down, shadow step failed)
are reported separately and never counted as zero-difference sessions. They
are not in D, not in the read point and not in the week clusters.

**Per-arm requirement: 8 divergent ISO weeks** (`min_divergent_weeks`). A
session is divergent for an arm when the arm's set of (symbol, weight) entries
differs from A's; a week is divergent for an arm when any of its observed
sessions is. For D and E a weight-only difference is the divergence, by
design. An arm with fewer than 8 divergent weeks is **NOT_MEASURED**.

Why per arm and not study-wide: main_pipeline entered on about 10% of
sessions, so the earlier requirement of 40 divergent sessions in 26 weeks was
out of reach, and a study-wide count never guaranteed that any one arm was
measured.

**The smallest attainable p.** With exact enumeration over k non-zero week
clusters, the smallest p the test can return is 2^-k (every week positive).
Holm's first step is 0.05/6 ≈ 0.0083, so an arm at that step needs at least
7 non-zero weeks, all positive (2^-7 ≈ 0.0078); its last step, 0.05, needs at
least 5. An arm whose smallest attainable p is above its own Holm threshold
(α / (6 − r) at its rank r in the step-down order) cannot be rejected
whatever its data, and is **NOT_MEASURED**, not KEEP.

Indicative power, from a simulation in the statistics review (not measured on
this ledger):

| Entry pattern | Per-trade edge | Power at 0.01 | Power at 0.05 |
|---|---|---|---|
| ~6 trades/week, spread out | 4% | 49% | 81% |
| ~6 trades/week, spread out | 6% | 82% | 98% |
| Bursty | 8% | 13% | 53% |
| C-like rare extra trades | 10% | <5% | 29% |

What this can and cannot detect:

- The per-session standard deviation of D on this ledger is not measured yet.
  The table above is a simulation, not a property of this study.
- With about 12 week clusters and Holm over 6 arms, only a large and
  consistent edge is detectable. A small edge comes back KEEP, which means
  "not shown", not "no effect". An arm that diverges in bursts or rarely
  (C, and G while the daily cap seldom binds) will likely be NOT_MEASURED.
- A pre-read replay of the log on stored data may estimate the variance before
  the read. It is never the verdict.

## One fixed-horizon read

- **Read point:** the first report run after 60 observed ET sessions from
  2026-11-25.
- **Hard stop:** 26 weeks after the start date, 2027-05-26. If that comes
  first, read what exists; each arm is still judged against its own
  divergent-week and smallest-p requirements.
- **Before the read point**, `scripts/rule_study_report.py` prints progress
  only: observed and unobserved sessions, divergent sessions and weeks per
  arm, legs per arm, open/closed/`row_lost` counts, weeks elapsed and arm A's
  agreement. It prints no D, no mean, no lower bound and no verdict.
- **The read is frozen.** The first report run at or after the read point
  writes `OUTPUT_DIR/rule_studies/s3_entry_rules_read.json`; every later run
  prints that file, so legs that keep closing cannot move the verdict.
- **The read never freezes on unreadable or unavailable data.** An unreadable
  file is reported as an error and never overwritten. The read stays pending
  while the observed sessions are unavailable (the store cannot list them), the
  SPY closes are unavailable or not yet stored for a leg's window, the live
  entry decisions are unreadable, or the agreement is unavailable before the
  hard stop (see Shadow validity for the one exception at the hard stop).

## Decision rule

For each treatment arm X, in this order:

1. Agreement below 0.90: SHADOW_INVALID (every arm).
2. Fewer than 8 divergent weeks, no non-zero week cluster, or a smallest
   attainable p above its Holm threshold: NOT_MEASURED.
3. ADOPT only if all hold:
   - Holm's step-down rejects the null for X: X's market-adjusted daily
     difference from A is shown to be positive at the family-wise one-sided
     0.05 level.
   - The drawdown rule holds: X's worst entry-cohort week of summed D is no
     worse than 1.5× arm A's worst entry-cohort week of summed R_A. With
     `loss_D = max(0, −(worst weekly ΣD))` and `loss_A = max(0, −(worst
     weekly ΣR_A))`, the rule holds when `loss_D ≤ 1.5 × loss_A`. When arm A
     has no losing week (`loss_A = 0`), any negative week of D blocks ADOPT.
     If it cannot be measured, there is no ADOPT.
   - The row_lost share of legs is at most 0.10 (`max_row_lost_share`) for X
     and for arm A (A's lost legs drop pairs from every arm's D). Above it, X
     is KEEP with that reason.
4. Otherwise KEEP: the live value stays.

The drawdown guard for D and E: with a constant ratio r,
`loss_D = (r − 1) × loss_A`, so the guard holds when r ≤ 2.5. For D, r ≤ 2,
so the guard never binds. For E, r = 1 / max(0.25, p) is above 2.5 when the
HMM risk-on probability p is below 0.4: in a worst week with p below 0.4, E
cannot be ADOPT, whatever its p-value.

**Recommended arm.** If several arms are ADOPT, the recommended arm is the one
with the smallest Holm-adjusted p, then the larger mean D (then the arm
letter). The display lower bound is never used. Each ADOPT arm is reported;
the adoption step applies only the recommended one (see "What happens on
ADOPT").

## Shadow validity

Arm A's simulated entries must replicate what main_pipeline really took.

- **Agreement:** the Jaccard overlap of arm A's entered (symbol, ET session)
  set with the live `taken` rows of the entry-decision log (main_pipeline),
  both restricted to the observed sessions, must be at least 0.90. "Taken"
  means the paper broker accepted the order, not that it filled.
- **Minimum:** at least 30 live taken entries in observed sessions
  (`min_agreement_entries`). With fewer, agreement is unavailable: no verdict
  and no freeze, the read stays pending, except at the hard stop.
- **At the hard stop**, if agreement is still unavailable for too few live
  entries, every arm is NOT_MEASURED and that read may freeze, so the study
  never pends forever. Unreadable decisions are a data gap, not this case:
  they keep the read pending.
- **What agreement does and does not show.** Arm A starts from the same
  candidates as live, so the overlap mainly detects cycles the shadow missed
  and gross replay errors. It does not validate the run-up, cap or weight
  simulation of arms B–G, and it ignores weights; the arm-A golden test in
  `tests/test_entry_rule_arms.py` covers the replay logic instead.
- Below 0.90, every arm's verdict is SHADOW_INVALID.

## What counts as inconclusive

Each of these keeps the live value:

- KEEP: the arm was measured and did not meet the decision rule.
- NOT_MEASURED: the arm had fewer than 8 divergent weeks, could not reach its
  Holm threshold, or (at the hard stop) the agreement could not be measured.
  This means "not measured", not "no effect".
- SHADOW_INVALID: agreement is below 0.90.

An inconclusive read can lead to a new, separately registered study. It is
never a re-read of this one.

## What happens on ADOPT

Stage 3 of the plan is approved: the recommended arm's value is applied
automatically to the paper pipeline's paper-only settings.

- One change per study read: the recommended arm, chosen by the registered
  tie-break above.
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

- **Market adjustment is approximate.** Beta is 1 for every name, not
  estimated, so a high- or low-beta pick keeps part of the market move. The
  SPY window is close to close on the entry and exit sessions, while the leg
  enters and exits intraday at its decision and exit prices, so part of the
  entry and exit sessions' market move is mismatched. A leg opened and closed
  in one session is not adjusted at all (an empty window).
- **Shadow fills.** Legs open at the recorded decision price plus the cost
  model. There is no market impact and no cash constraint, so an arm that takes
  many more entries is credited with fills and capital the real account may not
  have.
- **Rule-skipped candidates.** A candidate a live rule skipped never reached
  the later checks (risk gate, quote). A looser arm is assumed to pass them,
  which biases the looser arm (B) and D's and E's larger sizes optimistically.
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
  closed). Arm F therefore measures "the block-mode regime vetoes, plus no
  entries when the regime cannot be read".
- **Larger regime sizes skip the gross cap.** Arms D and E scale every leg's
  weight up (clamped per position to `MAX_POSITION_WEIGHT`), but the
  cycle-wide `MAX_PORTFOLIO_GROSS` cap is not re-applied, so their total
  exposure can exceed what the real account would allow.
- **Missed live positions.** A main_pipeline position opened after the start
  date on a cycle the shadow step missed has no arm-A leg, so it never counts
  toward arm A's sector cap.
- **Candidate order.** Cap decisions replay the live loop's processing order:
  `_execute_broker_orders` captures that order (after its entry-cap reorder)
  and publishes the candidates sorted by it, even when the execution priority
  queue (`EXECUTION_PRIORITY_QUEUE_ENABLED`) records queued names at drain
  time. So the study does not pause on the queue. A candidate the loop never
  reached keeps its recorded position at the end.
- **Signal quality is fixed.** The candidates are the ones the pipeline
  produced. The study cannot say anything about better signals.
- **Survivorship.** Legs follow live decisions, so entries are not
  survivorship-biased, but names that leave the universe become `row_lost` and
  are counted and shown.
- **Pre-study holdings.** Holdings that existed before 2026-11-25 seed every
  arm's sector counts, which can make early sessions look more constrained
  than a steady state would.
- **Regime mix.** One regime may dominate the 60 sessions, so a regime level
  that wins here may not win in another regime. D's and E's results are
  conditional on how often p was low.

## Amendments

Dated and append-only.

- **2026-11-24, before the start (no leg had opened).** After the statistics
  and wiring review of the registration:
  - Arms re-registered against the deployed live control (daily and run-up
    caps off): A–G as in the table, 6 treatment arms, Holm over 6.
  - Legs are market-adjusted by SPY over their own holding window (beta 1),
    because overlapping holds made neighbouring week clusters dependent.
  - Only observed sessions (the study ran unpaused) count, for D, the read
    point, the clusters and the agreement; the earlier "any decision-log row"
    evidence of a session is dropped.
  - The study-wide "40 divergent sessions" requirement is replaced by a
    per-arm 8 divergent weeks (`min_divergent_weeks`); the read point is 60
    observed sessions or the hard stop; NOT_MEASURED replaces UNDERPOWERED
    and also covers an arm whose smallest attainable p is above its Holm
    threshold.
  - Exact sign-flip p-values up to 16 non-zero week clusters.
  - The lower bound is labelled a display number; the recommended arm is the
    smallest Holm-adjusted p, then the larger mean D.
  - Agreement needs 30 live taken entries in observed sessions
    (`min_agreement_entries`) and cannot pend past the hard stop.
  - A row_lost share above 0.10 (arm or control) blocks ADOPT
    (`max_row_lost_share`).
  - Stated plainly: D and E are scalar multiples of A, and what that means
    for their test and the drawdown guard; arm F's veto is the block-mode
    regime veto.
