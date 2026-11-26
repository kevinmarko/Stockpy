# Paper track record integrity: findings (2026-11)

Branch `paper-track-record-integrity`. Pinned by `tests/test_paper_track_record_integrity_e2e.py`.
The scenario is in that file's docstring; it runs offline on the root conftest's isolated
paper + `transactions_store` DB and its isolated rule-shadow DB.

## First pass (before any fix), measured 2026-11-25

Command: `.venv/bin/python -m pytest tests/test_paper_track_record_integrity_e2e.py -q -p no:cacheprovider`
Result: **14 passed, 1 failed.**

| # | Property | Result | Evidence (test) |
|---|---|---|---|
| 1 | `feature_freeze_status` counts only closed main_pipeline trades (no manual, hedge, untagged, sleeve, rule-arm or `EXCLUDED_TRADES`) | **PASS** | `test_freeze_count_is_only_closed_main_pipeline_trades`: `collect_status()` = 6 of the 8 pipeline rows; excluded = {(2, SPY) real row, (EEE) fixture row}; realized P&L = the 6 counted rows; open = [HHH]. `test_freeze_status_cli_json_reports_the_same_count`: `main(["--json"])` = 6. `test_orchestrator_model_count_agrees_with_the_freeze_count`: `main_orchestrator._model_paper_closed_count()` = 6. |
| 2 | Aggregate Kelly (`aggregate_kelly_lower_bound`) reads only allowlisted model trades entered on or after `KELLY_SAMPLE_START_DATE` | **PASS** | `test_aggregate_kelly_reads_only_model_trades_since_the_cutover`: (n_sample, n_model_all) = (5, 6). The 5 are the post-cutover pipeline trades minus EEE; AAA is history only; SPY and EEE never count. `test_model_trade_policy_sample_is_exactly_the_post_cutover_pipeline_trades`: the policy filter returns exactly BBB, DDD, CCC, DDD, BBB. |
| 3 | Per-strategy Kelly (`kelly_sizing_for_strategy` / `estimate_win_rate_and_payoff_per_strategy`) reads the same sample | **FAIL** | `test_per_strategy_kelly_reads_only_model_trades_since_the_cutover`: `estimate_win_rate_and_payoff_per_strategy(ts, "main_pipeline")` returned n = **7**, expected 5. The per-strategy path filters only `strategy == strategy_id`. It skips `execution/model_trade_policy.py`, so the pre-cutover AAA trade and the operator-excluded EEE trade both enter the sample. |
| 4 | No sleeve, rule-arm or shadow trade reaches `transactions_store`, the freeze count, Kelly or main_pipeline's risk context | **PASS** | `test_trades_ledger_holds_only_bridged_main_pipeline_trades`: the `trades` ledger holds only `main_pipeline` rows; every forward-test, module, rule-arm, manual, hedge and untagged close is `bridge_status='excluded'`. `test_shadow_legs_exist_only_in_their_own_ledger`: 3 shadow runs opened legs in `rule_shadow_legs` only; each run left `paper_closed_trades`, `paper_orders`, `paper_positions` and `trades` row counts unchanged. `test_main_pipeline_risk_context_excludes_every_sleeve`: the open book is {HHH pipeline, III module, JJJ manual}; main_pipeline's risk positions are {HHH, JJJ}. |
| 5 | P&L attribution per strategy_id adds up to account P&L | **PASS** | `test_pnl_per_strategy_adds_up_to_account_pnl`: for each of the 7 strategy ids, realized P&L = its own fill cash flows + its open cost basis and unrealized entry fees (to 1e-9). The sum equals the account's cash − start + open basis. Each bridged `trades` row's net-of-cost prices reproduce its paper `realized_pnl`. |
| 6 | A trade closed across a daemon restart is counted once | **PASS** | `test_close_across_a_restart_is_counted_once`: CCC opened before the restart and closed after it gives 1 paper row and 1 `trades` row. A retry with the same `client_order_id` is a no-op (1 order row). A new id on a flat position is refused. |
| 7 | A partially closed position counts correctly | **PASS** (semantics noted below) | `test_partial_close_counts_each_slice_once_with_the_full_round_trip_pnl`: DDD 10 closed as 4 + 6 gives 2 rows with the same entry_ts. Entry fee split 40/60, each slice carries its own exit fee, and the slices sum to the exact round trip (31.00). 2 `trades` rows. |
| 8 | A same-day re-entry on the same symbol is not merged with the earlier trade | **PASS** | `test_same_day_reentry_is_a_separate_trade`: BBB 15:00 → 18:00 and BBB 19:00 → next day give 2 rows, each with its own entry_ts, entry price, qty and P&L. Same-symbol module and manual BBB trades stay separate. The Kelly ledger has 2 rows, and the shadow ledger opened a separate leg set (A/B/C) for each entry. |

