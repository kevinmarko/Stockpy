# Lab wave 2 — L13 announcement-return drift: implementation plan

Operator go-ahead: 2026-12-21. Spec: `docs/experiments/l13_announcement_return.md` (and its dated notes),
`docs/experiments/lab_README.md`, L7's `docs/experiments/l7_earnings_drift.md`.

## Stage 1 — coverage-only pass (no returns, no EAR printed)
1. `validation/lab_events.py::usable_events(require_estimate=False)` (default unchanged for L7) and
   `filled_estimate_mask`.
2. New `validation/lab_announcement.py`: usable events without the estimate rules, EAR (D−2→D+1 stock minus
   SPY, dividend-adjusted, no carry), statuses, top_ear flags on signal sessions (L7's thresholding code),
   holding intervals (L7's restart rule), L13's window (later of L7's 2005-01-01 and its own 80% start),
   comparison start and scheduled cash days, `l13_coverage` (counts only).
3. `scripts/lab_backtest.py`: `l13` in STUDIES/COVERAGE_STUDIES, `run_l13_coverage`,
   `announcement_coverage_lines`, refusal without `--coverage-only`, events cache kind shared with L7.
4. Dated note in the study file (choices fixed before data) and a lab_README note.
5. Tests: `tests/test_lab_l13_announcement.py`.
Stop: the coordinator runs the pass on real data and records the coverage note.

## Stage 2 — books (after the coordinator's go-ahead)
1. `l13_schedules` (both arms' schedules), `run_l13` (books, d_t, gate on both arms, exploratory: events per
   year per arm, holdings, turnover, overlap with L7's top_surprise events, each arm vs equal_weight and
   random, the L7/L13 disagreement subsets), freeze refusal on a failed fetch (FETCHED_INPUTS).
2. Scheduler entry (`GROUP_ORDER += l13`, `BARS_FAMILY from2004`, `EXTRA_CACHES` events cache like L7);
   wave-2 guards via PR #1715's interface if merged, else as existing guards do.
3. Tests: EAR window, trailing cutoff, restart/no double hold, cash days, lookahead perturbation (bars and
   events after a signal day), scheduler/backtest wiring.

## Documentation
- `docs/experiments/l13_announcement_return.md` (dated notes), `docs/experiments/lab_README.md` (note and
  index status), `docs/architecture/validation-and-signals.md`, `docs/architecture/testing.md`.
