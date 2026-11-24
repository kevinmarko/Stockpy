# Paper rule-testing loop: S3 entry-rule arms, paper arm sleeves, auto-adoption of winners

Status: APPROVED by the operator 2026-11-24 (as written, auto-adoption included). Stage 1 in progress.

Operator goal (2026-11-24): a paper-trading system that tests every aspect of the rules, including
looser caps and several regime levels, actually trades the variants with paper money, and
automatically trades on whatever the tests show works. Paper only. Real money (the Robinhood queue)
stays unchanged and operator-gated.

The work comes in three stages, each its own PR:
1. **S3 shadow arms.** Zero capital: the fastest evidence, every candidate, paired.
2. **Paper arm sleeves.** The same arm profiles place real paper orders in their own sleeves, so
   the paper account trades all the variants with real fills.
3. **Auto-adoption.** A pre-registered ADOPT read automatically moves the paper pipeline to the
   winning value. Then the next study starts from that new control.

Stage 1 is detailed first; Stages 2 and 3 follow.

## Question

Are main_pipeline's entry caps and its regime handling too strict? In particular:
- Would it do better with looser caps: the daily-entry cap, the per-sector cap or the 20-day run-up cap?
- What regime sizing level works best: block, the 0.25 size-down floor, 0.5, or no regime sizing?

## Why a shadow study, not live arms

- main_pipeline made 32 trades over 4 entry days and has not entered anything since 2026-11-02.
  Real-money-style arms that split the paper account would each get a handful of trades a month.
- A shadow arm costs no capital, so it can take every BUY candidate its rules allow. It runs on the
  same candidates, prices and days as the live rules, which makes the comparison paired (lower noise).
- The infrastructure exists already:
  - The entry-decision log records every BUY candidate with each rule's verdict, the decision
    price, `regime_multiplier` and the sizing weight.
  - The S2 shadow ledger evaluates virtual legs' exits every cycle.

S3 combines the two: arms decide entries from the log, and the ledger handles exits.

## Arms

Each arm changes one dimension from arm A. "One rule per arm" keeps each difference attributable.

| Arm | Entry rules | Regime sizing |
|---|---|---|
| A (control) | live: `PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY`=3, `..._MAX_POSITIONS_PER_SECTOR`=2, `..._MAX_RUNUP_20D`=0.10, earnings blackout, stop cooldown | live: regime vetoes skipped on paper, size_down floor `HMM_BEAR_MIN_SIZE_MULTIPLIER`=0.25 |
| B | no daily cap, no sector cap | as A |
| C | no run-up cap | as A |
| D | as A | floor 0.50 |
| E | as A | no regime sizing (multiplier 1.0) |
| F | as A | regime veto applied (block: no new entry when the HMM/macro gate would veto) |

Arm A also serves as the validity check. Its simulated entries must match main_pipeline's real
taken entries on at least 90% of candidates, or every verdict is SHADOW_INVALID (the same idea as S2).

## How it works

1. **Candidate feed.**
   - `_execute_broker_orders` already builds the cycle's decision records.
   - BrokerExecutionStep puts a copy in `context_extras["entry_candidates"]`. This is in memory only;
     the store write is unchanged.
