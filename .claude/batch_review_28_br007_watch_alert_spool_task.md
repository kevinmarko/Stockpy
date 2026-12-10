# Task tracker: batch review 28 br007 (watch alert spool)

- [x] Read CLAUDE.md, verify br007 against main (state saved before the background batch is pushed)
- [x] Operator decision: write-ahead spool + replay (not state-after-delivery, not a bigger flush window)
- [x] Plan approved: `.claude/batch_review_28_br007_watch_alert_spool_implementation_plan.md`
- [x] Tests first, seen failing on unfixed main: `TestBatchReview28Br007` (3 of 4 fail; the 4th is a regression guard), `tests/test_watch_alert_spool.py` (module missing), daemon start hook tests
- [x] `watch_alert_spool.py` (store), `watch_engine.py` (dispatcher spool_paths/template_only/in-flight set, `replay_spooled_alerts`, flush WARNING), `pipeline/agentic_queue.py` (replay + write-ahead under `commit_guard`), `desktop/daemon_runtime.py` (replay at `start()`), `conftest.py` (per-test spool isolation)
- [x] Docs: review-28 doc (br007 row, counts, footer `raised=12 fixed=12 open=0`), known_issues README, HOW_TO_GUIDE (section 14 + Symbol Watch Alerts), RUNBOOK, architecture/testing.md, module docstring, daemon comment
- [x] Targeted tests green (see the walkthrough for the exact run)
- [ ] `make local-ci ARGS="--profile quick"` table pasted in the PR
- [x] Real-process proof (dispatcher blocked, `kill -9`, restart, replay push): see the walkthrough
- [ ] Draft PR against `main`, subscribe to its activity. NOT merged: the operator merges.
