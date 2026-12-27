# Experiments: pre-registered rule tests

Every test of a main_pipeline paper rule gets one study file in this folder.
The file is written and dated before anyone reads the data. This page holds
the rules and the template.

## Why we pre-register

main_pipeline has closed 32 paper trades in 8 weeks. The per-trade standard
deviation is about 7.9%. A two-sample test at 95% confidence and 80% power
needs about 40 trades per arm to see a 5-point edge, and about 110 per arm to
see a 3-point edge.

At 31 trades the run-up pattern (#1321) looked real. A 2005-2026 sweep did not
confirm it. It was noise. Acting on a sample that small is the failure mode
this process exists to stop.

## Two evidence sources

**(a) The entry-decision log.** Table `entry_decisions`, written by
`data/entry_decision_store.py`. It records every main_pipeline BUY candidate,
taken or skipped, with a reason. `scripts/fill_entry_decision_outcomes.py`
later fills the 5, 10 and 20 trading-day forward returns and the matching SPY
returns. `scripts/entry_decision_report.py` reads it.

- Best for pure entry filters (run-up cap, sector cap, daily cap, earnings
  blackout). It costs no capital.
- Caveat: forward N-day returns ignore the ATR stop and every exit rule. They
  measure the signal quality of the skipped set, not a full trade.

**(b) The rule-study shadow ledger.** Table `rule_shadow_legs`, written by
`execution/rule_shadow.py` (`RuleShadowStep`, right after
`BrokerExecutionStep`). Studies are registered in `execution/rule_studies.py`.
For every new main_pipeline paper entry, the ledger opens one virtual leg per
study arm, anchored on main_pipeline's own entry price. Each regular-hours
cycle evaluates every arm on the same dashboard row and price, and the arms
differ in one exit rule only. `scripts/rule_study_report.py` reads it.

- Best for exit rules (the ATR stop multiple, and later exit-signal variants),
  which the log cannot answer. It costs no capital, never touches the paper
  account, the paper track record or Kelly, and pairs arms exactly per entry.
- Caveat: it does not model an arm changing *which* entries happen (capital
  freed by an earlier exit, re-entry cooldowns). Those need paper-capital
  arms.
- **Deferral pairs (S4, `kind="deferral"`, 2026-11-28).** For a main_pipeline
  entry decided in the pre or post session, arm A mirrors the real extended
  fill and a row in `rule_shadow_deferrals` holds arm B until the first usable
  regular-hours cycle: B opens there at the dashboard `Price` if the row's
  `Action Signal` is still BUY, or records `deferred_cancelled` (B = 0). Both
  legs exit on the live rule. `scripts/rule_study_report.py` reads the pairs;
  an ADOPT is report-only (no setting exists to switch extended BUYs off).
- **Sizing pairs (S6, `kind="sizing"`, 2026-11-28).** Every main_pipeline
  entry gets two legs at the real fill and qty (one return) and a
  `rule_shadow_sizing` row with each arm's weight: A the logged live weight,
  B the probe as live applies it. d = 100,000 × (w_B − w_A) × r per entry.
  An ADOPT writes the paper-only `PAPER_PIPELINE_FLAT_PROBE_SIZING`.
- **Exit-rule legs (S5, `kind="exit_rules"`, 2026-11-29).** As S2, one leg
  per arm for every main_pipeline entry, but the arms differ in the exit
  rule (A the live exits, B adds a trailing stop, C a time stop), all at the
  ATR multiple in force at activation. Read as S2 (d = X − A); an ADOPT
  writes one paper-only key (D2 S5 PR 3): arm B
  `PAPER_PIPELINE_TRAILING_STOP_ENABLED=True`, arm C
  `PAPER_PIPELINE_TIME_STOP_SESSIONS=20`.

**(c) Paper-capital rule arms (used by S3).** A copy of main_pipeline with
one rule changed, trading in the paper account (from 2026-12-07 on the separate
paper-sleeves ledger, see below) under strategy id
`rulearm/<study>/<arm>`, tagged with `experiment_arm`. The ids and the
isolation from the track record and Kelly are in `execution/rule_arm_ids.py`;
the runner is `execution/rule_arm_sleeves.py` (`RuleArmSleeveStep`), which
trades S3's entry-rule arms. Use it only for entry or sizing rules where the
shadow ledger cannot answer and an arm's book genuinely differs.

**Paper sleeves trade their own ledger from 2026-12-07.** From the ET session of
`PAPER_SLEEVES_LEDGER_SWITCH_DATE` the forward-test, module (M1) and rule-arm (S3)
sleeves open new positions on the paper-sleeves ledger
(`execution/paper_sleeves_ledger.py`, $1,000,000); positions already on the main
account wind down there (the forward tests close theirs at the switch and reopen
on the sleeves ledger). The switch instant is the sticky marker's `switched_at_utc`
(`scripts/paper_sleeves_ledger.py --status`). Sleeve reads pool both ledgers, rows
tagged by ledger and ordered `(exit_ts, ledger, trade_id)`, main first on a tie; an
unreadable sleeves ledger after the switch makes the read unavailable. Dated notes:
`m1_module_sleeves.md` (2026-12-01) and `s3_entry_rules.md` amendment 9. A later
sleeve study starts on the sleeves ledger.

**Showing up in the UI needs no extra step (2026-11-27).** A study registered in `execution/rule_studies.py::RULE_STUDIES` gets its shadow arms and, for an entry study, its rule-arm sleeves listed on the Experiments screen at once (0 closed until they trade); a new signal module's sleeve appears once the module-sleeve step has planned it; any other paper strategy id appears under "Other strategies" as soon as it trades; lab arms appear from the lab ledger, one block per group. `tests/test_pilots_experiments.py` and `webapp/src/screens/Experiments.test.tsx` guard it.

## Template: fill every field before data is read

Each study file must state:

1. **Question.** One sentence.
2. **Evidence source.** Log, shadow ledger or arms.
3. **Arms or compared groups.** Name the one rule that differs.
4. **Primary metric.** One metric only.
5. **Unit of analysis and correlation.**
   - Log studies: collapse to one row per symbol per day, thin each symbol
     to non-overlapping horizon windows, and use two-way clustered
     (symbol × time-block) CR1 standard errors with a t test on
     min(G) − 1 degrees of freedom. Names skipped on the same day are
     correlated, and a name skipped day after day shares most of its
     forward window, so the effective n is far below the row count.
   - Log studies also state a missing-outcome limit (S1: at most 10%
     `no_bars` per group). Skipped names drop out of the universe more
     often, so missing outcomes are not random.
   - Shadow-ledger studies: the per-entry paired return difference between
     arms, clustered by entry week (most pairs are exactly 0, so use a
     sign-flip/wild-cluster bootstrap, not a normal test).
   - Paper-capital arm studies: the per-day paired P&L difference between arms.
6. **Minimum n, with the power math.** Show the calculation.
7. **One fixed-horizon read at the planned n.** Sequential methods only pay
   off at around 400 per arm, far above our counts, so we do not use them.
   Before the planned n there is only a safety stop (for example an arm
   drawdown limit), never an early verdict.
8. **Decision rule.** Written as "adopt if ... with p < ...".
9. **What counts as inconclusive.** And what we do then.
10. **Registered date and status.** Status is one of: registered, running,
    read, closed.

## Rules

- Register before looking. No peeking at outcomes first.
- Report scripts show progress only (counts toward the planned n) before the
  planned n is reached. They print no verdict and no group difference, and
  that includes exploratory flags and replay tools. A replay over stored
  dashboards is a separate pre-read and never stands in for a study's read.
- The Rule Tests screen's sample-size table (n, the registered planned n, progress and a
  projected date at the trailing 28-day entry rate, "unavailable" with a reason under 5 entries
  or a stalled rate) is progress only: counts and dates, no outcome
  (`shared/study_sample_eta.py`).
