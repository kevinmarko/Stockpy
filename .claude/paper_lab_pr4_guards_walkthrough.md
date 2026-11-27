# Paper lab PR 4 part 1: the multiple-testing guards — walkthrough

2026-11-27. Plan: `.claude/paper_lab_l5_l9_phase1_implementation_plan.md`
(PR 4), approved 2026-11-27; the operator asked for the guards first, before
the L7/L8 books.

## What changed

- `validation/lab_stats.py`: `holm_thresholds`, `holm_step_down` (fixed
  family, p = 1 for unread, step-down stops at the first failure, refuses
  out-of-family keys and p outside [0, 1]) and `beats_lottery` (strict `>`,
  fails closed on any missing or non-finite input).
- `scripts/lab_guards.py` (new): reads the frozen L1–L8 reads and L9's,
  computes both guards per group, prints them (`--json` too). Files only.
- `scripts/lab_backtest.py`: every L1–L8 read gets a `guards` block (Holm as
  if this read were frozen) and one guard line in its text read; `--freeze`
  saves it with the read. A guard error is reported and never hides the read.
- Docs: a dated mechanics note in `docs/experiments/lab_README.md`,
  `docs/architecture/testing.md`, the task tracker.

## What it never does

No backtest run on real data, no group's result read, no orders, sleeves,
settings or ledger changes. No default changed.

## Found while building (disclosed in the lab_README note)

- Guard B is measurable only where a read reports e_t against
  `lab/control/equal_weight`: today L5 and L6. L1, L3 and L7 need it added
  (PR 4 part 2).
- L9 computes a group's window only for groups frozen before L9 is, and a
  frozen read never re-runs, so L9 has to be frozen last.

## Verification

- `tests/test_lab_stats.py`, `tests/test_lab_guards.py`,
  `tests/test_lab_backtest.py`, `tests/test_lab_lottery.py`,
  `tests/test_lab_price_books.py`: 95 passed.
- Mutation check: removing the step-down stop fails 2 tests; `>` → `>=` in
  guard B fails 1. Restored.
- `make local-ci ARGS="--profile quick"`: see the PR.