2. **Arm entry simulator** (new `execution/entry_rule_arms.py`).
   - For each arm it walks the candidates in the same order as the live loop and applies the arm's
     rule profile using the per-rule verdicts already recorded.
   - Path-dependent caps (the daily count and per-sector count) are counted from the arm's own open
     shadow legs, never from the real account.
   - The leg's weight is the candidate's recorded sizing weight × the arm's regime multiplier.
   - Legs open at the recorded decision price, net of the paper cost model. A candidate with no
     decision price opens nothing (CONSTRAINT #4).
3. **Exits.** These are the same as S2 arm A (2.5× ATR stop plus signal exits) on the cycle's dashboard
   row. A leg on a name the universe no longer holds keeps its row through the same observe-only
   retention, sharing S2's cap `RULE_STUDY_MAX_UNIVERSE_SYMBOLS` (default 25; a separate S3 cap was not needed). A leg with no row for
   3 sessions becomes `row_lost`.
4. **Storage.** Legs go in the existing `rule_shadow_legs` table. A nullable `weight` column is added
   (idempotent migration), and the table stays idempotent per (study, arm, symbol, decision).
5. **Report** (`scripts/rule_study_report.py`, entry-study branch).
   - Primary metric: the paired **daily** portfolio-return difference vs arm A (Σ weight × leg
     return per ET day), with a week-clustered sign-flip lower bound. This metric captures both what
     an arm adds (more entries) and how it sizes them (regime levels).
   - Secondary metrics: per-trade mean return and the 5th-percentile trade, plus the number of extra
     entries and their drawdown.
   - The same pre-registration discipline as S2: progress only before the read point, one frozen
     read, and a refusal to freeze on unreadable data.

## Pre-registration (`docs/experiments/s3_entry_rules.md`, written before the study starts)

- **Read point:** 60 ET trading days with at least 40 days where any arm diverged from A, or a hard
  stop at 26 weeks.
- **Decision rule per arm:** adopt only if the lower bound on the daily difference is above 0 AND
  arm's worst-week drawdown ≤ 1.5× arm A's. Otherwise keep the live value.
- **Power note.** Same-day entries are correlated, so the effective n is closer to the number of days
  than the number of trades. That is why the read point is in days.
- **Honest limits, stated in the doc:**
  - Shadow fills at the decision price plus the cost model, with no market impact.
  - The candidates are the ones the pipeline produced, so signal quality is fixed.
  - The universe is survivorship-biased.
  - With six arms, a multiple-comparison note is needed: Holm on the arms' lower bounds.

## Isolation and gates

- No orders, no paper-account rows, nothing counted toward the freeze or Kelly.
- Writes are checked with `should_persist` (synthetic or abandoned cycles write nothing) and with the
  timeout stop event from #1341. The study never raises.
- `MAX_ACTIVE_STUDIES` stays at 2: S2 and S3.

## Defaults (per the default-value policy)

- S3 ships active. This is paper-only and zero capital.
- No live tunable changes. The study only *measures* looser caps and regime levels.
- If the report recommends an arm, Stage 3 (approved 2026-11-24) applies it automatically to the
  paper-only settings; the operator can roll it back.

## Team (all three stages; one PR per stage)

- **Lead (this session):**
  - Owns `main_orchestrator.py` and `pipeline/production_steps.py` (the candidate hand-off, the
    RuleShadowStep call and retention).
  - Owns the settings and census.
  - Integrates, runs one `make local-ci` and writes the PR.
- **B1 (Opus):** `execution/entry_rule_arms.py`, the arm entry simulator. It is path-dependent cap
  logic and must reproduce the live loop exactly for arm A, so it needs a golden test against
  `_execute_broker_orders` outcomes.
- **B2 (Sonnet):**
  - The store `weight` column and migration.
  - The `RuleStudy` `kind="entry"` and arm-profile fields in `execution/rule_studies.py`.
  - The report's entry-study branch and its tests.
- **B3 (Sonnet):** `docs/experiments/s3_entry_rules.md` (the pre-registration) and the docs updates.
- Stage 2: B1 (Opus) builds the sleeve runner. Stage 3: B2 (Sonnet) builds promotion, with the lead reviewing the allowlist and the rollback.
- **Fable (read-only advisor):** reviews the study design before the study goes active, and does the
  pre-PR review of the full diff.

## Documentation step

- `docs/experiments/s3_entry_rules.md` (new) and `docs/experiments/README.md`.
- `docs/architecture/execution.md` (rule studies paragraph) and `docs/architecture/testing.md`.
- `CLAUDE.md`/`AGENTS.md` RuleShadowStep line: add "entry-rule arms".
- `docs/FEATURE_TIER_HISTORY.md` entry.
- The UI plan in session `rule-testing-ui` should list S3 next to S2. Send that session a note once
  this plan is approved.

## Verification

- Targeted tests:
  - The arm-A golden test: simulated A equals live outcomes on recorded cycles.
  - Cap path-dependence.
  - Weights.
  - Isolation: no paper-account or freeze writes.
  - Synthetic and abandon gates.
  - The report's daily-difference math and its no-freeze-on-unavailable behavior.
- `make local-ci` green before the PR.
- Live check after deploy: after one regular session, count `rule_shadow_legs` rows by arm for
  `s3_entry_rules`, and check arm A's agreement with the real taken entries.

## Stage 2: paper arm sleeves (real paper orders)

- Each S3 arm profile also runs as a paper sleeve, `rulearm/s3_entry_rules/<arm>`. The ids already
  exist from PR-B (`execution/rule_arm_ids.py`), and `experiment_arm` is wired through
  `apply_fill`.
- Runner: `execution/rule_arm_sleeves.py`, modeled on `execution/module_sleeves.py`. It uses the
  cycle's candidates and the arm's entry and regime rules. Exits use the live ATR stop and signal
  exits. Orders go through `OrderManager` and the paper broker, under the same gates as the sleeves:
  kill switch, risk gate, regular hours and stale-quote rejection.
- Budget: `RULE_ARM_SLEEVE_CASH` per arm, plus a total cap `RULE_ARM_MAX_ACCOUNT_FRACTION` so the arms
  never crowd out main_pipeline. The values are set at the checkpoint from the account's actual cash
  and the current sleeve usage.
- Isolation, through the same `is_paper_sleeve_strategy` path:
  - Arm trades never count toward the freeze.
  - They never reach `transactions_store` or Kelly.
  - They stay out of main_pipeline's risk context.
- Arm A is not duplicated, because live main_pipeline is the control.
- Why both stages: shadow gives volume and pairing. Sleeves show that real fills, cash limits and
  costs agree with the shadow. The report compares each arm's sleeve P&L with its shadow and flags
  any gap.

## Stage 3: auto-adoption (paper only)

`execution/rule_study_promotion.py` runs after the daily rule-study report (timer #1339).

- **When it acts:** only on a study's *frozen* read where every condition holds:
  - the verdict is ADOPT,
  - the shadow agreement is valid,
  - the Holm-corrected lower bound is above 0,
  - the drawdown rule is met,
  - if the arm also ran as a Stage 2 sleeve, the sleeve P&L does not contradict the shadow (same sign).
- **What it writes:** the arm's value, through `runtime_flags_writer.write_override` (validated,
  atomic, audited), to **paper-only keys** on an allowlist:
  - `PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY`, `..._MAX_POSITIONS_PER_SECTOR`, `..._MAX_RUNUP_20D`,
    `..._ATR_STOP_MULTIPLE`.
  - A new **paper-only** regime floor `PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER`. It is needed
    because `HMM_BEAR_MIN_SIZE_MULTIPLIER` also feeds `signals/regime_multiplier.py` for the advisory
    and Robinhood path, so adopting a regime level must never touch real money.
- **It never writes:** `PAPER_TRADING`, `ADVISORY_ONLY`, any `ROBINHOOD_*` key, queue mode, notional
  caps, credentials, or anything outside the allowlist.
- **Operator decision needed:** the cap and stop keys are in `DANGEROUS_KEYS`, so the settings editor
  asks for typed confirmation before changing them. By design, auto-adoption writes them without that
  confirmation. The safeguard is the pre-registered rule plus these protections:
  - one change per study read,
  - bounded values (only the registered arm values),
  - a push alert and an audit row (`rule_study_promotions` table: before, after, study, read path),
  - a one-step rollback (`scripts/rule_study_promotion.py --rollback <id>`),
  - a kill flag `RULE_STUDY_AUTO_ADOPT_ENABLED`, which ships on per the default-value policy (paper
    behavior).
- **Then:** the next study starts with the adopted value as its control arm (sequential improvement).
  The new control is pinned by the same "arm A must match the live setting" check.

## Fast answer meanwhile (no build needed)

From today, `scripts/entry_decision_report.py` already shows forward returns of the BUYs each cap and
the run-up rule skipped against the ones taken. Within 2–4 weeks this is a first read on whether the
caps throw away good trades, before S3 reaches its read point.
