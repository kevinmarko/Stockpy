# S3: entry caps and regime levels

Status: registered 2026-11-24, amended on 2026-11-24, 2026-11-25 and 2026-12-01 (see Amendments; amendment 9
moves the Stage 2 sleeves to the paper-sleeves ledger from 2026-12-07). **Re-based
on 2026-11-25 (amendment 8, operator: no caps):** the study restarts inside ET session 2026-11-25 at
the re-base instant (`RuleStudy.rebased_at`, `execution/rule_arm_voids.py::S3_REBASE_CUTOFF_UTC`)
with the arms below (arm H, the earnings blackout, was added at the same
pre-registration, before the instant). Legs, sleeve entries, run markers, capacity rows and live decisions from before
that instant belong to the earlier arms and are not part of either read.
Template and rules: [README.md](README.md). Implementation plan:
`.claude/s3_entry_rule_arms_implementation_plan.md`.

## Question

Are main_pipeline's entry rules, as deployed, the right ones? Since
2026-11-25 (amendment 8) the live paper control runs with **no entry caps**:
the daily-entry cap, the per-sector cap and the 20-day run-up cap are all off,
the regime size-down floor is 0.25, and the regime vetoes are skipped on
paper. In particular:

- Would it do better with any one of those caps put back (sector cap 2,
  run-up cap 0.10, daily cap 3), or with the 5-day earnings blackout put back
  (arm H, added at pre-registration before the re-base instant)?
- What regime handling works best: the 0.25 size-down floor, 0.5, no regime
  sizing, or the block-mode regime vetoes?

**The rule (operator, 2026-11-25).** In every arm, shadow and sleeve, the only
thing that may stop a buy is the one rule that arm tests. The shared exits
(signal exits, the 2.5×ATR stop), the global kill switch, the risk-gate
checks that protect the account itself, and a buy that cannot be priced (a
stale or unusable quote, including the extended-hours `ext_*` quote reasons
and the vendor-outage block) apply to every arm alike; no other cap stops an
entry. The earnings blackout and the 5-day stop re-entry cooldown were removed
too (operator, 2026-11-25: defaults `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS` and
`PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS` are now 0), so live and arms A–G
never skip a buy for an upcoming earnings date, and no arm skips one for a
recent stop-out. Arm H tests putting the 5-day earnings blackout back (its one
rule; operator: "we need to do a study for that and see if it does anything").
The ATR stop exit itself stays as a shared exit.

## Evidence source

The rule-study shadow ledger: table `rule_shadow_legs`, written by
`execution/rule_shadow.py` from `RuleShadowStep`, with the arms' entry
decisions made from the entry-decision log's BUY candidates. No paper capital
is used. Nothing reaches the paper account, the paper track record, Kelly or the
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

| Arm | Daily cap | Sector cap | Run-up cap | Regime floor | Regime veto | Earnings blackout | The one difference |
|-----|-----------|------------|------------|--------------|-------------|-------------------|--------------------|
| A | off | off | off | 0.25 | no | off | control: the live rules, no caps |
| B | off | 2 | off | 0.25 | no | off | sector cap 2 back on |
| C | off | off | 0.10 | 0.25 | no | off | run-up cap 0.10 back on |
| D | off | off | off | 0.50 | no | off | regime floor 0.50 |
| E | off | off | off | 1.00 | no | off | no regime sizing (multiplier 1.0) |
| F | off | off | off | 0.25 | yes | off | block-mode regime vetoes applied |
| G | 3 | off | off | 0.25 | no | off | daily cap 3 back on |
| H | off | off | off | 0.25 | no | 5 days | earnings blackout 5 days back on |

(Arms as of amendment 8. The arms before it, 2026-11-24 to the re-base, had
arm A = sector cap 2 and every other arm built on that; see Amendments. Arm H
was added with amendment 8, before the re-base instant, so no data from after
the instant existed when it was registered.)
No arm tests two things at once: each treatment arm differs from A in exactly
one profile field (`tests/test_rule_studies.py::test_s3_registered_values`
compares every `EntryArmProfile` field).

Live setting each column maps to (arm A's value, which the live setting must
equal or the study pauses):

- Daily cap: `PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY` (0 = off; the field default since 2026-11-25).
- Sector cap: `PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR` (0 = off; the field default since 2026-11-25).
- Run-up cap: `PAPER_PIPELINE_MAX_RUNUP_20D` (0 = off; the field default since 2026-11-25).
- Earnings blackout: `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS` (0 = off; the field
  default since 2026-11-25). Live setting it above 0 pauses the study.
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

The shipped entry-cap defaults are arm A's (all three off, since amendment 8).
The shipped `MACRO_REGIME_GATE_ENABLED` default (on) is not the registered
baseline (off, as deployed), so a deployment without that setting pauses the
study.

**Arms D and E are scalar multiples of arm A.** The caps count entries, not
weights, so D and E take exactly A's names on every session; only the size
changes. Each leg's weight is A's weight × `r`, with
`r = max(floor, p) / max(0.25, p)` (before the `MAX_POSITION_WEIGHT` clamp).
So `D_D(d) = Σ (r − 1) × w_A × excess` over A's legs, which is
`(r − 1) × R_A(d)` when p is the same for the day's legs. For D, `r = 1`
whenever p ≥ 0.5 (no divergence), up to 2 when p ≤ 0.25. For E,
`r = 1 / max(0.25, p)`, above 1 unless p = 1. Their test is therefore:
"is A's own beta-adjusted return, while it holds the low-p entries, above
zero?" D and E therefore get nearly the same p-value: the recommendation rule
below never prefers E for being more leveraged. The metric and the drawdown
guard stay as registered for them; the consequence for the guard is stated
under the decision rule.

Rules no arm varies (kill switch, the risk-gate checks other than the regime
ones, the ATR stop exit) apply to every arm as they did live. The stop
re-entry cooldown is off (0) since 2026-11-25 (amendment 8), in live and in
every arm; setting it above 0 again would apply it to every arm alike. The
earnings blackout is off in live and in arms A–G, and arm H varies it.

While the live control settings no longer equal arm A's values, the study
opens no new legs (existing legs run to exit): pairs opened under a different
live rule would not be comparable.

## Mechanism

1. Arms decide entries from the cycle's BUY candidates in the entry-decision
   log, using the per-rule verdicts recorded there, walking them in the
   recorded order. At zero capital.
2. A leg opens at its `source_entry_price`: the paper fill price for a
   candidate live took with a recorded fill, else the recorded decision price,
   net of the paper cost model.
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
7. **Capped arms against the uncapped control (amendment 8).** Live orders its
   BUY candidates by Kelly Target only while one of its caps is on, and records
   a candidate's sector only while an entry rule is on. With the control
   uncapped, an arm that puts a daily or sector cap back walks the recorded
   candidates in the order live would use under that cap (Kelly Target
   descending, then the neutral daily hash, then the symbol), and a candidate
   with no recorded sector takes its dashboard row's sector (live's own
   `row_sector`), never UNKNOWN for a known sector.
8. **Arm H prices the earnings blackout as live would (amendment 8).** While
   live's own blackout is off, the paper loop still computes each BUY
   candidate's would-withhold verdict at H's window (5 days,
   `rule_studies.earnings_observation_days`) with live's own check
   (`paper_entry_rules.earnings_blackout_reason`: earnings 0–5 calendar days
   ahead, ET, withholds; 6+ passes) on one read of the earnings table, and
   logs it as the entry-decision log's `rule_earnings`. It never withholds a
   live buy. H's shadow legs and its sleeve read that logged verdict through
   the shared planner, second in live's order (after the stop cooldown, before
   the run-up cap). It fails closed: no fresh earnings row, or an unreadable
   earnings table, is `earnings_date_unavailable` (the live rule's own
   reason), and a verdict live could not compute ("off", "error",
   "not_evaluated", missing) is H's own `earnings_verdict_unavailable`. Both
   withhold only H's entry; no other arm is affected. No verdict is guessed.

## Primary metric

A calendar-time, beta-adjusted daily book per arm (amended 2026-11-24, second
amendment). For each completed NYSE session t:

`book_arm(t) = Σ weight × (r_leg(t) − β_leg × r_SPY(t))` over the arm's legs
open on t, and `D_arm(t) = book_arm(t) − book_A(t)`.

