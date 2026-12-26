# Bar-store price-jump warning: task tracker

- [x] Operator approval of the plan (2026-12-26)
- [x] `data/eod_jump_check.py` and its tests
- [x] Bar-store hook, tables, alert and `jump-report`
- [x] Lab sleeve wording; matmul flags in `simulate_book`
- [x] Docs (FMP_INTEGRATION §33, RUNBOOK §3.35, architecture, known issue, lab note)
- [ ] Two independent reviews, findings fixed (outcomes in the walkthrough)
- [ ] Quick gate
- [ ] After deployment on the Mac mini: `jump-report --all` once the first lab pass has run; expect about 35 liquid cases
      or slightly fewer, a silent baseline and under about 35 s of added time
