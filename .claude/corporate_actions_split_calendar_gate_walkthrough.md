# Walkthrough: corporate actions split calendar gate (lab ledger only)

Plan: `.claude/corporate_actions_split_calendar_gate_implementation_plan.md` (lead amendment: lab only).

## What changed
- `execution/paper_corporate_actions.py`: `SplitCalendarView`, `_SplitCalendarGate` (conditions 2-7 of the
  plan; condition 1, calendar unknown, means no gate is built), `_build_gate`, `FetchMemo.holds_splits` /
  `.split_calendar`, runner kwargs `split_calendar` / `memo_holds_splits`, report fields
  `split_calendar_skipped` / `calendar_disagreements`. Calendar path writes the marker and runs dividends.
  A successful full check also upserts the full-check record (a failed record write is only a warning).
- `data/paper_account_store.py`: `PaperCorporateActionFullCheck`, `split_full_checks`, `mark_split_full_check`.
  Kept across `reset_account` like the check markers.
- `data/split_calendar.py::day_rows`; `pipeline/production_steps.py::_calendar_kwargs` used by `_run_lab` only.
- `settings.py` / `shared/env_io.py`: `PAPER_CA_SPLIT_CALENDAR_ENABLED` (default True).

## Lab ledger identification
Two layers: the step passes the calendar kwargs only in `_run_lab`; the runner builds the gate only when
`store.ledger == "lab"` (`LEDGER_LAB`). Tests: `test_step_passes_the_calendar_to_the_lab_run_only` (real step,
main/sleeves/lab ledgers) and `test_a_non_lab_store_ignores_a_supplied_calendar` / `test_main_and_sleeves_ledgers_never_use_the_gate`.

## Deviations from the plan text
- The runner kwarg is a provider `today -> SplitCalendarView | None` (the memo's method), not a view object.
- Real names: `corporate_action_applied` (as the plan said), `PaperAccountStore.ledger` property.
- Settings census/liveness artifacts are refreshed nightly on main, not by PRs, so they are not regenerated here.
