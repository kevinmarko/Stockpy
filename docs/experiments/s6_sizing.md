# S6: Kelly lower-bound sizing against a flat probe weight

Status: **REGISTERED 2026-11-27 (operator sign-off; no data had been read).** Queued 2nd behind S2 and S3.
**QUEUED** (queue position 2 of 3: S4, then S6, then S5; see "Queue" below).
Template and rules: [README.md](README.md).

## Question

Does sizing each main_pipeline paper entry by the Kelly lower-bound weight
earn more dollars per entry than sizing every entry at the flat probe weight?

How main_pipeline sizes a paper BUY today: the aggregate Kelly weight is the
bootstrap 5th-percentile Kelly over allowlisted model trades entered on or
after `KELLY_SAMPLE_START_DATE`
(`sizing/kelly.py::aggregate_kelly_lower_bound`, used through
`StrategyEngine._calculate_kelly_sizing`). A BUY whose Kelly Target is 0 buys
the probe weight, `PAPER_PIPELINE_PROBE_WEIGHT` (a paper floor while
`PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY` is on). A positive Kelly Target
always wins. So the live weight is Kelly where it is positive, else the probe.

## Evidence source

The rule-study shadow ledger (`rule_shadow_legs`, `execution/rule_shadow.py`),
paired shadow legs on the same entries. No paper capital. This study **never
writes to `transactions_store` and never enters Kelly's own sample**: its
legs are shadow rows, and Kelly reads only the allowlisted model trades of
the `trades` ledger.

## Arms

| Arm | Weight on each entry | Role |
|-----|----------------------|------|
| A | the live weight as sized and logged (`effective_weight`: Kelly where positive, else the probe) | control: the live rule |
| B | the flat probe weight, `PAPER_PIPELINE_PROBE_WEIGHT`, read at the entry | flat sizing |

The one thing that differs is the weight. The entries, entry prices and exits
are identical in both arms: both legs are the same shadow leg, the entry at
main_pipeline's real fill price and the shared exit loop (signal exit, then the
live ATR stop). Each leg records its weight when it opens: arm A's from the
entry-decision log (`effective_weight`, with `kelly_target` as the raw Kelly
Target), arm B's from the live probe setting at that moment.

While `PAPER_PIPELINE_PROBE_WEIGHT` is 0 (the field default, `settings.py`),
arm B has no weight and the study opens no legs. The live deployment sets it
above 0; the sign-off note records the value in force.

## Primary metric

Sizing does not change a leg's per-share return r_i. So a return-based metric
would show no difference at all. The metric is therefore dollars.