- **Which legs.** The legs each arm entered on the FIRST 60 observed sessions
  (fixed n; at the hard stop with fewer, all of them). Later sessions never
  enter or move the read.
- **Daily returns from stored bars.** `r_leg(t)` comes from the symbol's stored
  daily closes (`HistoricalStore.read_stored_bars`; no fetch, no new data
  source): the entry session runs from the leg's entry price to that
  session's close, each later session close to close, and the exit session
  from the previous close to the exit price. The round-trip cost of the paper
  cost model is booked on the exit session. `r_SPY(t)` is SPY's stored
  close-to-close return.
- **Open legs.** A leg still open, or one that exits on the day the report
  runs, is marked at the stored close of the last COMPLETED session before
  that day (with the exit cost the paper cost model would charge there). A
  bar dated the report's own day is never used: it may be a partial
  intraday bar.
- **Per-leg beta.** OLS of the symbol's daily returns on SPY's over at most
  120 sessions strictly before the entry session, at least 60, then Vasicek
  shrinkage toward the cross-sectional mean beta of the read's own legs (when
  at least 10 legs have a beta; else the raw beta). With too little history
  the beta is 1 and the leg is counted as `beta_fallback`. The shrinkage is
  toward the book's own mean, not toward 1: a fixed pull toward 1 biased
  every beta of a high-beta book the same way, and with market drift that
  bias showed up as a false edge for D and E (0.67 b + 0.33: D and E rejected
  10% at a nominal 5% under beta 1.5 and a rally).
- **Why calendar time.** Booking a leg's whole multi-week return to its entry
  week made neighbouring weeks share the (beta − 1) × market and style moves
  of overlapping holds, and the statistics review's null simulations
  rejected far too often (family false-ADOPT rates up to 11.8%; raw per-arm
  rejection 11–26% for D and E). In calendar time each session's factor move
  lands in one week only.
- **Missing data.** A leg that cannot be measured at all (`row_lost`, no
  weight or entry price, no exit price) is dropped from BOTH books of the
  pair. A missing stored close inside a symbol's stored range drops that
  symbol's leg-days on the affected sessions from both books; a missing SPY
  return drops that session for every leg. All of this is counted and
  capped (the lost-evidence rule below), never treated as 0. A close
  missing after the symbol's (or SPY's) last stored bar keeps the read
  pending only while that last bar is at most 3 completed sessions old, so
  a symbol whose bars stopped never pends the read forever; after that the
  gap is final and counted.
- A session where an arm holds nothing has `book = 0` for that arm (no
  position, no return).
- One metric only. Per-trade mean return, the 5th-percentile trade and the
  count of extra entries are secondary and exploratory: they cannot change
  the decision. The worst-week drawdown and the lost-evidence share are
  guards in the decision rule below: they can only block an ADOPT, never
  cause one.

This captures both what an arm adds (more entries) and how it sizes them
(regime levels).

