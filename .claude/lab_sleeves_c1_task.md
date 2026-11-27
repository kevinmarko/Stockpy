# Lab sleeves C1: task tracker

Plan: `.claude/lab_sleeves_c1_implementation_plan.md` (approved 2026-11-27 with the operator's answers).

## PR 1: eligibility, live target builder, universe snapshots, replay twin, marks (places nothing)
- [x] Merge origin/main (#1532 atomic write-once + exclusion snapshot, #1533 operator decisions)
- [x] Plan updated with the operator's answers; section 9 disagreements resolved
- [x] Behaviour-preserving hooks in the backtest code: `pit_universe(results_out=)`, `build_l1_books` /
      `build_l3_books` return `schedules`, `lab_backtest.l1_universe()`, `lab_calendar(extra_sessions)`
- [x] `execution/lab_files.py` (write-once, atomic)
- [x] `execution/lab_eligibility.py` (gate only, write-once, shared controls, dates-move rule)
- [x] `execution/lab_sleeve_store.py` (`lab_sleeve_marks`, `lab_replay_days`, lab DB only, own metadata)
- [x] `scripts/lab_sleeve_build.py` (scheduler stage + CLI `--status/--run/--rehearse`)
- [x] `scripts/lab_scheduler.py` runs the stage last (`run_sleeve_stage`)
- [x] Tests: eligibility, builder (parity + perturbation), store
- [x] Docs: lab_README dated note, RUNBOOK §3.25 addendum, execution.md, validation-and-signals.md, testing.md
- [x] Walkthrough `.claude/lab_sleeves_c1_pr1_walkthrough.md`
- [x] Merged as #1534

## PR 2: safety stops (places nothing; branch `lab-sleeves-c1-pr2`)
- [x] `execution/lab_safety_stops.py` (formulas, pause/evaluation stores, un-pause, `trading_status` flag)
- [x] `lab_sleeve_pauses` and `lab_stop_evaluations` tables (lab DB, `lab_sleeve_store`'s own metadata)
- [x] Nightly evaluation in the builder stage (`SleeveBuilder.evaluate_stops`); pause pushed at high priority
- [x] `scripts/lab_sleeves.py --status / --unpause`
- [x] Tests (`tests/test_lab_safety_stops.py`), docs (RUNBOOK §3.25 addendum, execution.md, testing.md,
      lab_README note), walkthrough `.claude/lab_sleeves_c1_pr2_walkthrough.md`
- [x] Committed `15865f10` (the coordinator runs the full gate and merges)

## PR 3: LabSleeveStep (orders on the lab ledger from 2027-01-04; branch `lab-sleeves-c1-pr3`, stacked on PR 2)
- [x] `execution/lab_sleeves.py` (gates, frozen per-fill-day plans, target minus held, lab risk gate + pacer)
- [x] `LabSleeveStep` after `RuleArmSleeveStep`, before `StateSnapshotStep` (`main_orchestrator.py`)
- [x] Settings `LAB_SLEEVES_ENABLED` (true), `PAPER_LAB_MAX_ORDER_RATE_PER_MIN` (60): settings.py, env_io
      ALLOWED_KEYS, Paper Broker editor group, webapp mock (whole "Paper-lab ledger" group), census + liveness
- [x] `scripts/lab_sleeves.py --preview`
- [x] CLAUDE.md/AGENTS.md step list (PaperCorporateActionsStep was already listed on main)
- [x] Tests (`tests/test_lab_sleeves.py`; step-list pins updated), docs, walkthrough
- [ ] PR (not pushed in this session)
