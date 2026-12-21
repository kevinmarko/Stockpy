# Lab wave 2: L12 residual momentum (implementation plan)

Operator approved building L12 on 2026-12-21. Spec: `docs/experiments/l12_residual_momentum.md`, shared rules in `docs/experiments/lab_README.md`.
Backtest only; "Everything else" tier (validation/lab books), so branch `lab-l12-residual-momentum` + PR. No real data is read in this PR.

1. `validation/lab_residual_momentum.py`: `residual_momentum_scores` (36-month OLS on SPY, 30-of-36, 11-month sum before the latest month, 9-of-11, ddof-1 std, 1e-12 guard), `l12_schedules` (residual and L1's raw rule via the same adapter path), `build_l12_books` (+ equal-weight and random books, `_later_start`), `book_overlap`, `worst_months`.
2. `scripts/lab_backtest.py`: `--study l12` (STUDIES, STUDY_FILES, DEFAULT_STARTS 2005-01-01, COVERAGE_STUDIES), `run_l12`, membership lines for per-arm ranked counts. No wave-2 guard code (PR #1715): the read says `guard_status: unavailable`.
3. `scripts/lab_scheduler.py`: GROUP_ORDER + BARS_FAMILY from2005; L9's read waits only for the m = 8 groups; groups outside the m = 8 family skip the L9 window; `guard_summary({})` prints "unavailable", not "Holm fail".
4. Docs: dated note in the study file (choices fixed before any read), lab_README index row and dated note, validation-and-signals.md, testing.md.
5. Tests: `tests/test_lab_l12_residual_momentum.py`; `tests/test_lab_scheduler.py` pinned guard-log list gains L12.

Documentation update step: the four doc files above. Defaults changed: none.
