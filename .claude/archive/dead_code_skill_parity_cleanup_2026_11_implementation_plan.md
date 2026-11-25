# Plan: Track 2c: skill parity, dead-code/fossil removal, known-issues index (2026-11-20)

Part of the approved "fix the open known issues" plan (Track 2, items 5, 9, 10). Removing code and fixing docs, both allowed
under the feature freeze; the operator approved the dead-code removal explicitly ("yeah lets get rid of the dead code").

| # | Item | Change | Proof |
|---|---|---|---|
| 5 | `.agents/skills/agentic-discovery/SKILL.md` lacked the "never in the unattended cycle" block its `.claude` twin has | Synced the block; `tests/test_skill_directory_parity.py` extended from a hand-picked subset to all 10 shared skills (HTML preamble stripped) | Parity test fails on the old `.agents` copy |
| 9a | `RunContext.build_universe_fn`: a required field nothing read (the universe comes from `pipeline/advisory_inputs.build_universe_detailed()`) | Field removed from `pipeline/context.py`; the two lambda stubs in `main_orchestrator.py`, one in `scripts/scoring_parity_diff.py`, one in `Gravity AI Review Suite.py` and 23 test constructions removed | Existing suites green; no remaining reference outside `legacy/` and dated docs |
| 9b | `Gravity_Verification_Report.json`: a 2026-06 fossil kept by a `.gitignore` negation, read as a fallback by `diagnostics_and_visuals.generate_html_report` and `scripts/bug_hunter.run_gravity_audit`, so a months-old audit could appear as this cycle's | File, negation and both fallback readers deleted; the report now shows the existing honest "payload missing" warning stub | Existing report/bug-hunter tests green |
| 10 | Stale known-issues README rows and 5 unindexed write-ups | Rows corrected (scoring_path, fred, state_snapshot, paper_trade_strategy_id, #1178 "closed without merging", paper-losses row now names #1236), 5 missing write-ups indexed | Doc-link tests green |

## Docs
`docs/known_issues/README.md` (+2 write-ups), `docs/architecture/orchestration-entrypoints.md`.
