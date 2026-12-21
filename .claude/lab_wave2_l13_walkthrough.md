# Lab wave 2 — L13 walkthrough

## Stage 1 (coverage-only pass)
- `validation/lab_events.py`: `usable_events(..., require_estimate=True)`; `False` skips `null_estimate` and
  `filled_estimate` (L7 always uses the default). `filled_estimate_mask` factored out.
- `validation/lab_announcement.py`: `usable_announcements`, `estimate_rows_kept`, `event_ears`, `top_ear_flags`,
  `l13_intervals`, `l13_window`, `comparison_start`, `cash_days`, `l13_coverage`. Readings fixed in the study
  file's dated note of 2026-12-21.
- `scripts/lab_backtest.py`: `l13` registered as a coverage study; `run_l13_coverage` and
  `announcement_coverage_lines`; `--study l13` without `--coverage-only` exits 1.
- Tests: `tests/test_lab_l13_announcement.py` (synthetic events and bars only).
