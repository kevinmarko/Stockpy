# Study automation: implementation plan

Status: **APPROVED** (2026-11-27; open questions answered below). It covers orchestration, the paper lab and new
paper rules, all in the "Everything else" tier, so no code is written until this is approved.

## Operator decisions (2026-11-27, recorded verbatim from the session)

1. **Lab reads: "Auto-run and push."** Once a study's coverage is recorded, a nightly timer runs
   its one-time backtest read on or after its registered date, freezes it once, computes the Holm
   (m = 8) and beat-the-lottery guards, and pushes the result. Nothing is adopted by this step.
2. **Lab adoption: "Auto-adopt on paper."** A lab arm that passes its registered decision rule
   becomes a paper sleeve automatically, like the S studies. This reverses
   `docs/experiments/lab_README.md`'s "Never. An adopted lab arm becomes a PR", so it is recorded
   there as a dated amendment, not an edit. **Real money, the Robinhood queue, queue mode and
   credentials stay out**, as for every automated adoption.
3. **New studies, all four:**
   - module sleeves read;
   - extended-hours entries;
   - an exit rule (trailing or time stop);
   - sizing, Kelly against the probe weight.
4. **S1: retire it.** The run-up cap defaults to 0 since the S3 no-caps re-base, so no skip rows
   accrue. S3 arm C already tests putting the cap back.

## What exists today (inventory, 2026-11-27)

