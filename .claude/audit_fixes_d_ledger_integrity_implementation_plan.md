# Audit fixes D: ledger and cycle integrity - implementation plan

Six verified findings (brief: API wiring audit, group D). Runtime tier ("Everything else"), so a PR with the quick local-ci gate. No defaults change; live effect none today (DRY_RUN false, S5 keys off).

| # | Finding | Change | Files |
|---|---------|--------|-------|
| 1 | w224 daemon ignores `settings.DRY_RUN` | `effective_dry_run` property passed to `_main_body` each cycle; `status()["dry_run"]`; `/status` echoes it | `desktop/daemon_runtime.py`, `api/control_api.py` |
| 2 | w056/w175 reset keeps dividend effects | delete effects + exit state in the reset transaction; keep exactly-once markers (reasoned in the known-issue doc) | `data/paper_account_store.py` |
| 3 | w033 manual rows pollute readers | `filter_model_trades` in `calibration_curve`, `evaluate_portfolio` (`model_trades_only`), advisory excursion input | `evaluation_engine.py`, `pipeline/advisory_inputs.py`, `pilots/retrospective_composer.py`, `investyo_mcp_server.py` (docstring) |
| 4 | w150 meta bootstrap never unregisters | unregister managed ids that did not pass, after the loads; also when disabled | `ml/meta_bootstrap.py` |
| 5 | w217 S5 keys not matched/disclosed | disclose trailing/time stop (+ flat probe); block `deployable` while S5 exits active; ALLOWED_KEYS guard test | `execution/validation_owner.py` |
| 6 | w253 failed refresh reported ok | `allow_stale_fallback` keyword; worker passes False | `data/robinhood_portfolio.py`, `data/robinhood_login_worker.py` |

Documentation: `docs/known_issues/audit_group_d_ledger_integrity_2026_11.md` (+ README row); one sentence each in `docs/architecture/{data-layer,execution,ml-and-reports,simulation-eval-reporting,webapp-and-gui}.md`. CLAUDE.md untouched (no rule, command or top-level fact changed).

Verification: new `tests/test_audit_group_d_*.py` (each fails on the old code), the touched modules' test files and their importers, then `make local-ci ARGS="--profile quick"`.
