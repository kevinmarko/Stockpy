# Lab L2 (ML ranker): task tracker

Branch `lab-l2-ml-ranker` (draft PR, HOLD for the operator's method review).

- [x] Read lab_README, l2_ml_ranker.md, the existing lab groups, the ML pieces
      (#1579's purged CPCV) and the held branches #1568 / #1567 / #1575.
- [x] Pre-register the method: dated 2026-11-30 note in `l2_ml_ranker.md`,
      committed alone before any code (commit "Lab L2: pre-register ...").
- [x] `validation/lab_ml_ranker.py` (features, label/t1, panel, blend, model,
      walk-forward with the one-month purge, IC gate, CPCV diagnostics, books,
      coverage; fail-closed errors).
- [x] `data/sneqr_quality_facts.py::sneqr_quality_frame` (pure extraction).
- [x] `scripts/lab_backtest.py --study l2` (`run_l2`, `--coverage-only`, strict
      EDGAR fetcher, `read_l2_fundamentals`, text lines).
- [x] Scheduler, sleeve builder family `l2`, CADENCE, eligibility
      (`DAY_AFTER_FREEZE_GROUPS`, `EXTRA_GATES`), registry.
- [x] Tests: `test_lab_ml_ranker.py`, `test_lab_backtest_l2.py`,
      `test_lab_sleeve_build_l2.py`; existing tests updated; webapp mock row.
- [x] Mutation proofs (walkthrough table).
- [x] Docs: lab_README index row and dated note, validation-and-signals.md,
      testing.md, plan / task / walkthrough.
- [x] Gates: lab tests + importers; `local_ci.py --profile quick --all-paths`.
- [x] Push, draft PR. **Not merged** (operator reviews the method first).
