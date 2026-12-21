# L11 primary window: first usable year (implementation plan)

Operator chose "First usable year (2012)" on 2026-12-21, after PR #1746 merged with the registered 2010 floor. Small change, "Everything else"
tier (validation read), so a branch and a draft PR; no real data is read.

1. `scripts/lab_backtest.py::run_l11`: primary `comparison_start` uses the read's own first usable year (`window_recomputed.start_date`) as its floor;
   the registered-floor start is computed too and read as `exploratory.from_registered_start`; the report records `primary_window_rule`,
   `primary_floor`, `registered_comparison_start`.
2. Docs: dated notes in `docs/experiments/l11_net_issuance.md` (supersedes only the correction note's window choice) and `lab_README.md`.
3. Tests: `tests/test_lab_l11_books.py::test_l11_read_report_shape_and_wave2_guards` gains the new keys.

Defaults changed: none. Must merge before the first nightly L11 read (02:30 ET) for the choice to apply; after a frozen read the window is final.
