# Lab sleeves C1, PR 3: `LabSleeveStep` (walkthrough)

Plan: `.claude/lab_sleeves_c1_implementation_plan.md` section 3 (approved 2026-11-27; operator
answers 1, 5 and 6). Branch `lab-sleeves-c1-pr3`, stacked on PR 2 (`15865f10`). **This PR places
paper orders on the separate paper-lab ledger, from 2027-01-04 only.** No real money, no Robinhood,
no queue, no `DANGEROUS_KEYS` change.

## What changed

| File | Change |
|---|---|
| `execution/lab_sleeves.py` (new) | `run_lab_sleeves`: gates, per-fill-day frozen plans, `target - held` orders, lab risk gate and pacer, status files, preview. Also `CADENCE` and `is_signal_day` (the builder now uses this one). |
| `pipeline/production_steps.py` | `LabSleeveStep` (skips synthetic/abandoned/forced-account cycles; `may_persist` passed down; timeout sets a stop event). |
| `main_orchestrator.py` | `LabSleeveStep()` after `RuleArmSleeveStep()`, before `StateSnapshotStep()`. |
| `settings.py` | `LAB_SLEEVES_ENABLED` (default true), `PAPER_LAB_MAX_ORDER_RATE_PER_MIN` (default 60, 1..600). |
| `shared/env_io.py` | Both keys in `ALLOWED_KEYS`; also `LAB_COVERAGE_COOLING_DAYS`, which #1531 left unclassified (`tests/test_gui_env_io.py::test_every_settings_field_is_classified` failed on main without it). |
| `api/pilots_api.py` | Both keys in the Paper Broker screen's "Paper-lab ledger" group. |
| `webapp/src/api/mock.ts` | The whole "Paper-lab ledger" group (the mock had none of its four existing keys) plus the two new ones. |
| `scripts/lab_sleeves.py` | `--preview`. |
| `scripts/lab_sleeve_build.py` | `is_signal_day` delegates to `execution/lab_sleeves.py`. |
| `CLAUDE.md` / `AGENTS.md` | Step list adds `LabSleeveStep` (`PaperCorporateActionsStep` was already listed on main). AGENTS.md mirrored with the repo's own `.claude/hooks/sync_agent_docs.sh`. |
| `docs/settings_field_census.{json,md}`, `docs/settings_liveness.json` | Regenerated (`--write`). Both new keys are `live_safe`. |
| Tests | `tests/test_lab_sleeves.py` (new, 29); step-list pins in `tests/test_orchestrator_daemon.py` and `tests/test_cycle_steps_record.py` (11 -> 12 steps). No `conftest.py` or `tests/_*.py` change. |
| Docs | `docs/architecture/execution.md`, `testing.md`; RUNBOOK §3.25 third addendum; lab_README dated note; task tracker. |

## How a fill day goes

1. The 02:30 pass (PR 1) wrote the targets; PR 2's stops are current or the sleeve has not filled.
2. First regular-hours cycle on the fill day: per sleeve, `trading_status(sleeve, last_session,
   first_fill, signal_day=<the target's>)`; if OK, the plan is frozen (NAV, quotes, target qty).
3. That cycle and the next send `target - held`, sells first, paced at 60/min, each through
   `OrderManager` (kill switch, lab `RiskContext`, deterministic client order id).
4. When nothing is left the plan is `done`; the book drifts until the next fill day.

## Defaults that change

- **`LAB_SLEEVES_ENABLED` = true (new):** from 2027-01-04 the daemon places paper orders on the lab
  ledger for every eligible lab sleeve. Before then it orders nothing.
- **`PAPER_LAB_MAX_ORDER_RATE_PER_MIN` = 60 (new):** the lab gate's own rate. The main
  `MAX_ORDER_RATE_PER_MIN` (10) is unchanged.
- `LAB_COVERAGE_COOLING_DAYS` becomes GUI-writable (it was unclassified); its value is unchanged.

## Disclosed, not done here

- **A split during an unfinished plan:** the frozen target quantities are pre-split, so a split
  between plan and completion would make the next cycles trade toward stale quantities. Rare
  (a plan normally finishes on its fill day); not handled.
- **Fills are intraday at the live quote; the replay twin fills at the close.** Expected; it is what
  the fidelity read and the tracking-error stop measure.
- **The 2027-01-04 volume (about 950 orders)** spreads over the first regular-hours cycles at
  60/min with hourly cycles; the step defers what its deadline does not reach.
- **Preview** opens the lab broker for live quotes (FMP), so it needs the operator's machine.
- **No webapp screen** shows the plans yet; `lab_sleeves_status.json` and `--status` do.
