# Paper late split: fee refund + unmatched-close exclusion (walkthrough)

Operator decisions 2026-11-26 (relayed by the coordinating session). Plan:
`.claude/paper_split_fee_refund_oversell_exclusion_implementation_plan.md`. Write-up:
`docs/known_issues/paper_corporate_actions_2026_11.md`, "Operator decisions 2026-11-26 (2)".

## What changed

* `data/paper_account_store.py`
  * `_correct_old_basis_closes`: an oversold close (missed reverse split) refunds the exit fee
    on the phantom shares, `commission x excess / booked`; `commission`, cash and P&L follow;
    per-close `old_commission` / `new_commission` / `fee_refund` / `fee_refund_unrecorded` (in
    the split event's `detail_json`). Unusable recorded fee -> no refund, WARNING.
  * `_apply_split_to_strategy`: effect notes `oversold_fees_refunded=`, `oversold_fee_unrecorded`,
    and, for an unmatched replay, `unverified_closes_excluded=N` via `_mark_unverified_closes`.
  * New table `paper_trade_exclusions` (`PaperTradeExclusion`), `unverified_closes()`,
    `resolve_unverified_close(trade_id, resolution)`.
  * `get_full_closed_trades`: attaches `unverified_reason` (marked rows) or
    `unverified_markers_unreadable` (every row, when unreadable).
* `execution/model_trade_policy.py`: `read_unverified_closes` (`paper` / `bridged` key; `{}` for
  a missing table; `UnverifiedMarkersUnreadable` otherwise), `unverified_reason`,
  `row_exclusion_reason`, `UNVERIFIED_MARKERS_UNREADABLE`; `filter_model_trades` and
  `excluded_round_trip_flags` exclude a row with an `unverified_reason` (round trip included).
* `transactions_store.py::closed_trades_df` (+ `_with_unverified_reasons`): `unverified_reason`
  for bridged rows of marked closes; unreadable -> the sentinel on every row (Kelly fails closed).
  The frame is unchanged when nothing is marked.
* `main_orchestrator._model_paper_closed_count_from`: subtracts unverified round trips; an
  unreadable marker table raises (no probe that cycle).
* `scripts/feature_freeze_status.py`: `_exclusion_reason` reads `unverified_reason`; summary key
  `exclusions_unreadable` + printed warning.
* `pilots/paper_outcomes.py`, `pilots/experiments.py::_closed_rows`,
  `observability/trade_postmortem.py`: attach / disclose the same way.

## Unreadable markers: the choice

The table missing means no marker was ever written (the writer creates it with `create_all`), so
the rows count as before. The table present but unreadable is split by what the reader does:
sizing and gates fail closed (CONSTRAINT #6: Kelly could otherwise size real money off a
fabricated oversell gain; the probe gate's contract is already "raise -> no probe"); reports
count and disclose (the existing `EXCLUSIONS_UNREADABLE` pattern), so the track record never
silently drops to zero either. Nothing is silent in either branch.

## Measured (tests)

* 100 @ $10 (entry fee $3), 1:10 missed, sold "100" @ $100 with a $5 exit fee: cash
  $99,992.00 -> $99,996.50, commission $5 -> $0.50, P&L -$8.00 -> -$3.50, Kelly row net exit
  $99.65. Short mirror: cash ends cash0 - $0.50.
* Unmatched oversell (order history 99 vs close 100): freeze / probe / paper outcomes / Kelly
  2/2/2/2 -> 1/1/1/1 after the split, back to 2/2/2/2 after `resolve_unverified_close`.

## Verification

* New tests against origin/main's code (`git archive origin/main` + these three test files):
  22 of 22 fail (`TestSplitFeeRefundAndUnverified` 7, the randomized agreement test 12 seeds,
  `TestUnverifiedCloses` 3). On this branch: 22 passed.
* Every test file importing a touched module (244 files): 8503 passed, 8 skipped.
* `scripts/local_ci.py --profile quick`: lint, webapp-typecheck, webapp-test, webapp-build,
  bandit PASS; ml-audit / ml-lookahead SKIPPED (no watched path changed).