| Study | Collection | Read | Adoption |
|---|---|---|---|
| **S2** (ATR stop) and **S3** (entry caps, arms A–H) | Automatic each daemon cycle (`RuleShadowStep`, `RuleArmSleeveStep`) | Automatic: launchd `com.investyo.daily-rule-evidence` (weekdays 18:15) runs report, freeze-once, then `rule_study_promotion` | Paper-only, 6 allowlisted keys, audited, `--rollback` |
| **L1, L3, L5, L6, L9** | None: backtests only | Manual: `scripts/lab_backtest.py --freeze` | Manual (a PR) |
| **L7, L8** | Coverage pass built; return books missing (plan PR 4) | Manual | Manual (a PR) |
| **L2, L4, F1, F2** | No code (L2 and L4 need the operator's OK) | Not applicable | Not applicable |
| **Module and SPY forward-test sleeves** | Trade every cycle | No registered question | None |
| **S1** | Starved since the cap went to 0 | Nothing schedules it | Not applicable |

Missing pieces the docs already promise:
- `LabSleeveStep`;
- `scripts/lab_replay.py`;
- `scripts/lab_report.py`;
- the lab safety stops (drawdown over 25%, 15 points worse than control, tracking error over 5%);
- the Holm guard in the lab runner;
- the `lab_universe_2026-12-31.json` snapshot.

Paper lab trading is due to start 2027-01-04 (`PAPER_LAB_START_DATE`).

## Plan (PRs in order; each gets targeted tests plus the quick gate)

### A. Docs-only, first (no behavior change)
1. **Record these decisions:**
   - a dated amendment in `lab_README.md`: auto-run reads, auto-adopt on paper, and the real-money exclusion;
   - S1's retirement amendment;
   - the stale README index fixed (S2 and S3 are running, not "registered");
   - the S3 contradiction about a `None` sleeve result resolved for the stricter reading, `refused: sleeve_undecided`, which is what the code and RUNBOOK §3.21 do.
2. **Pre-register the four new studies** as `PROPOSED` files for operator sign-off. Each file has the template fields: question, arms, primary metric, n with the power math, read date and decision rule.
   - **M1: module sleeves.** Each `module/<name>` sleeve against `module/control_random`, net paper P&L per round trip. **Honesty note:** the Experiments screen has already shown sleeve metrics, so M1 counts only round trips entered **after its registration date**.
   - **S4: extended-hours entries.** A shadow arm that defers each pre- or post-market BUY to the next regular-session open, compared on the same names.
   - **S5: exit rule.** A trailing stop and a time stop, each against the 2.5× ATR stop, as shadow legs. It is **queued behind S2 and S3** (`MAX_ACTIVE_STUDIES = 2`). It becomes active automatically when one of them reads; the cap is not raised.
   - **S6: sizing.** Kelly-lower-bound weight against the fixed probe weight, with paired shadow legs on the same entries. Paper only; never `transactions_store`, never Kelly's own sample.

### B. Lab read automation (`scripts/lab_scheduler.py` + launchd timer)
- **Nightly, after `daily-rule-evidence`.** For each L study with code, if no coverage file is frozen, it runs `--coverage-only` and **freezes the coverage** to `OUTPUT_DIR/lab_studies/<study>_coverage.json`. That fixes data choices such as L7's window start before any return exists, which is the purpose of the no-peeking rule.
- **The read waits** until the coverage has been frozen for at least `LAB_COVERAGE_COOLING_DAYS` (new setting, default **0** per operator answer 1: the read runs in the same scheduler pass, right after its coverage freezes; a positive value adds an objection window). The read then runs with `--freeze` once, never re-runs, and passes coverage problems through as a "short universe" exit and note.
- **Order within a pass:** L9 (the lottery) is read and frozen before any group whose guard B needs it, so guard B is never "unavailable" for want of an L9 freeze (from #1518).
- **Guards after each frozen group read:**
  - **Holm:** `lab_stats.holm_step_down(m = 8)` over every frozen group, with an unread group counting as p = 1.
  - **Guard B:** `beats_lottery` against L9's distribution over that group's own window.
  - Both are written next to the read in a guard file, also write-once, and re-computed and appended (never rewritten) as later groups freeze.
- **Push** (`alerting.notify`) for each coverage freeze, read freeze and guard result, with the frozen file's path.
- **Dated note:** the scheduler drafts the study file's note in `OUTPUT_DIR/lab_studies/<study>_note.md`, and the agent commits it in a docs PR. The study file stays append-only and human-visible.
- **PR 4 content lands here:** `holm_step_down`, `beats_lottery`, and the L7/L8 return books.

### C. Lab phase 2: paper sleeves with automatic adoption (`LabSleeveStep`)
- **What it trades:** each L arm whose backtest passed its rule (gate, d_t p < 0.05, Holm, guard B), plus that study's control. They trade from `PAPER_LAB_START_DATE` on the existing $100k lab ledger at $5,000 per arm, through the same paper gates and quote book. They never count toward the freeze or Kelly and never reach `transactions_store`, as with the other sleeves.
- **Safety stops** pause a sleeve and push an alert; they are never a verdict: drawdown over 25%, 15 points worse than control, or tracking error over 5%.
- **Reads:** fidelity and edge reads at the registered dates, run by the same scheduler, freeze once.
- **Adoption (decision 2):** an arm that passes its edge read becomes a permanent paper sleeve `adopted/<study>/<arm>`. The adoption is audited in a `lab_adoptions` table, like `rule_study_promotions`, with a `--rollback`.
  - Its cash comes from the lab ledger's freed arm cash, never the main account.
  - **It never changes main_pipeline**, never a `DANGEROUS_KEYS` key, and never real money.
  - Kill switch: `LAB_AUTO_ADOPT_ENABLED`, default on, per the default-value policy.

### D. New-study code (after A's sign-off)
- **M1:** read-only. `scripts/module_sleeve_read.py` on the timer, freeze-once, push.
- **S4, S6:** new shadow-arm kinds in `execution/rule_shadow.py` / `rule_studies.py`, registered as S studies. They reuse the existing report → freeze → promotion path. S6 may adopt only a paper sizing key, which is added to promotion's `ALLOWED_KEYS` (a `PAPER_PIPELINE_*` key, never the Robinhood/advisory sizing).
- **S5:** the same, queued as above.

## What it never does
- No real money, no Robinhood queue, no queue mode, no credentials, no `.env` write.
- An agent never reads a return before its coverage is frozen.
- A freeze is never overwritten.
- Holm's m stays 8: the new S studies are rule studies with their own Holm, and M1 is a sleeve read. Adding a lab group would need an amendment.

## Documentation step
- `docs/experiments/lab_README.md` and `README.md` (amendments, index);
- the new study files;
- `docs/RUNBOOK.md` (a new timer section, rollback for lab adoptions);
- `docs/architecture/validation-and-signals.md` and `execution.md` (scheduler, `LabSleeveStep`);
- `docs/architecture/testing.md`;
- CLAUDE.md's daemon step list (adds `LabSleeveStep`).

## Defaults that will change (said again in each PR)
- The new settings ship on: `LAB_COVERAGE_COOLING_DAYS` (0) and `LAB_AUTO_ADOPT_ENABLED` (true).
- The launchd timer is shipped but **installed by the operator** (`launchctl load`), like the other timers.

## Operator answers (2026-11-27)
1. **Cooling period: "run right away"** — `LAB_COVERAGE_COOLING_DAYS` defaults to 0.
2. **M1's metric: "profit per trade"** — net paper P&L per round trip (after costs), each
   `module/<name>` sleeve against `module/control_random`; only round trips entered after M1's
   registration date count.
3. **S5: "both"** — two arms, a trailing stop and a time stop, each against the 2.5× ATR stop.