- One primary metric per study. Secondary metrics are exploratory and cannot
  change the decision.
- A study file is append-only after registration. Corrections are added as
  dated notes. Never edit silently.
- At most 5 shadow-ledger or arm studies run at the same time
  (`execution/rule_studies.py::MAX_ACTIVE_STUDIES`; 2 until 2026-11-30, when the
  operator started S4, S6 and S5 alongside S2 and S3; shadow legs use no capital, so
  the entry rate is unaffected). Further studies queue in
  registration order and activate automatically when a slot frees (2026-11-27).
  The mechanism (D1 PR 2): a study holds its slot until its shadow read freezes;
  then it opens no new shadow legs, an entry study's paper sleeves open no new
  entries, and the daily `scripts/rule_study_queue.py` activates the next queued
  study (`execution/rule_studies.py::STUDY_QUEUE`) with a write-once record
  `OUTPUT_DIR/rule_studies/<study>_activation.json`. Its start date, the day after
  activation, is what its power math and clocks count from. Strict order: a head
  study whose collection code is not built holds the queue, and the slot stays
  empty. `python scripts/rule_study_queue.py --status` shows the queue.
- **Adoption (operator, 2026-11-24).** A study's frozen ADOPT read changes the
  paper setting automatically (Stage 3, `execution/rule_study_promotion.py`):
  the recommended arm's one paper-only `PAPER_PIPELINE_*` value, audited, with a
  push alert and a rollback (`docs/RUNBOOK.md` §3.21). It never touches real
  money, Robinhood, queue mode or credentials. `RULE_STUDY_AUTO_ADOPT_ENABLED`
  off returns it to a recommendation the operator applies by hand.
