# Track record follow-ups (2026-11-26): implementation plan

Asked by the coordinating session (relaying the operator): re-check #1445's open items against main
b2406cd, fix the code ones still real in one small draft PR, and report the operator-only ones.

1. Partial-close counting: re-check only. Resolved by #1481/#1483 (one round trip = one trade).
2. Option contracts in the track record count: fix. `feature_freeze_status` and
   `main_orchestrator._model_paper_closed_count` drop option symbols with
   `model_trade_policy._is_option_symbol`, Kelly's own rule. Regression test in the e2e file.
3. `test_forecast_backfill.py` failures: re-check only. 55/55 pass on main.

Docs: `docs/known_issues/track_record_count_kept_option_contracts_2026_11.md` + README row; the
CLAUDE.md/AGENTS.md track-record bullet; the findings file's follow-up section.
Verification: targeted tests, then `scripts/local_ci.py --profile quick`.
