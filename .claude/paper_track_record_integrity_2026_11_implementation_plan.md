# Paper track record integrity (2026-11): implementation plan

Branch `paper-track-record-integrity`. The operator approved the brief as the plan (coordinated
improvement wave, 2026-11-25), so plan mode was skipped. This file records that plan.

## Goal

Prove end to end, offline, that the paper track record (`scripts/feature_freeze_status.py`) and
Kelly's sample (`sizing/kelly.py`, through `execution/model_trade_policy.py`) contain exactly the
trades they should. Fix whatever does not hold.

## Fixture (tests/test_paper_track_record_integrity_e2e.py)

- The root conftest isolates the paper and `transactions_store` DB (one per-test temp file) and
  the rule-shadow DB. Bare `PaperAccountStore()` / `TransactionsStore()` / `RuleShadowStore()`
  calls land there. The same goes for `feature_freeze_status.collect_status()`'s default
  read-only store.
- A controllable clock (`data.paper_account_store.datetime`) lets the simulated cycles land on
  real dates: two pre-cutover closes (2026-09-29 → 10-01), then cycles on 2026-11-24 (Tue) and
  2026-11-25 (Wed), after `KELLY_SAMPLE_START_DATE` (2026-11-17) and the S2 study start.
- All fills go through `PaperAccountStore.apply_fill`, the one write path every paper broker
  uses, with the real id constructors (`sleeve_id`, `module_sleeve_id`, `rule_arm_id`). Shadow
  legs come from the real `execution/rule_shadow.py::run_rule_shadow` on the real paper store.
- Trades: main_pipeline (pre- and post-cutover), forward-test sleeve, module sleeve, rule-arm
  sleeve, Manual Trade, Delta Hedge, untagged, the real `EXCLUDED_TRADES` SPY row (trade #2) and
  a fixture-only excluded row added after its close (the realistic order). Also a restart
  between open and close, a partial close, and a same-day re-entry.

## Properties asserted (PASS/FAIL recorded in the findings file)

1. The freeze count (`collect_status`, `main --json`) counts only closed main_pipeline trades.
2. Aggregate Kelly reads only allowlisted model trades entered on or after the cutover.
3. Per-strategy Kelly (`kelly_sizing_for_strategy`) does the same.
4. Sleeve, rule-arm, shadow, manual and hedge trades never reach `transactions_store`, the freeze
   count, Kelly or main_pipeline's risk context.
5. P&L per strategy_id adds up to the account's P&L (a cash identity).
6. A close across a restart is counted once.
7. A partial close counts correctly.
8. A same-day re-entry is not merged with the earlier trade.

## Fix policy

Each FAIL gets a fix, a regression test that fails before and passes after, a
`docs/known_issues/` write-up with a README row, and a PR note on whether the live paper count
or Kelly sample changes, and in which direction.

## Documentation step

- `.claude/paper_track_record_integrity_2026_11_findings.md` (first pass committed before fixes).
- `docs/known_issues/<slug>.md` plus a `docs/known_issues/README.md` row for each FAIL.
- `sizing/kelly.py` module docstring if the per-strategy path changes.
- CLAUDE.md/AGENTS.md: the sizing bullet if the per-strategy path's contract changes (mirrored).

## Off-limits (reported as operator items, not changed)

The Robinhood queue (`execution/queue_builder.py`), `execution/agentic_*.py`, risk-gate and
kill-switch decisions, `DANGEROUS_KEYS` semantics, real-money setting defaults.

## Verification

Targeted tests for every touched module, then `.venv/bin/python scripts/local_ci.py --profile quick`.
