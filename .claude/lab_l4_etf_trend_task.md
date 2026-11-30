# Lab L4: ETF trend vs 60/40, task tracker

- [x] Worktree `lab-l4-etf-trend` from `origin/main`
- [x] Read lab_README, l4_etf_trend.md and the lab code end to end
- [x] Register L4 (registry, status line, dated notes in l4_etf_trend.md and lab_README.md)
- [x] `validation/lab_etf_trend.py`: rules, schedules, coverage, books, exploratory
- [x] `scripts/lab_backtest.py --study l4` (coverage pass, read, gate, guard B input)
- [x] Scheduler, eligibility, sleeve builder and trading-step cadence wiring
- [x] Tests: books + lookahead (mutation-checked), runner, sleeve builder; pins updated
- [x] Docs: architecture (validation-and-signals, testing), webapp mock string
- [x] Targeted tests (every test file importing a changed module)
- [x] `scripts/local_ci.py --profile quick`
- [ ] Operator: the real backtest runs on the Mac (no FMP here); see the walkthrough
- [ ] Operator questions in the walkthrough (guard B for an ETF group)

## Second pass (2026-11-30): rebase, operator decisions, review fixes

- [x] Rebase onto `origin/main` (#1561 `_REGISTERED_*`, #1572 scoreboard); conflicts in
      `execution/lab_registry.py` and `docs/experiments/lab_README.md` resolved
- [x] Decision 1: guard B = 20 seeded random in/out rules, L9's bar kept exactly
- [x] Decision 2: risk-matched 60/40 control (backtest and paper), unscaled 60/40 secondary,
      lookahead perturbation test (mutation-checked)
- [x] Decision 3: start = first NYSE session after the read (`DAY_AFTER_FREEZE_GROUPS`), first
      fill and moved reads in the eligibility record; registry and scoreboard keep the
      December-freeze dates
- [x] Review fixes lr001, lr002, lr003, lr014, lr015, lr017, lr041 (each with a regression test
      proven by mutation); lr016 and lr040 recorded (walkthrough)
- [x] Dated notes before any read: l4_etf_trend.md (second 2026-11-30 note), lab_README.md
- [x] Targeted tests and `scripts/local_ci.py --profile quick`
- [ ] Operator: the questions in the walkthrough's second-pass section
- [ ] Merge only after tonight's 02:30 ET pass and once
      `lab_sleeves/eligibility/control_equal_weight.json` exists on the Mac (held PR, draft)
