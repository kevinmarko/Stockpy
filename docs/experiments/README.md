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

**(b) Rule arms (a later PR).** A rule arm is a copy of main_pipeline with one
rule changed. Strategy ids are `rulearm/<study>/<arm>`. Arms are isolated from
the feature-freeze count and from Kelly sizing.

- Use arms for exit and sizing rules, which the log cannot answer.

## Template: fill every field before data is read

Each study file must state:

1. **Question.** One sentence.
2. **Evidence source.** Log or arms.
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
   - Arm studies: the per-day paired P&L difference between arms.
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
- One primary metric per study. Secondary metrics are exploratory and cannot
  change the decision.
- A study file is append-only after registration. Corrections are added as
  dated notes. Never edit silently.
- At most 2 arm studies run at the same time.
- Changing a setting is always the operator's call. A study only gives a
  recommendation.

## Index

| Study | Rule | Source | Status | File |
|-------|------|--------|--------|------|
| S1 | 20-day run-up cap (`PAPER_PIPELINE_MAX_RUNUP_20D`) | log | registered 2026-11-23 | [s1_runup_cap.md](s1_runup_cap.md) |
| S2 | ATR stop multiple | arms | planned, arms PR | not yet written |
