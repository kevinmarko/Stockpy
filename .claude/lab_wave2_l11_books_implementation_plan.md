# L11 books (lab wave 2): implementation plan

Operator go-ahead 2026-12-21 (recorded in `docs/experiments/l11_net_issuance.md`). Backtest only; no paper arm.

1. **Dated note first** (append-only) in `docs/experiments/l11_net_issuance.md` fixing the open choices: signal/fill
   days, ranking and band code, comparison start (first 2012, then corrected to the registered 2010-01-01 floor), STOP rule
   re-applied in the read, wave-2 guards, gate on both arms, exploratory list (overlap with L3/L8 not computed).
2. **Books** in `validation/lab_issuance.py`: `L11BookParams`, `rank_by_issuance`, `l11_schedules` (both tails, one
   pass, us-gaap-fallback counts in the log), `build_l11_books`, `comparison_start`, `window_from_coverage`,
   `schedule_overlap`. `issuance_inputs_asof` gains a `namespace` column (S_new's).
3. **Runner** `scripts/lab_backtest.py::run_l11` + `wave2_lottery_books` (200 registered strategies, one factor
   family at a time); `--study l11` without `--coverage-only` now reads; `FETCHED_INPUTS["l11"] = ("facts",)`.
4. **Scheduler** `scripts/lab_scheduler.py`: `GROUP_ORDER += l11`, `BARS_FAMILY from2005`, `EXTRA_CACHES l11_facts`;
   wave-2 reads skip L9's window, never hold L9's read, freeze without L9's start, and log wave 2's guard family.
5. **Tests** `tests/test_lab_l11_books.py`; updated pins in `tests/test_lab_backtest_coverage_studies.py` and
   `tests/test_lab_scheduler.py`. Synthetic frames only; the real read is never run.
6. **Docs:** `docs/experiments/lab_README.md` index row, `docs/architecture/validation-and-signals.md`,
   `docs/architecture/testing.md`. No CLAUDE.md change (no rule or command changed).