Mutation checks (each reverted): dropping the freeze count's `EXCLUDED_TRADES` filter fails 2
freeze tests; a risk filter that keeps every position fails the risk-context test; letting
module sleeves through the bridge fails the ledger, per-strategy and re-entry tests. Aggregate
Kelly stays correct under that last mutation, because its read-side `filter_model_trades` is a
second layer of defence.

### Note on property 7 (partial closes)

The track record counts **close events** (`paper_closed_trades` rows), so a position closed in
two slices counts 2 and gives Kelly 2 return samples. This is consistent across the freeze count,
`_model_paper_closed_count` and Kelly. Today it cannot change the live count: main_pipeline always
sells its whole held quantity (`main_orchestrator.py`, `sell_qty = abs(open_symbols[symbol])`),
and `FMPPaperBroker` never part-fills. Counting round trips instead would be an operator decision,
reported as an operator item rather than changed here.

### Refactor made to pin property 4

`main_orchestrator` built `RiskContext.open_positions` with an inline filter that tests copied by
hand. It now calls `execution/module_sleeve_ids.py::main_pipeline_risk_positions`, the same filter
under a name. Behaviour is unchanged; `test_orchestrator_builds_its_risk_context_with_the_shared_filter`
pins the call site.

## After the fix, measured 2026-11-25

Command: `.venv/bin/python -m pytest tests/test_paper_track_record_integrity_e2e.py -q -p no:cacheprovider`
Result: **15 passed, 0 failed.**

| # | Property | Result |
|---|---|---|
| 1 | Freeze count = closed main_pipeline trades only | PASS (unchanged: 6 on the fixture, before and after) |
| 2 | Aggregate Kelly sample | PASS (unchanged: n_sample 5, n_model_all 6) |
| 3 | Per-strategy Kelly sample | **PASS after fix**: n = 5 (was 7); cold-start scale-in 5/30; sleeve and manual ids have 0 evidence |
| 4 | Isolation of sleeves, rule arms, shadow legs, manual, hedge | PASS |
| 5 | P&L attribution adds up | PASS |
| 6 | Close across a restart counted once | PASS |
| 7 | Partial close | PASS (close-event semantics, see the note above) |
| 8 | Same-day re-entry not merged | PASS |

Fix: `sizing/kelly.py::_per_strategy_model_sample`, which applies the `execution/model_trade_policy.py`
rule and the `KELLY_SAMPLE_START_DATE` cut. Write-up:
`docs/known_issues/per_strategy_kelly_sample_bypassed_model_policy_2026_11.md`.
Regression: `tests/test_kelly_per_strategy.py::TestModelEvidenceOnly`. All 4 tests, plus the e2e
per-strategy test, fail on the pre-fix `sizing/kelly.py` (checked by swapping the old file in) and
pass after.

**Live impact.** The live paper track record count is unchanged, because `feature_freeze_status`
does not read Kelly. The live Kelly sample is unchanged too: no production caller passes a
`strategy_id`, so production sizing always takes the aggregate path. On the fixture the
per-strategy sample drops from 7 to 5.

## Operator items (not changed here)

1. **Partial-close counting semantics.** The track record and Kelly count close events, not round
   trips, so a 2-slice close counts 2. That is unreachable for main_pipeline today, which always
   sells its whole held quantity. Decide whether the 50-trade target should count round trips
   before any partial-exit rule (e.g. a TRIM) is added to the pipeline.
2. **Freeze count and option contracts.** `feature_freeze_status.pipeline_owned` does not drop
   option-contract symbols, though Kelly's policy does. main_pipeline trades no options today, so
   nothing differs; it only matters if the pipeline ever books an option under `main_pipeline`.

## Follow-up (2026-11-26, branch `track-record-followups`), re-checked against main b2406cd

1. **Partial-close counting: resolved on main.** #1481 and #1483 count one position round trip
   once (`model_trade_policy.merge_round_trips`, `partial_close` tag), with exclusion per round trip.
   Nothing left to do.
2. **Option contracts: fixed (latent).** The freeze count and `_model_paper_closed_count` now drop
   option symbols, as Kelly does. See `docs/known_issues/track_record_count_kept_option_contracts_2026_11.md`
   and `test_main_pipeline_option_contract_counts_nowhere` (fails before: 6 vs 5).
3. **`tests/test_forecast_backfill.py`'s 6 failures: resolved on main.** 55 passed on b2406cd.
