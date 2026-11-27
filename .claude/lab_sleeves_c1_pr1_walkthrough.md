# Lab sleeves C1, PR 1: walkthrough

Plan: `.claude/lab_sleeves_c1_implementation_plan.md` (approved 2026-11-27; operator answers at the
top, recorded on main in `docs/experiments/lab_README.md` by #1533). Branch `lab-sleeves-c1`.

**This PR places no order.** It decides which lab arms will trade, builds their target books with
the backtest's own code, saves each signal day's universe, and records the replay twin and the
live NAV. The trading step (`LabSleeveStep`) is PR 3; the safety stops are PR 2.

## What changed

| File | Change |
|---|---|
| `execution/lab_eligibility.py` (new) | Gate-only eligibility, write-once per group under `OUTPUT_DIR/lab_sleeves/eligibility/`; shared controls (equal weight: AND of every gating read; random: AND of the monthly reads only); dates-move rule from the guard-log freeze date; `trading_sleeves()`. Files only; never imports `scripts`. |
| `execution/lab_files.py` (new) | `write_once` (same atomic algorithm as `lab_scheduler.write_once`), `replace_atomic`, `append_line`. |
| `execution/lab_sleeve_store.py` (new) | `lab_sleeve_marks`, `lab_replay_days` in the lab DB only, own `MetaData`, insert-if-absent. |
| `scripts/lab_sleeve_build.py` (new) | The builder: `family_schedules` (the backtest's builders), targets, universe snapshots, drift log, replay twin, marks; scheduler stage; CLI `--status`, `--run [--dry-run]`, `--rehearse DATE [--out] [--skip-l3]`. |
| `scripts/lab_scheduler.py` | `Scheduler.sleeve_stage` / `run_sleeve_stage()`, run last in `run_pass`; a stage failure is an error event, never a failed pass. Docstring updated. |
| `scripts/lab_backtest.py` | `lab_calendar(extra_sessions)`, `l1_universe()` (moved out of `run_l1`, same logic), `price_universe` / `l3_universe` take `extra_sessions` and `results_out`. Default calls are unchanged. |
| `validation/lab_books.py` | `pit_universe(results_out=)`; `build_l1_books` also returns `schedules`. |
| `validation/lab_quality.py` | `build_l3_books` also returns `schedules` (also with `coverage_only`, before any return). |
| Tests | `tests/test_lab_eligibility.py` (33), `tests/test_lab_sleeve_build.py` (31), `tests/test_lab_sleeve_store.py` (5). |
| Docs | lab_README dated note; RUNBOOK §3.25 addendum; `docs/architecture/execution.md`, `validation-and-signals.md`, `testing.md`; plan and task tracker. |

## How it works

1. **Eligibility.** For L1, L3, L5, L6 (the groups with a live builder), once a frozen read exists
   and the pass's last finished session is the one before the group's start, the group is decided
   once. Arms pass only on strict gate fields (`deployable is True`, `gate_basis ==
   LAB_GATE_BASIS`, no `error`, the read names the group). Holm and guard B are copied under
   `not_a_trading_condition` and decide nothing (operator answer 1).
2. **Targets.** On signal nights, for each trading sleeve, the family's bars load from the study's
   registered data start (same cache names as the reads), the next NYSE session is appended to the
   calendar with no price, and the backtest builder's schedule entry for that fill day is written
   once. Bars that do not end on the last session build nothing (a missing last bar would make the
   day before look like a month end). Earlier targets are re-derived; a difference is logged
   (`targets/drift.jsonl`) and pushed, never rewritten.
3. **Universe.** Each signal day's `UniverseResult` from `pit_universe` is saved once in
   `build_lab_universe.py`'s snapshot format.
4. **Replay twin + marks.** Once a sleeve has a fill day on or before the last session:
   `simulate_book` over its saved targets gives `lab_replay_days`; the lab ledger's positions at the
   as-traded close (only before the next 09:30 ET open) give `lab_sleeve_marks`.

## Verification (run this session, from `/home/user/wt-c1`)

Targeted tests:

```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_lab_eligibility.py tests/test_lab_sleeve_build.py
  tests/test_lab_sleeve_store.py tests/test_lab_backtest.py tests/test_lab_backtest_price_studies.py
  tests/test_lab_backtest_coverage_studies.py tests/test_lab_backtest_guard_inputs.py
  tests/test_lab_backtest_lottery.py tests/test_lab_books.py tests/test_lab_quality.py
  tests/test_lab_price_books.py tests/test_lab_scheduler.py tests/test_lab_scheduler_schedule.py
  tests/test_lab_guards.py tests/test_lab_registry.py tests/test_paper_lab_ledger.py
  tests/test_build_lab_universe.py tests/test_process_global_cache_isolation.py
  tests/test_offline_network_guard_pinned.py tests/test_no_missing_call_timeouts.py
  tests/test_measure_settings_census.py -n 8 -m "not network"
457 passed, 2 skipped in 46.17s
```

Quick gate: see the PR body (`scripts/local_ci.py --profile quick` table).

## Defaults that change

None. No new setting in this PR (`LAB_SLEEVES_ENABLED` and `PAPER_LAB_MAX_ORDER_RATE_PER_MIN` come
with the step in PR 3). The scheduler pass now also runs the sleeve stage; before any group is
decided it reads a few files and fetches nothing.

## Disclosed, not done here

- **No live run.** The builder has not been run against real FMP bars in this session (no
  credentials here). The operator should run `--rehearse 2026-11-30 --skip-l3` on the live machine
  and read the summary before 2026-12-31.
- **L3 live** loads EDGAR facts (`lab_backtest.load_edgar_facts`, SEC throttle) and
  `fundamentals_history` on quarterly signal nights; it is tested on synthetic inputs only.
- **Bars refetch.** A signal night loads the full history (from 2005 or 2009) through the reads'
  cache; the first such night after a cache miss refetches all candidates (about 2,700 FMP calls).
  The replay/marks bars are a small recent fetch of the held and target names only.
- **`write_once` is duplicated** in `execution/lab_files.py` (same algorithm as
  `scripts/lab_scheduler.py::write_once`), so `execution/` code need not import `scripts`.
- **A replay day is written once**, from that night's bars; a later vendor revision of adjusted
  closes is not re-applied to old rows.
- **A shared control's random draw** for the live sleeve is the price family's monthly
  `random_schedule`, the same draw L1's, L5's and L6's reads simulate on a given signal day.
