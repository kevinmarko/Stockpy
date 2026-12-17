# Lab wave-2 scoring guards (task tracker, 2026-12-17)

- [x] Read lab_README's 2026-12-08 amendments (and their correction), `lab_guards.py`, `lab_stats.py`, `lab_lottery.py`.
- [x] Plan (`.claude/lab_wave2_scoring_guards_implementation_plan.md`).
- [x] `lab_stats.alpha_vs_control_bootstrap` and `percentile_rank`.
- [x] `lab_lottery` wave-2 table (seed 2026121601, 200 draws, pinned by hash) and `wave2_lottery_guard`.
- [x] `lab_guards`: wave-2 family (m = 3), alpha-metric p, corrected bounds, measured/unavailable labels; runner attaches guards to wave-2 reads.
- [x] Tests in `test_lab_stats.py`, `test_lab_lottery.py`, `test_lab_guards.py`; existing guard consumers still green.
- [x] Docs: lab_README dated note, l9 dated line, architecture lines.
- [ ] `make local-ci ARGS="--profile quick"`; PR; merge after the next 02:30 ET lab pass.
- [ ] Later, per group and with the operator's go-ahead: the runner that builds the 200 books, each wave-2 group's books, scoreboard rows.