Per entry i: **d_i = 100,000 × (w_B,i − w_A,i) × r_i**, in dollars, where w is
the weight (fraction of equity), r_i is the leg's net return after the paper
cost model, and 100,000 is a fixed reference equity (a scale, not the paper
account's equity). So d is the extra net dollar P&L, per $100k of equity, from
sizing the entry flat rather than by the live weight. Positive means the flat
probe earned more.

**What it can show.** Whether the weights the live rule gives (Kelly where
positive) are correlated with outcomes: more weight on entries that did well
and less on ones that did badly makes d negative (Kelly helps); the reverse
makes d positive. It answers "per entry, in dollars, which sizing earned more".

**What it cannot show.**

- **Risk.** A larger weight earns or loses more dollars. The metric has no risk
  adjustment, so it can reward an arm for simply taking more risk. The
  decision rule's comparability guard limits this, but does not remove it.
- **Portfolio effects.** The gross cap, cash and heat limits, compounding, and
  drawdown. A shadow leg has no capital constraint (as S2).
- **Kelly's purpose.** Kelly sizing aims at long-run growth and ruin
  avoidance. A short sample of entries cannot judge that.
- **Entries where the weights match.** If Kelly is 0 and the probe is used,
  w_A = w_B and d_i = 0. Only entries with a positive Kelly Target diverge.

Secondary, exploratory only: mean weight per arm, the divergent share, and d
per unit of total weight.

## Unit of analysis and inference

- **Unit:** one main_pipeline entry, paired across arms.
- **Cohort:** the first 100 entries by entry date after activation.
- **Zeros:** every entry with w_A = w_B has d = 0, probably most of them. No
  normality assumption.
- **Clustering and test:** the mean of d with a sign-flip (wild cluster)
  bootstrap over entry ISO weeks, 10,000 draws, seeded. One-sided (one arm),
  alpha = 0.05.

## Minimum n, with the power math

Neither the divergent share nor the weight gap is measured in the outcomes. The
weights are known before outcomes exist, so a pre-read replay over the
entry-decision log's `kelly_target` and `effective_weight` columns can estimate
both from weights alone. It reads no return and is never the verdict.

- Assume the weight gap |w_B − w_A| is about 0.01 (1% of equity) on divergent
  entries: the probe is capped at 0.05 by its setting, and a Kelly lower-bound
  weight is small at this sample size.
- Per-entry return sd about 7.9%. On a divergent entry, d has sd about
  100,000 × 0.01 × 0.079 = $79.
- Assume 30% of entries diverge (Kelly Target above 0). Then sigma_d is about
  sqrt(0.30) × 79 = $43.
- One-sided alpha = 0.05 and 80% power: n = (1.645 + 0.84)² × (sigma_d / delta)²
  = 6.18 × (43 / delta)².
  - delta = $20 per entry: n = 29.
  - delta = $10 per entry: n = 114.
- **Planned n: 100 entries, with at least 25 divergent pairs.** The minimum
  detectable effect at 100 is about $10.7 per entry per $100k.
- Pace: about 4.4 entries a week, so about 23 weeks.
- **Queued study:** this assumes collection starts at activation.

## One fixed-horizon read

- **Read point:** the first cycle after entry 100 has opened its legs, every
  leg has closed or been marked, and there are at least 25 divergent pairs.
- **Hard stop:** 26 weeks after activation. A cohort short of 100 entries or
  25 divergent pairs is UNDERPOWERED.
- **Before the read point,** `scripts/rule_study_report.py` prints progress
  only: entries, legs, divergent count, weeks. No d and no verdict.
- **The read is frozen** on first run at or after the read point, in
  `OUTPUT_DIR/rule_studies/s6_sizing_read.json`.
- No safety stop: nothing trades.

## Decision rule

Recommend the flat probe weight (arm B) only if all hold:

1. The one-sided 95% lower bound of mean d is > 0.
2. **Comparability guard:** arm B's total weight over the cohort is at most
   1.25 × arm A's. A larger B could win on dollars by risking more. If the
   guard fails, the verdict is NOT_COMPARABLE and nothing is recommended.
3. Arm B's 5th-percentile entry dollar result is no worse than A's.

Otherwise keep the live sizing (Kelly lower bound, probe floor). A one-sided
result in the other direction (flat worse than Kelly) is "keep", and no
action.

**Adoption.** Paper only. An automatic adoption may change **only a
`PAPER_PIPELINE_*` paper sizing key**, added to
`execution/rule_study_promotion.py::ALLOWED_KEYS` by the code PR, with the
audit and rollback the other six keys have. It never changes the Robinhood or
advisory sizing, `MAX_POSITION_WEIGHT`, a `DANGEROUS_KEYS` key, real money,
queue mode or credentials. The advisory path and the Robinhood queue keep
Kelly. A paper change still reaches the Kelly ledger and the paper track
record (the trade returns do not change with weight, but the entries'
dollar P&L does).

## What counts as inconclusive

- KEEP: the rule is not met.
- UNDERPOWERED: the hard stop came short of n or of 25 divergent pairs.
- NOT_COMPARABLE: the guard in rule 2 failed.
- SHADOW_INVALID: arm A's exits do not match the real closes at 90% agreement.

Each keeps the live sizing. A new study with a different flat weight is a
separate registration, never a re-read.

## Honest data gaps and threats to validity

- **The probe weight is in the registry's control.** If
  `PAPER_PIPELINE_PROBE_WEIGHT` changes during the study, arm B's weight
  changes. The study pauses on a change (like a control mismatch) and legs
  opened under another value stay with their weight, noted in the read.
- **Kelly will change too.** As main_pipeline closes trades, the Kelly lower
  bound moves, and the share of entries with a positive Kelly Target may rise
  or fall during the study. Arm A's weight is what was logged at each entry,
  so that is measured, not assumed.
- **A short sample says little about growth.** The study measures dollars per
  entry. It cannot tell whether Kelly would win over years.
- **Shadow vs real fills and exit disclosures** are as in S2.
- **Never the Kelly sample.** No trade this study opens is ever written to
  `transactions_store`.

## Queue

`execution/rule_studies.py::MAX_ACTIVE_STUDIES = 2`, and S2 and S3 are both
active, so S6 is **queued, in position 2**, and the cap is not raised. Queue
order is S4, then S6, then S5.

- S6 is second because it depends on no other study.
- S4 is first (extended-hours entries are a behavior whose value is
  unmeasured). S5 is last (its control is what S2 may change).

A queued study becomes active automatically when an active study's read
freezes (the code is a later PR). Its clocks and the power math above count
from activation.

## Dated notes

- 2026-11-27: proposed and queued. No data read. Awaiting operator sign-off;
  on sign-off, add a dated note here with the probe weight in force.
- 2026-11-27, later: the values in force on the operator's machine when this was proposed
  (read from the live settings, before any S6 data exists): `PAPER_PIPELINE_PROBE_WEIGHT` =
  0.01 and `PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY` = true. With the floor on, arm A's live
  weight is never below the probe, so A and B differ only on entries where Kelly sizes above
  0.01; the divergent-entry assumption above is about those entries. The sign-off note still
  records the values in force at activation.
- 2026-11-27: **signed off by the operator** ("Sign off all four"), before any S6 data was read. Registered as written above; nothing above is edited by this note. Collection starts when the study activates (a slot under `MAX_ACTIVE_STUDIES` frees); the activation code is a later PR.
- 2026-11-27, later: **queue mechanics** (study automation D1 PR 2,
  `.claude/study_automation_d1_implementation_plan.md`; no data read). The activation code exists:
  `execution/rule_study_queue.py`, run daily by `scripts/rule_study_queue.py` on the rule-evidence
  timer after the promotion. A slot frees when an active study's shadow read freezes. The queue goes in
  strict registered order (S4, S6, S5; operator answer 1): a head study that cannot activate holds the
  queue, and the slot stays empty. Activation writes a write-once record
  `OUTPUT_DIR/rule_studies/<study>_activation.json` with the time, the start date (the ET day after
  activation), the frozen reads in force and the control values in force; the planned n, read point and
  hard stop count from that start date. **This study stays queued until its collection code is built**
  (a later PR, D2): until then the queue reports `collection_not_built` and never activates it.
  **Operator answer 2:** this study will not pause on `PAPER_PIPELINE_ATR_STOP_MULTIPLE` and will not
  block S2's adoption of it (both arms share the live exit, so a change reaches both); D2's plan fixes
  that in a dated note here before activation, and each leg records the multiple it opened under.
