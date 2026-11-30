# Lab PR 4: L7 and L8 books (implementation plan)

Goal: make lab studies L7 (post-earnings drift) and L8 (sector-neutral value) runnable end to end
like L1/L3/L5/L6: books, the gated backtest read, and live sleeve targets. Operator approval: build
out the whole paper lab (2026-11-30). Registration (study files, lab_README) is the spec.

## Steps
1. `validation/lab_events.py`: `L7BookParams`, `split_adjusted_close`, `event_surprises`,
   `top_surprise_flags`, `holding_intervals`, `event_schedule`, `l7_schedules`.
2. `validation/lab_value.py`: share-class screen (FMP market value cross-check, `mv_band` 1.25,
   `mv_max_age_days` 7; statuses `no_mv_check`, `mv_mismatch`), `round_count`,
   `group_banded_selection`, `l8_schedules`, `build_l8_books`.
3. `data/fmp_client.py::historical_market_cap` (windowed, raises on any failed window).
4. `scripts/lab_backtest.py`: `run_l7`, `run_l8`, `l7_event_inputs`, `fmp_fetch_market_caps`,
   `--mcap-cache`; `COVERAGE_ONLY_STUDIES = ()`; L8 coverage applies the screen.
5. `scripts/lab_scheduler.py`: `MORE_CACHES` (L8 market values); write the `"<group> frozen"`
   guard-log line at freeze time, independent of L9's window (coordinator's audit item).
6. Live: `execution/lab_eligibility.py::LIVE_GROUPS` += L7, L8; `execution/lab_sleeves.py`
   cadence `event` + L8 quarterly, `no_change` records; `scripts/lab_sleeve_build.py` families
   `l7`/`l8`, loaders, pre-event estimate snapshots, no-change records, rehearsal flag.
7. Tests (synthetic only): unit, lookahead perturbation per book, runner, parity, eligibility,
   scheduler, FMP wrapper.

## Documentation step
- Append-only dated notes (2026-11-30) in `docs/experiments/l7_earnings_drift.md`,
  `l8_value.md`, `lab_README.md`.
- `docs/architecture/validation-and-signals.md`, `execution.md`, `testing.md`.
- CLAUDE.md/AGENTS.md: no rule, command or top-level fact changes.

## Defaults changed
None of the settings. Behavior: after merge the nightly lab scheduler freezes L7's and L8's reads
automatically; if they pass the gate their paper sleeves get targets (paper only, lab ledger).

## Open questions for the operator (decided provisionally, flagged)
- L8 share-class method and its 1.25 factor / 7-day age.
- L7 "adjusted close" read as split-adjusted (not dividend-adjusted).
- L7 paper estimate snapshot instead of the `earnings_events` table.
