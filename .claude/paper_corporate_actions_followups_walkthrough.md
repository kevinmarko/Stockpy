# Paper corporate actions follow-ups — walkthrough

* `data/paper_account_store.py`
  * `_ca_events_after`, `_ca_candidates`, `_held_at_prior_close`: holdings from the order history
    (replace `_filled_after` / `_qty_at_prior_close`).
  * `_replay_split` (replaces `_rebase_split_through_fills`): basis at the prior close from a
    walk-back of the open position or from the first old-basis close; forward replay; returns
    the reductions and the final holding (also when the ledger shows it closed).
  * `_correct_old_basis_closes`: re-books matched post-ex closes; bridged rows reported.
  * `_apply_split_to_strategy`: one strategy's share; reinstates split shares when needed.
  * `apply_split(split_type=)`, `SPLIT_LIKE_TYPES`, `NOT_A_SPLIT_TYPES`.
  * `accrue_dividend` uses the same candidates/holding check; `corporate_action_watchlist`
    (first-order anchors, 45-day closed trades), `corporate_action_ledger_symbols`,
    `corporate_action_attention` (unmatched closes, Kelly rows, blank split types).
* `execution/paper_corporate_actions.py`: `SplitEvent.split_type`, dividends for recently
  closed symbols, alert items.
* Tests: `tests/test_paper_corporate_actions.py` (72).

Measured on fixtures (tests): stop-out case -$7,600 booked → close re-booked -$100 and
300 sh @ $25 reinstated; partial close case -$3,000 → $0; spin-off CTVA-like 1333:200 not applied.
