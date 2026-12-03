---
name: paper-lab-group
description: >-
  Build, register or amend a Stockpy paper-lab group (L1–L10 and any new one:
  `docs/experiments/lab_README.md`, `execution/lab_registry.py`,
  `scripts/lab_backtest.py`, `scripts/lab_sleeve_build.py`). Covers
  pre-registering the method before any code or data, the phases (register →
  backtest books + coverage → frozen read by the nightly scheduler → paper
  sleeves), every file a new group touches, the lookahead-perturbation and
  registry tests, append-only dated amendments, why a frozen read is never
  re-run, the shared equal-weight / random controls, the dates-move rule, and
  when a lab PR may merge. Use whenever the work touches a lab group or its
  arms, books, gate read, eligibility, sleeves or study file: "build L2",
  "add an L11", "amend L3", "fix the lab backtest", "L4 method question",
  or any change under `validation/lab_*`,
  `execution/lab_*`, `scripts/lab_*` or `docs/experiments/l*_*.md`. For an S
  study (a main_pipeline rule), use `rule-study-amendment` instead.
---

# Paper lab groups

The paper lab tests whole strategies (L1 momentum, L3 quality, L5 reversal,
L6 low volatility, L7 earnings drift, L8 value, L4 ETF trend, L2 ML ranker; L9
is a random-strategy luck benchmark, L10 `l10_insider` an insider-count study
registered 2026-12-01, #1606, backtest only: no paper arm or sleeve), each as a treatment arm against a
control, in **separate paper sleeves** (`lab/<group>/<arm>`) on their own
paper ledger (`LOCAL_DATA_ROOT/paper_lab.db`, $5,000 per arm). Lab trades never
reach main_pipeline's track record, Kelly or risk context.

Read `docs/experiments/lab_README.md`'s top sections (rules 1–7, the two reads,
safety stops) before changing anything. This skill is the "how" and the
"why"; that file is the law.

## The one idea everything follows from

