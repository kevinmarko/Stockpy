# Round-trip follow-up (#1481 review): walkthrough

Plan: `.claude/round_trip_followup_implementation_plan.md`. Tests: `tests/test_round_trip_followup.py`.

## What a reader now sees
- **Operator excludes one close of a split exit.** Example: partial close id 1 (P&L 80), final
  close id 2 (P&L 120), and only id 1 is in `EXCLUDED_TRADES`. The freeze count, the probe gate
  (`main_orchestrator._model_paper_closed_count`) and Kelly's sample all drop the whole round trip.
  The freeze JSON lists both rows as excluded, and the second row's reason is suffixed
  "(same position round trip)". Before, the freeze count and probe gate counted one trade with
  P&L 120.
- **Untagged legacy rows that share a key are unchanged.** They are not a merged round trip, so an
  exclusion still matches one row (`tests/test_model_trade_policy.py::test_paper_ledger_requires_trade_id_match`
  is unmodified and passes).
- **Kelly pace:** `n_sample` is the merged count (12 positions × 3 closes → 12, which equals
  `aggregate_kelly_lower_bound`'s n).
- **Edge Ratio scoring:** one trade per round trip toward the minimum and lookback. The merged row
  carries the last close's `exit_ts`, so no lookahead is added. This changes live queue ranking only
  when bridged paper partial closes exist (live DB: 0 as of 2026-11-25).
- **Failed `partial_close` ALTER** (e.g. "database is locked"): a WARNING is logged, closes still
  write (untagged), and nothing fails.
  - Two snags along the way: the ORM sent the unset column as NULL, which needed `FetchedValue` +
    `eager_defaults=False`.
  - An engine-level `inspect()` rolled back the open fill on a StaticPool engine, so the probe uses
    `session.connection()`.
- **Capped exit later filled with ADV unknown:** the stuck-exit entry clears.

## Verification
- `tests/test_round_trip_followup.py`: 6 passed.
- Targeted (batch3, track-record e2e, freeze, kelly*, model_trade_policy, evaluation_engine*,
  advisory_inputs*, fmp_paper_broker*, paper_account_store*): 806 passed.
- Every test file importing a changed module (208 files, `-m "not network"`): 7614 passed, 1 failed.
  The failure was `test_execute_broker_orders.py::test_cold_start_count_subtracts_operator_excluded_trades`,
  whose minimal table has no `side` column. Fixed by selecting `side` / `partial_close` only when
  present; rerun green (168 passed with the core files).
- `make local-ci ARGS="--profile quick"`: all steps PASS (lint, webapp-typecheck/test/build, bandit,
  ml-audit, ml-lookahead).

Defaults changed: none. Live effect: none expected (no partial closes in the live DB, and the
exclusion rule only widens for merged positions); the live freeze count was 32.