- **Paper changes still reach Kelly and the track record.** main_pipeline's paper
  closes under an adopted rule feed the production Kelly ledger (which also
  sizes the advisory path and the Robinhood queue) and the paper track-record count.
- **One factor at a time.** Each study measures one rule against the live
  control of its time. Two adopted rules together were never measured. With
  concurrent studies (2026-11-30) each is measured against the same baseline and
  adopted on top of the others, not into the next study's baseline.

## Adoption ledger

Each study runs at its own pre-registered error rate with no human look before
adoption, so false adoptions accumulate across studies: at a one-sided 0.05 per
study, k studies give up to 1 − 0.95^k (about 23% at five) chance that at least
one adoption was a false positive **when their samples are independent**. Since
2026-11-30 S2, S4, S5 and S6 read the same main_pipeline entries concurrently, so their
verdicts are dependent and that formula no longer applies: the bound under
dependence is k·α (25% at five studies at α = 0.05). An adopted effect is biased upward
(winner's curse) into the next study's baseline. Record every adoption here.

| Study | One-sided α | Adopted arm and key | Date | Rolled back | Cumulative bound |
|-------|-------------|---------------------|------|-------------|------------------|
| (none yet) | | | | | |

## Index

| Study | Rule | Source | Status | File |
|-------|------|--------|--------|------|
| S1 | 20-day run-up cap (`PAPER_PIPELINE_MAX_RUNUP_20D`) | log | retired 2026-11-27 (cap off since the S3 re-base; S3 arm C tests it) | [s1_runup_cap.md](s1_runup_cap.md) |
| S2 | ATR stop multiple (`PAPER_PIPELINE_ATR_STOP_MULTIPLE`) | shadow ledger | active (collecting); registered 2026-11-23 | [s2_atr_stop.md](s2_atr_stop.md) |
| S3 | Entry caps and regime levels (daily, sector and run-up caps; regime floor and veto) | shadow ledger, entry-decision log candidates | active (collecting); registered 2026-11-24 | [s3_entry_rules.md](s3_entry_rules.md) |
| M1 | Does each signal module beat a random pick (sleeve read, outside `MAX_ACTIVE_STUDIES`) | module sleeves | registered 2026-11-27 (collecting from 2026-11-28; read by `scripts/module_sleeve_read.py` on the 18:15 timer) | [m1_module_sleeves.md](m1_module_sleeves.md) |
| S4 | Defer extended-hours BUYs to the next regular open | shadow ledger (deferral pairs, `rule_shadow_deferrals`) | registered 2026-11-27, queued (1st; collection and read built 2026-11-28; started 2026-11-30 under the cap of 5, activates on the next daily queue run; ADOPT report-only) | [s4_extended_hours_entries.md](s4_extended_hours_entries.md) |
| S6 | Kelly lower-bound weight against the flat probe weight | shadow ledger (sizing pairs, `rule_shadow_sizing`) | registered 2026-11-27, queued (2nd; collection and read built 2026-11-28; started 2026-11-30 under the cap of 5, activates behind S4 on the same daily queue run; ADOPT writes `PAPER_PIPELINE_FLAT_PROBE_SIZING`) | [s6_sizing.md](s6_sizing.md) |
| S5 | Trailing stop and time stop against the 2.5×ATR stop | shadow ledger (exit-rule legs, `kind="exit_rules"`) | registered 2026-11-27, queued (3rd; collection and read built 2026-11-29, started 2026-11-30 under the cap of 5, activates behind S6 on the same daily queue run (no longer waits for S2), at the ATR multiple then in force; held while that multiple is unusable; an ADOPT writes the arm's paper-only key: B `PAPER_PIPELINE_TRAILING_STOP_ENABLED`, C `PAPER_PIPELINE_TIME_STOP_SESSIONS`) | [s5_exit_rules.md](s5_exit_rules.md) |
| O1 | Two SPY option strategies against delta-matched SPY (no-cash shadow book, outside `MAX_ACTIVE_STUDIES`, no auto-adoption) | recorded option quotes | registered 2026-12-22 (collecting; entries from 2027-01-04) | [o1_options_shadow.md](o1_options_shadow.md) |
| A1 | Does an AI agent (web search, paper only) pick better than the score, from the same candidates (outside `MAX_ACTIVE_STUDIES`) | two arms on the separate agent ledger | registered 2026-12-22; collecting from 2027-01-04; health check after 63 sessions, verdict after 252 | [a1_agent_picks.md](a1_agent_picks.md) |

Pre-reads (replays over stored data that gate whether a study is worth
registering; never a study's read, no verdict):

| Pre-read | Question | Source | Status | File |
|---|---|---|---|---|
| Limit-entry replay | ATR-offset LIMIT entries (k × ATR below the decision price, then market at expiry) vs market entries, as implementation shortfall per signal | stored daily bars + past main_pipeline BUYs (`entry_decisions`, `paper_orders` or `paper_entry_snapshots`) | tooling built 2026-11-30; gates the draft limit-price study | [limit_entry_replay.md](limit_entry_replay.md) |

Paper lab studies (strategy sleeves and forecast shadows, outside
main_pipeline and outside `MAX_ACTIVE_STUDIES`) have their own rules and
index in [lab_README.md](lab_README.md): L1 momentum, L2 ML ranker, L3
quality, L4 ETF trend (proposed), F1 volatility and F2 bands. L5 short-term
reversal, L6 low volatility, L7 earnings drift, L8 value and L9 the
random-strategy lottery (a luck benchmark, never adopted) were added on
2026-11-25.
L10 insider (a purchase-count entry tilt and an abnormal-selling exit flag on
FMP's quarterly counts; backtest only, no paper arm) was registered on
2026-12-01: [l10_insider.md](l10_insider.md).
F4, point forecasts against "the price stays flat" (a forecast study, no arm
and no trade), was registered on 2026-12-27: [f4_point_skill.md](f4_point_skill.md).
Waves 2 (L11 to L13, 2026-12-08) and 3 (L14 to L16, 2026-12-21) are also backtest only.
