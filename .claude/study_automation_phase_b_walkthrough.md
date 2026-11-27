# Study automation, phase B: the paper lab read scheduler — walkthrough

Plan: `.claude/study_automation_implementation_plan.md` (approved 2026-11-27, section B and the
operator answers). Operator decision: lab reads "Auto-run and push"; cooling "run right away" (0).

## What was built

- `scripts/lab_scheduler.py`: one nightly pass, write-once at every step.
  1. L9's coverage is frozen first. Its new `common_start` fixes guard B's window.
  2. For each group (L1, L3, L5, L6; L7 and L8 coverage only): the coverage is frozen, then the
     one `--freeze` read runs in the same pass (`LAB_COVERAGE_COOLING_DAYS`, default 0).
  3. After each read: L9's window for that group, a guard-log line, a push and a draft note.
  4. L9's own read freezes last.
  - One candidate snapshot and one pinned end (the last NYSE session before the pass) per group.
  - A short coverage is held until `--release-short`, and its push is sent once.
  - It takes a lock, offers `--dry-run`, and exits 1 if any step errors.
- `scripts/lab_backtest.py`:
  - `--lottery-window-for GROUP` (L9 only, never frozen): computes the window for one group.
  - `--guard-window-start` (group reads): passes L9's common start to the read.
  - `lottery_common_start` on L9's coverage computes the start from schedules alone.
  - `equal_weight_book` and `equal_weight_guard_input`: every group read (L1, L3, L5, L6) now
    carries `guard_inputs.e_t_vs_equal_weight`.
- `scripts/lab_guards.py`:
  - `group_e_t` prefers the guard input.
  - `lottery_bar` matches L9's window against the e_t window, not the comparison start.
  - A group frozen after L9 falls back to `lab_studies/l9_windows/<group>.json`.
- `settings.LAB_COVERAGE_COOLING_DAYS` (default 0; census and liveness artifacts regenerated).
- `scripts/com.investyo.lab-scheduler.plist`: Tuesday to Saturday at 02:30, installed by the
  operator.

## Two defects found while building it (both before any lab read existed)

1. **Guard B was unreachable for L1 and L3.** Their reads compare against `raw` and
   `multifactor`, so they carried no e_t against equal-weight, and `lab_guards` failed them
   closed. Since a read freezes once, reading them as they were would have barred both from
   adoption for good.
2. **Guard B was unreachable for any group starting before L9.** L9's window starts at the later
   of the group's start and L9's own start (about January 2006, its 252-day strategies).
   `lottery_bar` insisted on equality with the group's comparison start. L5, for certain, could
   never match.
   - Fix: L9's coverage reports `common_start`. Each group's guard input is measured from the
     later of its own start and that date, the same window L9 uses.
   - A test runs L5 end to end through the real runner. L9's window and L5's guard input start
     on the same day, and guard B is measurable.

Also fixed in the plan text: my "L9 read first" was wrong. L9 can only carry the windows of groups
frozen before it, so its **coverage** goes first and its **read** goes last. Per-group window files
cover groups frozen later.

## What did not change

- Every group's primary d_t, gate and decision rule. A test pins that the primary read is
  identical with and without `--guard-window-start`.
- No adoption, no order, no database write, no real money, no Robinhood, no queue, no credentials,
  no `.env`.

## Docs

- RUNBOOK §3.25 (what a pass does, what each push means) and §5.1c (install the timer).
- Dated notes in `l1_momentum.md`, `l3_quality.md`, `l5_short_term_reversal.md`,
  `l6_low_volatility.md` and `l9_random_lottery.md`.
- A paper-lab section in `docs/architecture/validation-and-signals.md`.
- `docs/architecture/testing.md` entries.

## Defaults changed

- `LAB_COVERAGE_COOLING_DAYS` is new (0).
- The timer ships but is not installed.
- Every lab read now carries a guard input. The primary reads are unchanged.
