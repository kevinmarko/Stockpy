# Implementation plan: eod-mismatch-alert-newest-only

Approved by the operator in chat (2026-12-13, "Yes" to the proposal below).

- Problem: `data/eod_bar_store.py::_alert_on_mismatch_rate` counts every mismatch, including rule 1's
  expected newest-bar revisions (~99% of mismatches 2026-12-06..12), so it fires every night (28-69%).
- Change: count only mismatches beyond the newest bar (action != `upsert_newest`, i.e. full refetches) in a
  new `_JobContext.history_revised`; alert on that rate; keep `eod_compare_log` and `status` raw; text
  `status` also prints the 7-day pattern counts.
- Tests: new tests in `tests/test_eod_bar_store.py`; the existing alert test must still pass.
- Added after the 5-agent review: newest-bar revision size logged per job; one-bar overlap with older bars
  is a full refetch; `status` returns `mismatch_actions`.
- Docs: new `docs/known_issues/eod_mismatch_alert_counts_newest_bar_2026_12.md` + README row;
  `docs/FMP_INTEGRATION.md` overlap-rules paragraph; `docs/RUNBOOK.md` first-week mismatch review. No
  CLAUDE.md change, no settings, no default changes.
- Gate: targeted tests + `make local-ci ARGS="--profile quick"`. Deploy rides the pending daemon restart.
