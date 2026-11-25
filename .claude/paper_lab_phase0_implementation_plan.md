# Paper lab, phase 0: register the studies and build the universe

Operator request (2026-11-25): build a paper lab that tests the strategy and
forecasting ideas from the research doc in paper test groups; start phase 0.
Full plan: the Claude Doc "Stockpy paper lab: test plan for the new
strategies and forecasts" (2026-11-25).

## Scope of phase 0

1. Pre-register every lab study before any of its data is read:
   `docs/experiments/lab_README.md` (shared rules, power math, two reads,
   safety stops, promotion, adoption ledger, index) and one study file each
   for L1 momentum, L2 ML ranker, L3 quality, L4 ETF trend (proposed only),
   F1 volatility and F2 bands. Link them from `docs/experiments/README.md`.
2. Lab universe builder `scripts/build_lab_universe.py`: top 500 by median
   60-session dollar volume, 90% coverage, $5 floor, reviewed ETF exclusion
   list `docs/experiments/lab_universe_exclude.txt`. Read-only DB, dry run
   by default, refuses to overwrite a saved snapshot. A pure
   `select_universe()` lets the phase 1 backtest apply the same rule to
   vendor bars before `price_bars` begins (2014-12).
3. Tests: `tests/test_build_lab_universe.py`.

## Dropped from phase 0, with reason

- **forecast_day backfill on old forecast rows.** Not needed:
  `forecasting/forecast_tracker.py::_latest_row_per_day` already derives the
  US/Eastern day for legacy rows whose `forecast_day` is NULL. A write would
  also touch the forecast ledger that PR #1376's re-score tool works on, and
  could make the ledger's day-keyed upsert match several pending legacy rows on one key. F2
  uses `_latest_row_per_day` instead.

## Not in phase 0 (later PRs)

Backtest adapters (phase 1), lab sleeve engine and ledger (phase 2), forecast
shadows (phase 3), panel ranker (phase 4). L4 and the `lgbm_ranker_panel`
model are new capabilities and wait for the operator's OK per CLAUDE.md.

## Safety

No trading, settings, schema or pipeline change. The builder never writes the
database. No live snapshot is saved in this PR; the registered snapshot date
is 2026-12-31, run on the operator's machine.

## Documentation step

`docs/experiments/README.md` (link to the lab index), the new
`docs/experiments/lab_README.md` and study files. CLAUDE.md, AGENTS.md and
`docs/architecture/*.md` are unchanged in phase 0: nothing in the runtime
changes. Phase 2 updates `docs/architecture/execution.md`, `docs/RUNBOOK.md`
and the CLAUDE.md pipeline-steps line.

## Verification

Targeted: `tests/test_build_lab_universe.py`, `tests/test_scripts_bootstrap.py`.
Tier gate for a new script: those plus `make local-ci ARGS="--profile quick"`.
