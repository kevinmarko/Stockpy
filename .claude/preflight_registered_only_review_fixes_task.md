# Preflight registered-only review fixes: task tracker

- [x] Empty or unimportable registry FAILs ("strategy registry unavailable (...)") instead of passing (review finding 1)
- [x] PASS message reports judged registered reports and ignored unregistered files separately (finding 2)
- [x] Corrupt archived summary skipped; corrupt registered summary reported once as "could not parse" (finding 3)
- [x] Missing `strategy_id` falls back to the file name minus `_validation_summary.json`; non-dict JSON is a parse failure (finding 4)
- [x] Registry-import fallback logs at WARNING and adds a visible problem (finding 5)
- [x] `docs/HOW_TO_GUIDE.md`, `docs/RUNBOOK.md`, `deploy/crontab.txt` rewritten for registered-only semantics and the `refresh_validations --strategies <name>` remedy (finding 6)
- [x] Tests: `run_checks` passes `registered_only=True`; empty-registry and fallback paths covered (finding 7)
- [x] 2026-11-15 re-run tables use measured 2026-09-26 values from `reports/history/*_validation_history.jsonl` (finding 8)
- [x] `registered_only` defaults to True; False keeps the all-files behavior (finding 9)
- [x] Re-run write-ups moved inside each signal doc's "Backtest Validation" section as `###` subsections (finding 10)
- [x] PR artifacts: implementation plan, task tracker and walkthrough under `.claude/` (finding 11)
- [x] Documentation-update step: HOW_TO_GUIDE, RUNBOOK, crontab, fix log, three signal docs
- [x] Verification (make local-ci / targeted tests) — results in walkthrough