**Measured null rates.** `tests/test_rule_study_report.py::_null_rates` runs
zero-edge books through the real read in the review's design: every leg its
own symbol with daily log return β × market + style + 2% idiosyncratic
(β ~ N(mean, 0.3)), intraday entry and exit, 10–20 session holds, 60 read
sessions; B = A plus 0–3 extra legs on an entry day, D = 2× A's weight,
E = 4×, G = A without the legs beyond 3 a session. Zero edge means a zero
expected *net simple* return beyond β × SPY's: the log returns carry the
−σ²/2 compensator and the cost is 0. 400 seeded trials per scenario (seed 7;
raw = the arm's own p ≤ 0.05, over all trials; family ADOPT = any arm ADOPT):

| Scenario | Raw at 5%: B | D (= E) | G | Family ADOPT |
|---|---|---|---|---|
| 1. β 1, no drift, 25% entry sessions | 4.0% | 4.8% | 6.2% | 1.0% |
| 2. β 1.3 + drift 0.08%/session | 3.0% | 4.0% | 7.2% | 1.0% |
| 3. β 1.5 + rally 0.15%/session | 2.5% | 3.3% | 7.2% | 1.0% |
| 4. style factor 0.8%/session, 50% entry sessions | 4.8% | 6.2% | 5.0% | 1.5% |
| 5. β 1.3 + style + drift, 50% entry sessions | 4.8% | 4.3% | 5.8% | 1.3% |
| 6. β 0.6 + drift 0.15%/session, 50% entry sessions | 5.0% | 4.8% | 4.8% | 1.0% |

At 400 trials one rate has a binomial standard error of about 1.1 points. A
1,500-trial rerun (seed 13) of scenarios 1, 2 and 4 gives B 4.9 / 4.0 / 5.6%,
D 4.9 / 4.2 / 4.5%, G 5.1 / 5.3 / 5.9% and family ADOPT 1.0 / 1.0 / 2.3%: the
7.2% cells above are sampling noise. The same 400 trials with a 0.2% cost and
zero *gross* edge put G at 6.2–8.7% and B, D and E at 1.3–4.5%: with a cost,
fewer legs is a real net edge, which the test is meant to find. Without the
−σ²/2 compensator every leg earns about +0.02% a session, a real edge too, and
D and E (which add A's own book) reject at 6–7%. For comparison, the review
measured family false-ADOPT rates of 3.7–11.8% for the earlier entry-cohort
read on the same designs.

## Unit of analysis and inference

- **Unit:** one completed calendar session of the daily book, paired across
  arms.
- **Clusters:** calendar ISO weeks. A week cluster is the sum of D over that
  week's sessions: the arm's concurrent extra P&L that week.
- **Zeros:** sessions where an arm held the same legs at the same weights as
  A give D = 0, so the test makes no normality assumption.
- **Test:** one-sided week-clustered sign-flip p-value of mean D ≤ 0, on the
  raw week sums. With at most 16 non-zero week clusters the p-value is exact:
  all 2^k sign patterns of the k non-zero week sums are enumerated (zero weeks
  cannot change the total). Above 16 it is a seeded Monte Carlo of 10,000
  draws.
- **Multiplicity:** Holm step-down across the 7 treatment arms (B–H; H added
  with amendment 8) at a
  family-wise one-sided α = 0.05. An arm with no p-value stays in the family.
  Arms are ranked by p, ties by arm letter (one ranking for the adjusted p
  and the thresholds); tied arms all get the stricter threshold.
- **The lower bound shown is not the test.** The report prints a centred,
  unadjusted 95% wild-bootstrap lower bound next to each arm, labelled
  "unadjusted display bound, not the test". It plays no part in any verdict
  or in choosing the recommended arm.

## Minimum n and power

**Read point: 60 observed ET sessions from the re-base on 2026-11-25
(amendment 8), or the hard stop.**
Sessions the study did not observe (paused, daemon down, shadow step failed)
are reported separately; no leg is entered on them, so they are not in the
read point and add no legs to the book. The read uses the legs of the first
60 observed sessions only.

**Per-arm requirement: 8 divergent ISO weeks** (`min_divergent_weeks`). A
session is divergent for an arm when the arm's set of (symbol, weight) entries
differs from A's; a week is divergent for an arm when any of its observed
sessions is. For D and E a weight-only difference is the divergence, by
design. An arm with fewer than 8 divergent weeks is **NOT_MEASURED**.

Why per arm and not study-wide: main_pipeline entered on about 10% of
sessions, so the earlier requirement of 40 divergent sessions in 26 weeks was
out of reach, and a study-wide count never guaranteed that any one arm was
measured.

**The smallest attainable p.** With exact enumeration over k non-zero
calendar-week clusters, the smallest p the test can return is 2^-k (every week positive).
Holm's first step is 0.05/7 ≈ 0.0071 (it was 0.05/6 ≈ 0.0083 before arm H),
so an arm at that step needs at least 8 non-zero weeks, all positive
(2^-8 ≈ 0.0039; 2^-7 ≈ 0.0078 is no longer enough); its last step, 0.05,
needs at least 5. An arm whose smallest attainable p is above its own Holm
threshold (α / (7 − r) at its rank r in the step-down order) cannot be rejected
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
- With about 12 week clusters and Holm over 7 arms, only a large and
  consistent edge is detectable. A small edge comes back KEEP, which means
  "not shown", not "no effect". An arm that diverges in bursts or rarely
  (C, and G while the daily cap seldom binds) will likely be NOT_MEASURED.
  Since amendment 8, B diverges only on sessions where a sector already holds
  two names, so it is in the same position as C and G. H diverges only on
  sessions where a candidate has earnings within 5 days (or no fresh earnings
  row); with roughly one quarterly report per name, that is a minority of
  candidates, so H is likely bursty too and may well be NOT_MEASURED. A
  KEEP or NOT_MEASURED for H says "not shown", not "the blackout is useless".
- Adding H costs every arm some power: the first Holm step falls from 0.0083
  to 0.0071 and needs 8 all-positive non-zero weeks instead of 7.
- **An observational read comes free.** Because live logs `rule_earnings` for
  every BUY candidate, the entry-decision log alone also shows how often the
  blackout would have withheld and how the withheld names did after
  (`scripts/entry_decision_report.py`). That is an observational read, not the
  test: it is unpaired and is never the verdict.
- A pre-read replay of the log on stored data may estimate the variance before
  the read. It is never the verdict.

## One fixed-horizon read

- **Read point:** the first report run after 60 observed ET sessions from
  the re-base (2026-11-25, amendment 8). The read then uses the legs of exactly
  those 60 sessions. 2026-11-25 counts as an observed session only if a study
  run completed after the re-base instant.
- **Hard stop:** 26 weeks after the start date, 2027-05-26 (amendment 8; was
  2027-05-25). If that comes first, read what exists; each arm is still judged
  against its own divergent-week and smallest-p requirements.
- **Before the read point**, `scripts/rule_study_report.py` prints progress
  only: observed and unobserved sessions, divergent sessions and weeks per
  arm, legs per arm, open/closed/`row_lost` counts, weeks elapsed and arm A's
  agreement. It prints no D, no mean, no lower bound and no verdict.
- **The read is frozen.** The first report run at or after the read point
  that can freeze writes `OUTPUT_DIR/rule_studies/s3_entry_rules_read.json`;
  every later run prints that file, so legs that keep closing cannot move the
  verdict.
- **Nothing is shown before it is frozen.** While the read is pending, or the
  freeze could not be written, the report (text and JSON) shows no D, no
  p-value, no Holm p, no mean and no verdict: only why it is pending.
- **The read never freezes on unreadable or unavailable data.** An unreadable
  file is reported as an error and never overwritten. The read stays pending
  while the observed sessions are unavailable (the store cannot list them), the
  stored closes (SPY's or a leg symbol's) are unavailable or not yet stored
  (within the 3-session grace above), the live entry decisions are unreadable
  (including a transient "unable to open database file": only a confirmed
  absent DB file or a missing table counts as an empty log), or the agreement
  is unavailable before the hard stop (see Shadow validity for the one
  exception at the hard stop).

## Decision rule

For each treatment arm X, in this order:

1. Agreement below 0.90: SHADOW_INVALID (every arm).
2. Fewer than 8 divergent weeks, no non-zero week cluster, or a smallest
   attainable p above its Holm threshold: NOT_MEASURED.
3. ADOPT only if all hold:
   - Holm's step-down rejects the null for X: X's market-adjusted daily
     difference from A is shown to be positive at the family-wise one-sided
     0.05 level.
   - The drawdown rule holds: X's worst calendar week of summed D is no worse
     than 1.5× arm A's worst calendar week of its own book. With
     `loss_D = max(0, −(worst weekly ΣD))` and `loss_A = max(0, −(worst
     weekly Σbook_A))`, the rule holds when `loss_D ≤ 1.5 × loss_A`. When arm
     A has no losing week (`loss_A = 0`), any negative week of D blocks
     ADOPT. If it cannot be measured, there is no ADOPT.
   - Lost evidence is at most 0.10 (`max_row_lost_share`), on the DIVERGENT
     legs only: X's legs A does not hold at the same weight, and A's legs X
     does not hold at the same weight. A divergent leg has lost evidence when
     it is `row_lost` or otherwise unmeasured, or any of its leg-days was
     dropped (a missing leg close or SPY return). The higher of X's and A's
     shares counts. Above it, X is KEEP with that reason, so an arm cannot
     lose the legs that carry its difference silently.
4. Otherwise KEEP: the live value stays.

The drawdown guard for D and E: with a constant ratio r,
`loss_D = (r − 1) × loss_A`, so the guard holds when r ≤ 2.5. For D, r ≤ 2,
so the guard never binds. For E, r = 1 / max(0.25, p) is above 2.5 when the
HMM risk-on probability p is below 0.4: in a worst week with p below 0.4, E
cannot be ADOPT, whatever its p-value.

**Recommended arm.** If several arms are ADOPT, the recommended arm is the one
with the smallest Holm-adjusted p, then the SMALLER |mean D| (the change
closer to the control), then the arm letter. The display lower bound is never
used. A sizing-only arm (one that differs from A only in the regime floor)
may be recommended only if every sizing-only arm with a floor nearer A's is
also ADOPT: E (no regime sizing) needs D (floor 0.50). D and E test nearly the
same thing (A's own excess on low-p sessions, scaled), so they get nearly the
same p, and "the larger mean D" would always have picked E, the most
leveraged arm. Each ADOPT arm is reported; the adoption step applies only the
recommended one (see "What happens on ADOPT").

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
  simulation of arms B–H, and it ignores weights; the arm-A golden test in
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

- **Beta adjustment is approximate.** One beta per leg, from at most 120
  sessions before entry, shrunk toward the book's mean; a beta that moves
  during the hold, or a style or sector move SPY does not carry, stays in the
  book (calendar-time clustering keeps such moves inside the week they
  happen, which is what makes the test valid under them, but they still add
  noise).
- **Entry and exit sessions are partial.** A leg enters and exits intraday,
  but SPY's return on those sessions is the full close-to-close session, so
  the part of the entry and exit sessions' market move before entry (or
  after exit) is subtracted though the leg did not hold it. Under a positive
  drift this biases D slightly against arms with more entries; it is
  symmetric in noise.
- **A constant-weight book.** Each leg's weight is applied to every daily
  return of its hold (a daily-rebalanced book), so the sum of a leg's daily
  contributions is not exactly its compounded round-trip return.
- **Prices: adjusted bars, raw quotes.** SPY's and the legs' stored bars are
  dividend-adjusted (`FMP_BARS_ADJUSTMENT`), so the closes the book marks
  with are on one convention, and the earlier mismatch between a raw leg
  price and an adjusted SPY window is gone for the sessions in between. What
  remains: a leg's entry and exit prices are raw quotes (the decision or fill
  price and the exit price), so the entry-session and exit-session returns
  compare a raw quote with an adjusted close: where the stored adjusted close
  and the raw price differ by a dividend adjustment, that difference lands in
  those two sessions.
- **Calendar.** Sessions come from the NYSE holiday calendar (`holidays`
  package); without it every weekday counts, and a holiday then shows as a
  missing close (dropped and counted).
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
- **Pre-study holdings.** Holdings that existed before the re-base (2026-11-25)
  seed the sector counts of the one arm with a sector cap (B), which can make
  its early sessions look more constrained than a steady state would.
- **Regime mix.** One regime may dominate the 60 sessions, so a regime level
  that wins here may not win in another regime. D's and E's results are
  conditional on how often p was low.

## Paper sleeves (Stage 2)

This is **not** a change to the pre-registered test. The arms, the metric, the
sample, the decision rule and the verdicts above are unchanged. Stage 2 adds a
second view of the same arms with real paper fills, read separately.

The arms that change an entry rule (A, B, C, F, G, H; amendment 8: B sector cap 2, C run-up cap,
F regime veto, G daily cap, H earnings blackout) also trade as paper sleeves
in the FMP paper account (`rulearm/s3_entry_rules/<arm>`, `experiment_arm`
`s3_entry_rules:<arm>`; `execution/rule_arm_sleeves.py`). They use the same
entry candidates, the same planner and the same exits (signal exits, 2.5×ATR
stop) as the shadow legs.

- **D and E get no sleeve.** They differ from A only in the regime size floor;
  at a fixed size scale their sleeves would buy A's names at other sizes and
  add cost without a different decision. The shadow read covers them.
- **Why an arm-A sleeve exists.** Live main_pipeline sizes off the whole
  account, so only a sleeve is comparable with a sleeve. Arm A's sleeve counts
  main_pipeline's whole book toward its caps, so it takes what live takes.
  Every other sleeve counts the part of that book the study does not already
  represent, the shadow's rule: names main_pipeline entered before the start,
  plus later live entries with neither a sleeve-A position or buy today nor
  a shadow control-arm leg open at the start of the cycle whose decision that
  sleeve evaluated (amendment 6). A live
  entry the study represents is never counted again in another arm: that arm
  holds its own copy or refused it under its own rule. Unknown inputs (the
  shadow ledger or sleeve A unreadable) open nothing in a capped arm.
- **Sizing.** qty = 0.25 × arm weight × `RULE_ARM_SLEEVE_CASH` ($45,000 since amendment 8; $5,000 before; $50,000 for part of 2026-11-25) / live quote, the same base in
  every sleeve; a sleeve's own equity caps its gross. Buys keep 10% of account
  cash for main_pipeline, and all sleeves stay within 30% of equity. (From the
  paper-sleeves switch, amendment 9: entries are on the paper-sleeves ledger, with
  no main_pipeline and no 10% reserve; the 30% is of that ledger's equity, legacy
  gross on main included.)
  With H there are six sleeves: 6 × $45,000 = $270,000, about 10% under
  `RULE_ARM_MAX_ACCOUNT_FRACTION` (0.30) of the account (about $298.4k at the
  ~$994.6k book of 2026-11-25). At $50,000 the six sleeves ($300k) had no
  headroom, so `gross_cap` skips would have hit the arms unevenly; the default
  was lowered (`RULE_ARM_SLEEVE_CASH` 50,000 → 45,000, a default change). The
  backstop still binds if the sleeves gain about 10% in aggregate; buys it
  stops are counted `gross_cap` capacity skips (never hidden, and part of the
  sleeve read's capacity check). The fraction was not raised. Each sleeve buy
  records the cash it was sized on, so the read weights legs entered at $50,000
  or $45,000 by their own base.
- **Capacity and coverage.** Every cycle that evaluated a sleeve's entries logs
  a `cycle_ran` row (with the entries the planner wanted) and any entries
  skipped for cash, the reserve or the gross cap
  (`OUTPUT_DIR/rule_arm_sleeves/capacity_skips.jsonl`). An arm is
  capacity-bound when capacity skips exceed 10% of its attempted entries over
  the read sessions, for the arm or for A; runner coverage is short when more
  than 10% of the read sessions have no `cycle_ran` row for the arm or A.
- **The sleeve read** (`execution/rule_study_read.py::build_sleeve_read`) uses
  the shadow's method on the sleeve's real fills: the same read sessions, the
  same calendar-time beta-adjusted book (book weight = entry notional /
  `RULE_ARM_SLEEVE_CASH`; open positions pay their entry fees and the model's exit cost at the
  entry's market cap, and one whose entry fees are unknown gets the model's
  entry + exit estimate, counted as `legs_entry_fees_estimated`; the beta prior is the shadow legs', so shared legs get
  the shadow's beta). Once the shadow read is frozen the sleeve book is pinned
  to its date, read window and calendar window. Per treatment arm it reports
  `sleeve_d` vs A with its week-cluster SE and `sleeve_contradicts`: True only
  when the sleeve is on the other side of zero from the shadow's mean D by more
  than 0.5 SE (amendment 6; was 1 SE). A sleeve leg is divergent only when the
  other side has no leg on the same symbol and entry session (fill noise in
  the weights is not divergence), and the 4-week minimum counts only weeks
  where the divergent legs' own D is non-zero. Legs that can never be measured
  (a short, missing exit data, a session outside the calendar) are dropped
  from both books, as in the shadow; a trade without an entry time, when the
  other side holds its symbol, drops every leg of that symbol from the pair,
  and counts as lost. **Dropped evidence leans
  toward the control:** the dropped legs' realized P&L, market-adjusted with
  the leg's book beta (a closed leg that lost leg-days to missing bars adds
  what the book did not keep; an open leg that lost its bars is marked at its
  last stored close; a halted or delisted name the broker cannot sell, with no
  close after entry or none in the last 3 sessions before the pin, keeps the
  leg-days the book saw up to its last close and adds nothing after them: it
  is unaccounted lost evidence, amendment 7), is added back
  to give `sleeve_d_with_dropped`. A key both sides hold is added back only
  when both sides are realized. `sleeve_contradicts` is True when either the
  book or the book with the dropped legs contradicts (`contradicts_fired`);
  the with-dropped comparison uses the book's SE, so it leans toward the
  control by design. Lost evidence can only turn a False into None, never a
  True.
  It is None (never a veto) when the arm or A is capacity-bound, coverage is
  short, the sleeve diverged in fewer than 4 weeks, the SE is degenerate,
  more than 10% of both sides' pooled divergent legs (by count or by entry
  notional, and at least 2 legs) were lost with no realized P&L the add-back
  could use (open legs with no usable close, legs without data), or the arm
  did not run (D, E).
  Entries voided by a registered rule (`execution/rule_arm_voids.py`: the
  listed amendment-6 entries, and every entry before the amendment-8 re-base)
  are not sleeve-read legs at all.
- **It is frozen on its own**, in `OUTPUT_DIR/rule_studies/s3_entry_rules_sleeve_read.json`,
  once the shadow read is frozen and nothing is pending, write-once (a
  concurrent run loads the first file). It never changes a shadow verdict and
  the shadow's frozen file never contains it. Before the shadow freeze the
  report shows it as progress only, with no shadow sign.
- **Measured rates** at 0.5 SE (seeded simulations through the real books,
  400 trials each; the read is None in 0–8% of trials):
  - True edge, vetoed: 0% with clean fills, 5.0% with 20% of trades missed
    and 0.5% fill noise, 3.7% with path-dependent misses, 0% with 4% of legs
    unmeasurable or untimed.
  - Zero edge, contradicted: 0% clean, 12.0% with misses and fill noise, 4.5%
    with path-dependent misses, 2.0% with 4% bad legs. These are not costs: an
    ADOPT at zero edge is a false adoption and a veto only keeps the control.
  - A shadow overstating the edge by 4% while the sleeve's true D is zero:
    vetoed 35% of the time (24% at 1 SE); 10.6% conditional on an ADOPT-like
    shadow (week-cluster z ≥ 2), where 0.5 SE caught about twice as many bad
    adoptions as 1 SE and vetoed a true edge in about 1% of trials.
  - One delisting-style −50% loser among the arm's own legs: vetoed in 61% of
    true-edge trials, through the add-back. The shadow book drops that loss
    too, so the arm really did worse than its edge gained; keeping the
    control is the intended outcome.
  - One halted arm-only position the broker cannot sell (no close in the last
    3 sessions): left out of both sides (amendment 7), it changes the read
    about as much as no halt at all: vetoed in 0% of true-edge trials, 2.0%
    at zero edge, 40% with a 4%-overstating shadow (no halt: 0%, 1.3%, 38%).
    Under the earlier worst-case rule (a total loss of its weight) it vetoed
    about 99% of true-edge trials.
  The rates depend on the number of divergent sleeve legs, not on the
  session count: in a 60-session simulation at the real weights (0.001–0.01)
  with about 10 divergent legs they match the 20-session figures, and with
  about 50 the true-edge veto falls to 0.7% (7.8% with a delisting), Fable
  review wave 2. The veto is a backstop against a sleeve clearly going the other
  way, not a second test.
- **Stage 3 vetoes on `sleeve_contradicts` True**, read from the frozen
  sleeve file. **Amended 2026-11-25 (backlog F2, operator-directed via the
  improvement wave):** None ("the sleeve could not decide") no longer lets
  auto-adoption go ahead. It is `refused: sleeve_undecided` and the operator
  decides by hand. A sizing-only arm (D, E, confirmed against the registry)
  still has no sleeve check. The sleeve read, the arms, the metric and the
  planned n are unchanged; only what the automated writer does with a None
  changed (`docs/known_issues/rule_study_adoption_sleeve_undecided_2026_11.md`).
- **Other disclosed differences.** Sleeve fills carry real slippage and costs; a
  sleeve holds on a missing row (reported `row_lost` after 3 sessions, never
  sold on it).

## Adoption (Stage 3)

When the frozen read recommends an arm, the paper pipeline adopts it
automatically (plan `.claude/rule_study_promotion_implementation_plan.md`).

- **What runs.** `scripts/rule_study_promotion.py`, on the daily
  rule-evidence timer right after the report (`execution/rule_study_promotion.py`).
  It reads only the frozen read; a pending or progress report never acts.
- **Which change.** Only the read's `recommended_arm`, and only when its
  verdict is ADOPT. No fallback to another arm: one change per study read. The
  change is derived from the registry (the arm's one difference from the
  control) and written as that arm's registered value.
- **Where it is written.** The runtime-flags store, through
  `runtime_flags_writer.write_override` (validated, atomic, audited); the daemon
  picks it up on its next wake. Only six paper-only keys can ever be written
  (`PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY`, `..._MAX_POSITIONS_PER_SECTOR`,
  `..._MAX_RUNUP_20D`, `..._ATR_STOP_MULTIPLE`, `..._REGIME_MIN_SIZE_MULTIPLIER`,
  `..._REGIME_VETO_ENABLED`); never `PAPER_TRADING`, `ADVISORY_ONLY`, a
  Robinhood, queue-mode, notional-cap or credential key.
  *(Note, 2026-11-29: the allowlist is now seven keys; S6 added `PAPER_PIPELINE_FLAT_PROBE_SIZING` in kevinmarko/Stockpy#1548. The registered text above is left as written.)*
- **When it refuses or waits.** The live value no longer equals the control
  arm's (`live_changed`), the rest of an entry study's control baseline has
  changed since (`baseline_changed`), the key is pinned by a shell export
  (`env_pinned`), or the key is a control setting of another study that is
  still collecting or whose own adoption is still pending (`deferred`, retried
  daily; an alert when it starts, then every 5 runs or 7 days while it lasts).
- **Expiry.** A frozen ADOPT read is applied only within 30 ET sessions of its
  `today_et`. After that it is `expired` (one alert) and never applied
  automatically: the evidence is too old to act on unattended, so decide by
  hand. A read with no usable date is refused.
- **Audit, alert, rollback.** Each decision is a row in `rule_study_promotions`
  with the value before and after and the frozen file's SHA-256; an applied or
  refused change sends a push alert. `python scripts/rule_study_promotion.py
  --status` lists them; `--rollback <id>` restores the previous value (refused
  if someone changed it since). `RULE_STUDY_AUTO_ADOPT_ENABLED=false` makes it
  report only.
- **It changes no verdict.** Adoption reads the decision rule above; it adds no
  test and no peek. After an adoption the study pauses (live ≠ arm A); a new
  study, pre-registered in its own document, starts from the adopted value.
- **What an automatic change means.** No typed confirmation; it takes effect
  at the daemon's next wake and applies to every later main_pipeline paper
  trade; those trades feed the production Kelly ledger and the paper track-record count.
  Positions opened or closed under it stay after a rollback, and a rollback
  does not re-arm the study. Live may still differ from the shadow where the
  shadow had no constraint (cash, the probe and portfolio gross caps, the risk
  gate's heat check). Adoptions are one factor at a time: a combination with
  another study's adopted rule was never measured (the alert says so).
- **The sleeve veto.** An S3 adoption also needs the frozen paper-sleeve read
  (above). It waits until that read is frozen, and it is refused only when the
  arm's `sleeve_contradicts` is True. None (D, E, capacity-bound, too little
  evidence) is not a veto.
- **What each arm writes (amendment 8).** B writes
  `PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR=2`, C `PAPER_PIPELINE_MAX_RUNUP_20D=0.10`,
  G `PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=3`: each puts one cap back on
  main_pipeline's paper entries.
- **H is report-only.** `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS` is not one of
  the six keys and is not added to them. If the frozen read recommends H, the
  promotion records nothing and writes nothing: every run reports
  `manual_adoption` (`derive_change` returns `manual_adoption_only`), and
  turning the blackout back on is the operator's manual call. Because there is
  no fallback to another arm, a read that recommends H adopts nothing
  automatically.
  *(Note, 2026-11-29: the allowlist is now seven keys; S6 added `PAPER_PIPELINE_FLAT_PROBE_SIZING` in kevinmarko/Stockpy#1548. H is still not among them.)*
- **Regime arms are paper-only.** D and E write
  `PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER` (0.50 / 1.00), which re-sizes only
  main_pipeline's paper BUYs by the same rescale the arms used (then scaled
  down together if they would pass `MAX_PORTFOLIO_GROSS`); the shared
  `HMM_BEAR_MIN_SIZE_MULTIPLIER` (advisory path, Robinhood queue) is never
  written. F writes `PAPER_PIPELINE_REGIME_VETO_ENABLED=true`, which withholds
  every paper BUY the regime vetoes would (macro kill switch, HMM risk-off above
  the threshold, no HMM reading): the rule F measured.
- **D and E carry more risk and less checking.** They have no sleeve, so no
  sleeve veto; and they size bear-regime buys up (2–4× at a 0.25 shared floor),
  adding market exposure the beta-adjusted test removed. Their ADOPT rests on
  the shadow read alone (E only when D is also ADOPT).
- **When the gross cap binds, D/E change little.** The re-sized BUYs are scaled
  back to `MAX_PORTFOLIO_GROSS` together; when the engine's gross cap already
  binds, an adopted D or E sizes about like the control. The shadow has no gross
  cap.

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
- **2026-11-24, second amendment, before the start (no leg had opened).**
  After the second statistics and wiring review (its null simulations showed
  the entry-cohort read over-rejecting under beta ≠ 1, style factors and
  drift):
  - The metric is a calendar-time daily book per arm: each open leg's daily
    return from stored bars minus its beta × SPY's daily return, D = book_X −
    book_A, clustered by calendar ISO week. Per-leg beta from 120 sessions
    before entry (at least 60), Vasicek-shrunk toward the read's mean beta;
    fallback 1, counted.
  - Closes are accepted only for sessions before the report's day; open legs
    are marked at the last completed session's stored close; a close missing
    after a symbol's last stored bar pends only for 3 completed sessions.
  - Fixed n: the read uses the legs of the first 60 observed sessions. While
    the read is pending or not frozen, no D, p or verdict is shown.
  - Recommended arm: smallest Holm p, then the smaller |mean D|; E only if D
    is ADOPT too.
  - The lost-evidence guard (`max_row_lost_share`, 0.10) counts row_lost,
    unmeasured and dropped leg-days, over the divergent legs only.
  - Holm's adjusted p and thresholds share one ranking; tied arms get the
    stricter threshold.
  - A transient "unable to open database file" on the entry-decision log is
    DATA UNAVAILABLE, not an empty log.
  - The null-rate claim is replaced by the measured rates above.
- **2026-11-24, amendment 3 (before the start; Stage 3 review).**
  No arm, metric, sample or decision rule changes. Two pause conditions are
  added so an adopted arm does in live what it was measured under:
  - The study also pauses while any of these live settings differs from its
    registered value (`RuleStudy.baseline_settings`): `HMM_RISK_OFF_BLOCK_THRESHOLD`
    0.8 and `MACRO_REGIME_GATE_ENABLED` false (what arm F's veto withholds),
    `MAX_POSITION_WEIGHT` 1.0 (D's and E's weight clamp). The macro gate is
    registered as deployed: the operator runs with it off, so arm F's macro
    veto is the gate-off rule (missing macro data, or a RECESSION / CREDIT
    EVENT regime), not every VIX/Sahm kill-switch reading. Corrected the same
    day, before the start: the first version registered the shipped default
    (true), which paused the study against the live deployment.
  - It also pauses while the new paper-only `PAPER_PIPELINE_REGIME_VETO_ENABLED`
    is on (arm A has no veto); arm F's veto is that switch, which applies the
    full regime veto (macro kill switch, HMM risk-off above the threshold, no
    HMM reading) in `size_down` mode.
- **2026-11-24, amendment 4: the start moves to 2026-11-24 (operator; before
  any leg opened).** No arm, metric, sample, threshold or decision rule
  changes. The operator moved the start one session earlier, at about
  14:45 ET, so the study starts in today's session instead of waiting for
  2026-11-25:
  - The read point is 60 observed ET sessions from 2026-11-24 and the hard
    stop 26 weeks after it, 2027-05-25.
  - 2026-11-24 is a partial session: only the cycles after the deploy
    (about 15:00–16:00 ET) are observed. It counts as one observed session,
    like any other session with at least one completed study run. Cycles
    earlier today ran with the study not yet started (`cycle_ran` rows with
    `before_study_start`) and opened no leg.
  - main_pipeline positions opened earlier today, before the deploy, have no
    arm-A leg. The shadow treats them as exogenous post-start holdings: they
    count toward every arm's sector cap and, for the rest of today, every
    arm's daily cap, as the code already does for a cycle the study missed.
  - Arms B and C of S2, and its start (2026-11-24), are unchanged.
- **2026-11-24, amendment 5: a stale-quote reject is per symbol (operator;
  first session, before any leg opened).** No arm, metric, sample, threshold
  or decision rule changes. On the first two observed cycles live's only
  attempted BUY, NTDOY (an OTC ADR), was rejected by the paper broker for a
  stale quote (about 993 s old, limit 900 s; every cycle of the day). The
  cycle-wide block for any `rejected:<status>` then withheld every arm-only
  entry, so no arm opened a leg (arm B would have taken five sector-capped
  names). A stale quote is one symbol's quote, not a broker or cash failure:
  - The live loop now records it as `stale_quote` (was `rejected:rejected`).
    Every arm skips that symbol as `live:stale_quote`; other candidates are
    planned as usual.
  - Two or more distinct symbols rejected for a stale quote in one cycle still
    read as a quote-feed outage and block the cycle (`live:stale_quote`).
  - Every other broker reject still blocks the cycle as before.
- **2026-11-24, amendment 6: paper-sleeve fixes (operator; Stage 2 only, after
  the first session's sleeve entries, before any sleeve read).** The shadow
  study, its arms, metric, read point and decision rule are unchanged; the
  shadow book is byte-identical. Stage 2 is a backstop outside the
  pre-registered test.
  - **Seeding.** Sleeves C, F and G (sector cap 2, like A) started from an
    empty book, so on 2026-11-24 each bought CBOE, RNR and CVX, which live,
    sleeve A and every shadow arm skipped at the sector cap. Every non-control
    sleeve now counts main_pipeline's holdings the study does not already
    represent, the shadow's rule (see "Why an arm-A sleeve exists").
  - **Voided entries.** Those 9 entries (C, F, G × CBOE, RNR, CVX, 2026-11-24)
    are registered in `execution/rule_arm_voids.py`, an outcome-blind list
    written before any of them closed. They are sold in full at the next
    cycle, whatever their P&L (close reason `voided_pre_fix_seed`), and are
    not sleeve-read legs, open or closed.
  - **Never-measurable legs** no longer turn an arm's sleeve check off for
    good. They are dropped pairwise; their realized P&L is added back and can
    only add a veto; only legs with no usable P&L count as lost evidence.
    Divergence is by (symbol, entry session), not by weight, and the 4-week
    minimum counts weeks of divergent legs only.
  - **Voided re-buys.** The void list matches only entries made before
    2026-11-24 21:00 UTC (the close); a later same-session re-buy is a normal
    leg.
  - **Unknown entry fees** on an open sleeve position are estimated by the
    cost model (#1357), not left unmeasured.
  - **Threshold** `SLEEVE_CONTRADICT_SE` 1.0 → 0.5, on the measured rates
    above, before any sleeve return was read.
- **2026-11-25, amendment 7: unpriced open sleeve legs are left out, not a
  total loss (operator; Stage 2 only, before any sleeve read).** The shadow
  study and its read are unchanged. An open sleeve position with no usable
  close (none after entry, or the last one more than 3 sessions before the
  pin: a halted or delisted name the broker cannot sell) was booked at its
  worst case, a total loss of its weight toward contradiction. One such name
  then vetoed about 99% of adoptions of a true edge, so a single stuck stock
  decided the study. Now its unknown value after the last stored close is
  left out: the loss or gain the book already saw up to that close still
  counts, nothing is assumed past it, and the leg counts as unaccounted lost
  evidence. The sleeve check is None ("re-read later"), never a veto, when
  at least 2 lost legs exceed 10% of the pooled divergent legs (count or
  notional), or when unpriced open legs alone exceed 10% of the divergent
  notional (or it is unknown), so one large unknown position, most often a
  loser, is never silently ignored. Positions with a recent close are still
  marked at it, and realized losses are still added back. Measured rates are
  under "Paper sleeves (Stage 2)".

- **2026-11-25, amendment: extended-hours sessions (operator; from the deploy
  of extended-hours paper trading PR-2).** Paper trading now also runs in the
  pre-market (04:00–09:30 ET) and after-hours (16:00–20:00 ET; 13:00–17:00 on
  NYSE half days) sessions. Every arm is evaluated in the same sessions as
  live, on the same cycle's candidates, with the same quotes: one shared
  bid/ask book per cycle (`execution/extended_quotes.py`). An entry made in
  those sessions is priced at the ask (live's fill for a taken candidate, the
  recorded ask as `decision_price` for an arm-only entry); exits and the ATR
  stop are evaluated and priced at the bid. A candidate live skipped for a
  quote reason (`ext_*`) is skipped by every arm as `live:<reason>`; two or
  more symbols with a vendor-outage reason (`ext_fetch_failed`,
  `ext_fmp_unavailable`) block the cycle as `live:ext_quote_outage`. The
  sleeves trade the same sessions. No read point, arm, metric or threshold
  changes; the session of each entry is recorded (`entry_decisions.session`,
  the entry snapshot), so the read can split pre/post/regular.
- **2026-11-25, amendment 8: the no-caps re-base (operator).** The operator's
  decision: "No caps on anything for these things. The caps are stupid. It's
  giving us less information and data." Live paper turns the sector cap off
  (the daily and run-up caps were already off), and S3 is re-based so that
  arm A, the control, is the live rules with **no entry caps**, and every other
  arm tests putting ONE thing back (the table under Arms):
  - **The rule.** In every arm, shadow and sleeve, the only thing that may stop
    a buy is the one rule that arm tests, plus the shared exits, the kill
    switch and the risk-gate checks that protect the account itself. The
    earnings blackout (`PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS`, was 5) and the
    5-day stop re-entry cooldown (`PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS`,
    was 5) are removed as well (operator, 2026-11-25): both defaults are now 0,
    so no arm or live skips a buy for an upcoming earnings date or a recent
    stop-out; the ATR stop exit stays shared. No arm
    tests two things at once, so no arm was split; the 7 arms stay.
  - **The start.** S3 restarts at the re-base instant inside ET session
    2026-11-25 (`RuleStudy.rebased_at` = `S3_REBASE_CUTOFF_UTC`, set at deploy
    to 2026-11-25 20:20 UTC, 15:20 ET: inside the regular session, before
    after-hours; moved forward from 20:45 UTC at deploy, before either instant
    was reached, so the study starts collecting sooner). The read point is 60 observed sessions from then and the hard
    stop 26 weeks after 2026-11-25, 2027-05-26. A session counts as observed
    only through a study run at or after the instant.
  - **Old legs and positions.** Everything from 2026-11-24 up to the instant
    ran under the old arm definitions (arm A had a sector cap of 2). Every S3
    paper-sleeve entry made before the instant, in any arm, is voided by an
    outcome-blind rule written before any of those outcomes was read: it is
    sold in full at the next cycle whatever its P&L (close reason
    `voided_rebase`) and is never a sleeve-read leg. The old shadow legs keep
    running to their exits but are no arm's state (holdings, daily count,
    cooldown) and never enter the shadow read; live entry decisions, run
    markers and capacity rows from before the instant are left out the same
    way. main_pipeline positions entered before the instant are pre-study
    holdings (they seed arm B's sector counts).
  - **Defaults.** The shipped defaults of the three caps, the earnings
    blackout and the stop re-entry cooldown are now 0 (off), so a fresh
    deployment's entry rules equal arm A.
  - **Sleeve size.** The paper account was topped up to about $1M, so
    `RULE_ARM_SLEEVE_CASH` goes from $5,000 to $50,000 (10×, like the other
    sleeves). No sleeve skipped a buy for capacity on 2026-11-24/25 (capacity
    log: zero skips), and the sleeves' share of the account is unchanged. The
    sleeve read restarts with the re-base, so it never mixes the two sizes.
  - **Capped arms against the uncapped control.** With live uncapped, the
    recorded candidates are in live's dashboard order, not the Kelly order live
    uses under a cap, so a capped arm (B, G) now walks them in live's capped
    order (Mechanism, item 7). A candidate recorded with no sector (live records
    it only while some entry rule is on; with the ATR stop on, as deployed, it
    does) takes its dashboard row's sector, so B never counts a known sector as
    UNKNOWN.
  - **Extended-hours sessions.** The extended-hours amendment above applies
    unchanged to the re-based arms: every arm is evaluated in pre, regular and
    post sessions with live's quotes. The re-base instant is an instant, not a
    session boundary: whichever paper session it falls in, entries, legs, run
    markers and decisions before it are the old arms', after it the new
    arms'. An ET date counts as an observed session once any study run (pre,
    regular or post) completes at or after the instant. A voided entry is sold
    in whatever session the next cycle runs: in pre/post as a LIMIT at a fresh
    bid (the extended-hours exit rule; no usable bid holds it and retries), in
    regular hours at the regular exit price.
  - The S3 shadow read and the sleeve read restart from the instant. The metric,
    the decision rule, the thresholds and Stage 3 are unchanged; B, C and G
    adopt by writing their cap value (2, 0.10, 3).
  - **Arm H, the earnings blackout (operator: "we need to do a study for that
    and see if it does anything").** Added in the same pre-registration, before
    the re-base instant, so no post-instant data existed: arm A plus a 5-day
    earnings blackout (`EntryArmProfile.earnings_blackout_days=5`; None in every
    other arm), the only field it changes. Live keeps its blackout off and logs
    each candidate's would-withhold verdict at 5 days without acting on it
    (Mechanism, item 8), so H, live and the shadow price the rule the same way;
    an unreadable earnings table withholds H's entry (fail closed). H gets a
    paper sleeve like B, C, F and G. Holm now runs over 7 treatment arms (first
    step 0.0071, 8 all-positive weeks). The read point (60 observed sessions)
    and the hard stop (2027-05-26) are unchanged. H's verdict is report-only:
    auto-adoption never writes the blackout. The study now pauses if live turns
    its blackout on (`ENTRY_CONTROL_SETTINGS`).
- **2026-11-25, thin-name stops in extended hours (operator: "fix the
  after-hours stop gap for thin names").** In the pre-market and after-hours
  sessions an exit (a stop, a signal exit, a close) may now fill against a
  spread up to `PAPER_EXT_EXIT_MAX_SPREAD_BPS` (300 bps, at the real bid;
  entries keep 75), and an ATR stop on a held name without a fill-usable bid
  is judged on a detection-only stop-check bid (same session, at most 2 h old,
  at most 500 bps wide) and sent only with a fresh fill-usable bid. This is an
  exit change: it applies identically to every arm's sleeve (A–H) and to live,
  so the arms still differ in exactly one entry rule. Entries, the arms, the
  metrics, the read point (60 observed sessions) and the hard stop are
  unchanged.
- **2026-11-25, old-quote stop exits (operator: "Allow old-quote exits").**
  In the extended sessions a triggered ATR stop with no fill-usable quote at
  submission (after one forced refresh for a stop judged on its stop-check
  bid; a failed refresh falls back the same way, so every arm and live get
  one answer per cycle) now fills against the session's standing quote
  (at most 2 h old, at most 300 bps wide, at its bid). Like the thin-name
  amendment above, this is an exit change applied identically to every arm's
  sleeve (A–H), to live and to the shadow's legs; entries, the arms, the metrics, the read point and
  the hard stop are unchanged.
- **2026-11-27, a `None` sleeve result: the stricter reading governs (docs
  only; resolves a contradiction in this file).** Three places still describe
  a `None` sleeve check as harmless: the sleeve read's own definition ("It is
  None (never a veto) when ..."), the Stage 3 "The sleeve veto" bullet ("None
  (D, E, capacity-bound, too little evidence) is not a veto"), and the
  lost-evidence text ("The sleeve check is None ('re-read later'), never a
  veto"). They describe the behavior before 2026-11-25. An earlier dated note
  (amendment of 2026-11-25, backlog F2) already says None no longer lets
  auto-adoption go ahead. Both are true in their own sense, and this note
  fixes how to read them:
  - "Never a veto" means only that a `None` is not a contradiction: the
    sleeve read does not set `sleeve_contradicts` to True, and the verdict the
    read prints is unchanged.
  - Stage 3 does not let a `None` through. A frozen sleeve read that could
    not decide for the arm is **`refused: sleeve_undecided`**. Auto-adoption
    fails closed, and the operator decides by hand or lets the ADOPT read
    expire. This is what the code does
    (`execution/rule_study_promotion.py::_sleeve_state` returns `undecided`
    for a `None`, and the check blocks adoption) and what `docs/RUNBOOK.md`
    §3.21 documents (`refused: sleeve_undecided`).
  - The one exception stays: a sizing-only arm (D, E), confirmed against the
    registry, has no sleeve check and passes (`no sleeve (sizing-only arm)`).
  - "Re-read later" is not automatic: the sleeve read is frozen once, so a
    `None` stays `None`. Where an older line says it will be re-read, it will
    not be.
  The arms, metrics, planned n, read points and the sleeve read itself are
  unchanged.
- 2026-11-27, later: **after the shadow read freezes** (operator answer 4, study automation D1
  PR 2, `.claude/study_automation_d1_implementation_plan.md`). Once
  `OUTPUT_DIR/rule_studies/s3_entry_rules_read.json` is frozen and usable, the study settles:
  - the shadow ledger opens no new S3 legs; open legs still exit (`execution/rule_shadow.py`,
    `summary["settling"]`);
  - its rule-arm paper sleeves (`rulearm/s3_entry_rules/<arm>`) open no new entries and only manage
    their open positions to exit (`execution/rule_arm_sleeves.py`, entry reason `read_frozen`);
  - its slot under `MAX_ACTIVE_STUDIES` frees for the next queued study (S4).
  Entries after the freeze were in no read: the shadow read's sessions are fixed at the freeze, and the
  sleeve read is pinned to the same window. The sleeve read and the promotion still finish afterwards
  as written above. An unreadable, stale or pending frozen file does not count as frozen. The arms,
  metrics, planned n, read points and the decision rule are unchanged.
- 2026-11-29: **the hard-stop read is cut at the hard stop (operator decision).** Operator decision
  2026-11-29: at the hard stop the cohort is the entries (S3: observed sessions) made at or before the
  hard-stop instant, 00:00 ET on the hard-stop date; later ones are excluded and disclosed
  (`post_stop_entries_excluded`), as S4/S6 (kevinmarko/Stockpy#1552). Nothing above is edited by this
  note; "at the hard stop with fewer, all of them" and "If that comes first, read what exists" are read
  as all of them / what exists *at the hard stop*.
  - The hard-stop instant is 00:00 ET on 2027-05-26 (`execution/rule_studies.py::hard_stop_instant`).
    S3 dates sessions by ET date and enters legs from 04:00 ET, so an observed session is at or before
    the instant exactly when it is dated before the hard-stop date. At the hard stop the read uses the
    first 60 of those sessions (all of them with fewer). Before this, a read still pending past the
    stop could take later sessions into its window and turn NOT_MEASURED into a measured verdict.
  - For S3, `post_stop_entries_excluded` counts observed **sessions** on or after the hard-stop date
    (`post_stop_note` says so), with `hard_stop_at`; the CLI prints a "Hard stop at …" line. `entries`,
    the divergent days and weeks, and the agreement already count the read sessions only, so they follow
    the cut. `sessions`, `unobserved_sessions` and `legs_outside_observed_sessions` stay collection
    counts over every session so far.
  - The paper-sleeve read uses the same cut (judged on its pinned book day), so its window still matches
    the frozen shadow read's; it carries the same disclosure.
  - The planned read point (60 observed sessions, all before the stop) is unchanged. Before the hard
    stop the shadow and sleeve reads are byte-identical to the uncut ones.
  - Collection is unchanged: the shadow and the rule-arm sleeves keep collecting after the hard stop
    until the shadow read freezes (the sleeves then stop new entries, as the 2026-11-27 note says);
    post-stop legs are collected but never read.

- 2026-11-30: **note only (nothing above is edited).** The operator started S4, S6 and S5 alongside S2 and S3
  (`MAX_ACTIVE_STUDIES` 2 -> 5). S3's design, arms, power math and clocks are unchanged. An S3 adoption does not
  pause or defer S4, S5 or S6 (nothing defers S3 either): a cap or veto adoption cuts those studies' entry rate and
  a regime-floor adoption shifts S6's weights mid-sample (disclosed in `s6_sizing.md`). As before, S2's and S6's adoptions
  defer while S3 is unsettled (they list its keys); S3's own adoption defers for no study.

- 2026-11-30, later: **note only (nothing above is edited; Stage 2 sleeves and the live control's
  gate, not the shadow read).** On 2026-11-30 every main_pipeline paper BUY was refused all day by
  account-level risk-gate checks because a few illiquid holdings (~0.3% of equity) had no live quote,
  so those cycles carried a cycle-wide `live:risk_gate:<check>` block (`cycle_block_reason`) and
  withheld every arm-only entry. The gate now writes such holdings down to $0 while they are long,
  measurable and at most `RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION` (0.5%) of the ledger's equity, and
  start-of-day equity is recorded under the same rule (`execution/unpriced_marks.py`,
  `docs/known_issues/unpriced_marks_froze_paper_buys_2026_11.md`). Effects: fewer cycles carry that
  cycle-wide block; the rule-arm sleeves (Stage 2) are judged against the main ledger's unpriced
  value as well as their own holdings (stricter for them). Unchanged: arms, primary metric, read
  point, decision rule, the shadow read (`execution/rule_shadow.py` places no orders and runs no gate),
  how a `risk_gate:` block is classified, and the sessions already recorded.

- 2026-12-01: **note only (FMP outage fallback for paper fills; nothing above is edited).** From the deploy of
  the `fmp-outage-yahoo-fills` change, a regular-hours paper fill whose FMP `/quote` call FAILS with an outage
  (HTTP 429, a usage-limit body, 5xx, transport error, an open FMP cooldown; never a bad key, an out-of-plan
  endpoint or a bad symbol) may be priced at Yahoo's latest 1-minute trade instead of being rejected
  (`PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED`, default on). The freshness rule is FMP's: at most
  `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` old and printed today since the 09:30 ET open. Such a fill is tagged
  `quote_source: "yahoo_fmp_unavailable"` in `paper_orders.fill_context_json` and `fill_price_source` in the
  entry/exit context; every other regular fill now carries `quote_source` too (`fmp_quote`,
  `bid_ask_fallback`, `yfinance_stale_fallback`). Extended-hours fills stay FMP-only. Shadow legs open at
  `source_entry_price` (the main entry's paper fill price), shared by every arm of the entry, so the paired
  arms are unaffected by the source. The Stage 2 rule-arm sleeves size through `get_live_quote_price` (same
  fallback, same memoised Yahoo trade for sizing and fill). Reads: the primary read includes every fill, as
  before. Every read ALSO reports a by-closed-trade read that excludes trades with any Yahoo-priced leg, plus
  a period flag for the outage window(s) on the Stage 2 sleeve reads. Gap: from 2026-11-30 ~12:27 ET (FMP
  data-usage limit) until the deploy, regular-hours paper orders were rejected ("FMP quote failed"). Rejected
  entries are a gap shared by all arms. Rejected EXITS are not arm-neutral: arms that carry stops were
  affected differently from arms that do not, so exits delayed in that window are disclosed in the read rather
  than treated as an arm effect. Yahoo's last trade and FMP's `/quote` can differ by a few bps (a small source
  effect, measurable through the tag), and a Yahoo-priced fill's cost model prices an unknown market cap at
  the mid_cap tier when the FMP profile is also unavailable (net-of-cost returns slightly lower than an
  FMP-priced fill of a large cap). Unchanged: S3's arms, metric, power math, read point, decision rule and the
  shadow read. Nothing above is edited by this note.

- **2026-12-01, amendment 9: the Stage 2 sleeves move to the paper-sleeves ledger; the 10% main-cash
  reserve is dropped there (operator, 2026-11-30, Q4/Q5; Stage 2 only, the shadow read untouched).**
  1. What changes. The operator moved the forward-test, module and rule-arm paper sleeves off the main
     paper account onto a separate ledger (`execution/paper_sleeves_ledger.py`, `paper_sleeves.db`,
     $1,000,000; plan `.claude/paper_sleeves_ledger_implementation_plan.md`). From the ET session of
     `PAPER_SLEEVES_LEDGER_SWITCH_DATE` (2026-12-07) every S3 rule-arm sleeve opens new positions on
     that ledger; positions already on main are never moved: they exit there under the same rules
     (signal sell, ATR stop, voids), and a name held on main is not bought again on the sleeves ledger.
     All arms switch at the same instant. **The switch instant is the sticky marker's
     `switched_at_utc`** (`paper_ledger_switches` in the main database, written once by the first
     sleeve cycle on or after the date, shown by `scripts/paper_sleeves_ledger.py --status`), like
     `S3_REBASE_CUTOFF_UTC` for amendment 8; the date alone may be moved, the marker may not.
  2. What now happens in Stage 2:
     - Arm A still mirrors main_pipeline's book, read from the main account (open names, BUYs today,
       the caps' live entries); only the sleeves' own state is pooled.
     - **No main-cash reserve on the sleeves ledger.** Sleeve buys kept 10% of the main account's
       cash for main_pipeline (`MAIN_PIPELINE_CASH_RESERVE_FRACTION`); on the sleeves ledger there is
       no main_pipeline to leave it for, so the reserve is 0 there (`report.main_cash_reserve_fraction`)
       and the `main_cash_reserve` capacity reason cannot occur after the switch.
     - `RULE_ARM_MAX_ACCOUNT_FRACTION` (0.30) is of the sleeves ledger's equity; the gross it caps
       includes the legacy positions still on main. Account gates (cash, start-of-day equity, unpriced
       holdings) use the sleeves ledger for entries; a legacy exit on main is a reduction and is judged
       without account context.
     - Capacity rows (`capacity_skips.jsonl`) carry `ledger` ("main" before the switch, "sleeves"
       after). The read's capacity check stays POOLED over both ledgers with the same 10% thresholds;
       per-ledger-period counts are reported next to it as context only (F5), never as a separate test.
     - **Pooled sleeve read (F4).** A sleeve's closed trades and open legs come from both ledgers, each
       row tagged with its ledger. Trade ids and snapshot ids are per ledger, so a leg's key is
       `(ledger, trade_id)` and pooled rows are ordered `(exit_ts, ledger, trade_id)` with main first on
       a tie; partial closes merge into round trips within one ledger only. Legs, entry fees and
       snapshots are read from the ledger that holds them. If the sleeves ledger cannot be read after
       the switch the sleeve read is unavailable (never a main-only undercount).
     - **Participation cap (F8).** The paper broker's per-day participation cap is per ledger, so from
       the switch a name can fill up to the cap on each ledger (legacy exits on main, entries on
       sleeves). Disclosed; it only matters for the thinnest names.
     - Client order ids on the sleeves ledger are bucketed 366 days ahead (F9), so no id collides with
       a main one.
  3. What is unchanged: the arms, the primary metric, the power math, the read point, the hard stop,
     the decision rule, the Holm steps, `SLEEVE_CONTRADICT_SE`, the voids, the sleeve-read method
     (book weight, beta prior, costs), the recorded sessions, the shadow study and its read
     (`execution/rule_shadow.py` places no orders and is not on either ledger), and Stage 3. The
     sleeves' sizing base (`RULE_ARM_SLEEVE_CASH`) is unchanged. No sleeve return was read for this
     change.
  4. Threat added: the sleeves' cash and cap environment changes mid-sample (more free cash, no
     reserve), for every arm and the control alike, at one instant.
- **2026-12-28, note (not an amendment: three input fixes in live scoring; no S3 outcome was looked at).**
  - *What changed in live scoring.* (1) A foreign company's earnings and book value per share are now in the currency
    of its price, or unavailable; before, they were in the home currency, so `graham_value` saw a US-listed
    foreign company as far too cheap (`docs/known_issues/foreign_company_per_share_currency_2026_12.md`).
    (2) `macro_regime` recognises "Consumer Defensive" as staples. (3) `multifactor` now has 60-day volatility
    for stocks with 62 to 252 days of history; before it was blank. Volatility is ranked across all names, so every
    name's low-volatility part can move a little. 6-month return is filled in for the same stocks (from 128 days),
    but only trade-quality models read it, and none is deployed.
  - *What it means here.* The candidates and their scores can shift from the deploy on. All arms choose from the same
    candidates each cycle, so the change is shared. The read discloses the deploy date.
  - *Unchanged.* The arms, baseline values, metric, read point, hard stop, decision rule, sleeve read and voids.
