# Lab sleeves C1, PR 2: safety stops (walkthrough)

Plan: `.claude/lab_sleeves_c1_implementation_plan.md` section 4 (approved 2026-11-27; operator
answers 5 "hold, stop orders, keep marking" and 8 "same-day current drawdowns"). Branch
`lab-sleeves-c1-pr2`, on top of PR 1 (#1534). **This PR places no order.**

## What changed

| File | Change |
|---|---|
| `execution/lab_safety_stops.py` (new) | The three stops (pure), the pause store (`insert_pause`, `read_pauses`, `unpause`, `rearm_since`), the evaluation log (`record_evaluation`, `read_evaluations`) and `trading_status()`, the flag PR 3's step reads. |
| `execution/lab_sleeve_store.py` | Two more tables on its own metadata: `lab_sleeve_pauses` (one row per pause; only `unpaused_*` are filled later) and `lab_stop_evaluations` (append-only). `table(key)` accessor. |
| `scripts/lab_sleeve_build.py` | `SleeveBuilder.evaluate_stops()` after the replay and marks: one evaluation per started sleeve, one pause + one push when a stop trips on a sleeve not already paused, one "not current" push per session with no mark. |
| `scripts/lab_scheduler.py` | `sleeves_paused` is pushed at high priority; docstring. |
| `scripts/lab_sleeves.py` (new) | Operator CLI: `--status [--json]`, `--unpause <sleeve> --actor ... --reason ...`. |
| `tests/test_lab_safety_stops.py` (new, 25 tests) | Boundaries, not-measured cases, re-arm, push once, the flag, the CLI. |
| `tests/_process_global_caches.py` | `execution.lab_sleeve_store:_TABLES` classified benign (a fixed schema memo; the inventory found it once the dict was filled with `.update`). |
| Docs | RUNBOOK §3.25 second addendum; `docs/architecture/execution.md`, `testing.md`; lab_README dated note; task tracker. |

## The stops (as coded)

Each from the sleeve's `since` (first fill, or the ET date of its latest un-pause):

1. `DD_t = N_t / max N_s - 1` on the last finished session; stops when below -0.25.
2. Treatment arms only: `DD_t(arm) - DD_t(primary control)` on the same session; stops below -0.15.
3. `std(r_live - r_replay, ddof=1) * sqrt(252)` over the last 20 consecutive replay sessions after
   the first fill, every one with a live return; stops above 0.05.

Exactly at a threshold passes (1e-12 rounding guard). Too few days, or a gap, is "not measured".

## Pause, un-pause, flag

- A trip inserts one pause row (the first tripped stop by the order above; the evidence lists all
  of them and every result) unless the sleeve has an open pause, and emits one `paused` event,
  which the scheduler pushes at high priority. The sleeve keeps being marked and evaluated.
- `scripts/lab_sleeves.py --unpause` fills the open row's `unpaused_at/by/reason`; the stops re-arm
  from that ET date.
- `trading_status()` is OK only if: the pause table reads; no open pause; a current evaluation
  (that session's mark existed) for the last finished session, unless the sleeve has not filled
  yet; and after an un-pause, the target being traded was signalled on or after it. Any read
  failure is a no.

## Verification (run this session, from `/home/user/wt-c1b`)

```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_lab_safety_stops.py tests/test_lab_sleeve_build.py
  tests/test_lab_sleeve_store.py tests/test_lab_eligibility.py tests/test_lab_scheduler.py
  tests/test_lab_scheduler_schedule.py tests/test_lab_registry.py tests/test_paper_lab_ledger.py
  tests/test_process_global_cache_isolation.py tests/test_offline_network_guard_pinned.py
  tests/test_no_missing_call_timeouts.py tests/test_measure_settings_census.py -n 8 -m "not network"
321 passed, 2 skipped in 36.25s
```

Quick gate: in the PR body. This PR edits `tests/_process_global_caches.py` (shared test
infrastructure), so CLAUDE.md asks for the full `make local-ci` before it merges.

## Defaults that change

None. No setting: the thresholds are pre-registered constants and the stops cannot be turned off.

## Disclosed, not done here

- **Tracking-error windows are calendar-consecutive.** One missing mark keeps that stop unmeasured
  for the next 20 sessions; that sleeve is also "not current" that night, so it does not trade then.
- **A pass that runs after the next session's 09:30 ET open** takes no mark (PR 1), so that day's
  evaluation is not current and the sleeves do not trade that day (fail closed, pushed once).
- **The control comparison after an un-pause** measures both drawdowns from the arm's re-arm day.
- **High-turnover L5 may trip the tracking-error stop without a bug** (intraday live fills vs the
  replay's close fills); not measurable until real fills exist. The threshold is unchanged.
- **Nothing reads `trading_status()` yet**: PR 3's `LabSleeveStep` will.