A lab result is only evidence if the method was fixed **before** anyone saw
the data. Otherwise you can't tell a real edge from a method tuned until it
looked good. Twelve months of paper trading can't settle that on its own:
it can only detect a Sharpe gain of about 0.8 (lab_README's power table). So
each group is judged on a 2005–2026 backtest, and paper trading checks that
the live sleeve behaves like its backtest. Hence the habits below:

- **Write it down first.** A study file is registered (question, arms,
  timing, the one primary metric d_t = treatment − control net daily return,
  inference, decision rule, what counts as inconclusive, data sources, honest
  data gaps) and committed **before** any code for that group. Any choice
  the file leaves open is fixed in a dated note marked "before any backtest
  data was read", and committed before the runner runs on real data.
- **Append-only.** After registration, nothing in a study file or
  lab_README is edited. A correction is a new dated note
  (`- YYYY-MM-DD (context): ...`) that says what changes and what stays
  unchanged. Silent edits destroy the audit trail that makes a read
  believable.
- **A frozen read is final.** The nightly scheduler freezes each read once,
  write-once, to `OUTPUT_DIR/lab_studies/<file>_backtest.json`. Never re-run
  it, delete it or rewrite it, even to fix a bug. If a later fix would have
  changed a frozen read's inputs (e.g. the max-drawdown first-day-loss fix),
  add a dated note that discloses the effect on each frozen read. Don't
  recompute.
- **No peeking.** Before a read date, report scripts show progress only
  (days, trades, costs, overlap, tracking error), never a treatment-vs-control
  difference or a verdict. Don't compute d_t "just to look" while building,
  testing or debugging. Test with synthetic data.

## Is this a new capability?

A **new strategy, Pilot or ML model** needs the operator's OK before code
(CLAUDE.md "Ask the operator first"). L4 (new Pilot) and L2 (new model
`lgbm_ranker_panel`) still wait for it: they are not approved and not built,
and the registry carries an "operator-OK" reason for each until then. A new arm variant, a fix, a coverage pass or
a test is an enhancement and goes ahead.

**Method questions go to the operator,** with the options and a
recommendation (AskUserQuestion, recommended option first), before the
read. Examples: which random rules make guard B, whether the 60/40 control
is risk-matched, when a group starts after its read. Record each answer in a
dated note as "Operator decision of <date>".

## Phases of a group

| Phase | What | Where |
|---|---|---|
| 0 register | study file, lab_README index row + dated note, `LabStudy` entry | `docs/experiments/l<N>_<name>.md`, `execution/lab_registry.py::LAB_STUDIES` |
| 1 books | pure-pandas arm rules, plus a `--coverage-only` pass when data coverage is uncertain (L7 events, L8 point-in-time E/P) | `validation/lab_<name>.py`, `scripts/lab_backtest.py` (`STUDIES`, `run_<x>`) |
| read | the nightly scheduler (Mac launchd `com.investyo.lab-scheduler`, 02:30 ET Tue–Sat) freezes coverage, then the read, then L9's window and both guards | `scripts/lab_scheduler.py::GROUP_ORDER`, `BARS_FAMILY`, `EXTRA_CACHES` |
| 2 eligibility | a group trades only if each treatment arm **and its primary control** pass the gate (DSR > 0.95 single trial, net Sharpe > 0.5, MaxDD below 30% **or within 15 points of SPY's on the same days**; PBO is "not measurable" for one configuration; the exact words are `validation/lab_stats.py::LAB_GATE_BASIS`); decided once, write-once | `execution/lab_eligibility.py` (`LIVE_GROUPS`) → `OUTPUT_DIR/lab_sleeves/eligibility/` |
| 2 sleeves | target books built by the **same adapter** as the backtest (one code path), filled at the first regular-hours cycle of each fill day | `scripts/lab_sleeve_build.py` (`FAMILIES`, `ARMS`), `execution/lab_sleeves.py::CADENCE` |
| surface | Experiments screen and scoreboard (progress only before a read) | `pilots/experiments.py`, `pilots/lab_scoreboard.py`, `webapp/src/api/mock.ts` |

The file-by-file checklist for a new group (taken from L4's PR) is in
[references/add_group_checklist.md](references/add_group_checklist.md). Read
it before you start, and work through it in order.

## Shared controls and dates

- `lab/control/equal_weight` (every universe name, monthly) is the primary
  control for L5, L6 and L8, and the guard-B baseline. It is decided **once**,
  when the first group it controls is decided, from every frozen read that
  gates it at that moment, and written to
  `lab_sleeves/eligibility/control_equal_weight.json`. A read frozen later
  that disagrees only appends to `disagreements.jsonl`. So a PR that adds a
  group which gates this control should merge **after** that file exists.
  Otherwise its read joins the one-time decision.
- `lab/control/random` (100 seeded names monthly) is a sanity floor, never
  the primary comparison. Only reads that build the monthly random book gate it.
- **Dates-move rule** (`lab_registry.DATES_MOVE_RULE`): start =
  `PAPER_LAB_START_DATE` (2026-12-01) when the read freezes before it;
  otherwise the first session of the month after the read. (A
  `DAY_AFTER_FREEZE_GROUPS` set for a day-after-freeze start, meant for L4,
  is on the unmerged L4 branch, #1568, not on main.) The fidelity read (3 months) and edge read (12 months) move by the
  same amount. L3's reads count from its first quarterly fill.

## Tests every group needs

- **Lookahead perturbation**: mutate every bar (and fact) after the signal
  day and assert the target book is bit-identical. Also do a mutation check:
  a deliberately leaky variant must fail the test, which proves the test can
  catch a leak. Pattern:
  `tests/test_lab_sleeve_build.py::test_perturbing_every_bar_after_the_signal_leaves_its_target_bit_identical`
  (the arm-rule books have their own files: `test_lab_price_books.py`,
  `test_lab_events.py`, `test_lab_quality.py`, `test_lab_value.py`,
  `test_lab_lottery.py`).
- **Known answers** for the arm rules on tiny hand-built panels (ties, gaps,
  costs charged on every trade, never gross).
- **Backtest ↔ sleeve parity**: the sleeve's target equals the backtest's
  book on the same day.
- **Runner** (the `tests/test_lab_backtest*.py` family: `test_lab_backtest.py`,
  `_price_studies`, `_coverage_studies`, `_guard_inputs`, `_lottery`): gate keys present, `gate_basis == LAB_GATE_BASIS`, guard inputs
  written, freeze → eligibility round trip.
- **Pins**: update `tests/test_lab_registry.py`, `test_lab_eligibility.py`,
  `test_lab_scheduler.py` and `test_lab_scheduler_schedule.py` (trigger order and
  schedule), `test_pilots_experiments.py`,
  `test_pilots_lab_scoreboard.py`, and the webapp mock strings. Then run the
  whole family: `pytest tests/test_lab_*.py tests/test_pilots_lab_scoreboard.py -n 6`.

Never let a test or rehearsal write the real `OUTPUT_DIR/lab_studies` or
`lab_sleeves` (the root conftest redirects `OUTPUT_DIR`; pass `--output-dir`
to scratch in manual runs).

## When a lab PR may merge

- **Hold it past the nightly pass** when it changes what a pass will freeze
  or decide (books, runner, eligibility, scheduler). Merge right after the pass
  has decided, and after `control_equal_weight.json` exists when the group
  gates that control. A merge mid-evening changes tonight's read.
- When several lab PRs touch the same shared files (`lab_eligibility`,
  `lab_sleeve_build`, `lab_README`, the registry, `test_lab_scheduler`), merge
  them one at a time in the agreed order, rebasing each on the last. Use the
  `merge-pr-flow` skill: the lab_README conflicts are append-only.
- Then `deploy-and-verify`, since the daemon's `LabSleeveStep` reads the new code.

## Docs that change with a group

The study file (status line, dated notes), the lab_README index row and
dated note, `docs/architecture/validation-and-signals.md` (lab section),
`docs/architecture/testing.md`, `docs/VALIDATION_STRATEGY_FIX_LOG.md` for a
gate PASS/FAIL, and the `.claude/lab_<group>_{implementation_plan,task,walkthrough}.md`
artifacts. CLAUDE.md only when a rule or top-level fact changes.
