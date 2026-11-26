# Paper late split: fee refund on phantom shares + unmatched-close exclusion (plan)

Branch `paper-split-fee-refund-oversell-exclusion` (from `origin/main` @ `4e71d3b6`).
Operator decisions 2026-11-26, relayed by the coordinating session (no re-ask):

1. **Refund the fees on phantom shares, prorated.** When the late-split replay re-books a close
   that sold (or covered) more shares than really existed (a missed reverse split), refund only
   the exit fee's phantom share: `commission x phantom_qty / booked_qty`. Cash and the close's
   P&L end as if only the true shares had traded. Unknown fee -> no refund, logged. Idempotent.
2. **Exclude an unmatched close from the track record and Kelly until resolved.** When the replay
   cannot match the post-ex closes to the order history (`closed_trades_unmatched`), those closes
   are excluded from the freeze count, the probe gate and Kelly, with a stated reason,
   automatically, and count again once resolved.

## Design

* **Fee refund** (`data/paper_account_store.py::_correct_old_basis_closes`). The close row's
  `commission` is the exit fee charged to cash for the booked qty (`apply_fill` prorates the
  order's `commission_and_fees` by the closed qty). Entry fees in the close's P&L were charged on
  real shares at entry and are not refunded. Per oversold close: `refund = commission x excess /
  booked`; `commission -= refund`; cash `+= refund` (long sale and short cover alike: the fee was
  taken from cash both ways); `realized_pnl` re-derived with `costs - refund`. A non-finite or
  negative `commission` refunds nothing (WARNING, `fee_refund_unrecorded`). Audit: the per-close
  `closed_trades_corrected` entry (in the split event's `detail_json`, as the clawback is) gains
  `old_commission`, `new_commission`, `fee_refund`; the effect notes `oversold_fees_refunded=`;
  the bridged Kelly row's net exit already follows the new P&L (its `trade_corrections` row).
  Idempotent: the split event's primary key applies it once, and a re-booked close's `qty` is the
  true qty, so no later replay sees an excess.
* **Marker table** `paper_trade_exclusions` (paper DB, `PaperTradeExclusion`): paper `trade_id`
  (PK), symbol, strategy, side, entry_ts, reason, source, created_at, `resolved_at`,
  `resolution`. Written in the split's own transaction for every post-ex close of an unmatched
  holding (`_mark_unverified_closes`); effect note `unverified_closes_excluded=N`. The marker is
  written for every unmatched replay (the reason says whether the replay showed an oversell): an
  unmatched close also stays on the old share basis, which is unverified either way.
  `resolve_unverified_close(trade_id, resolution)` (operator) sets `resolved_at`; readers count
  only unresolved markers, so a resolved close counts again on the next read.
* **One rule, read on the rows.** `execution/model_trade_policy.py`:
  `read_unverified_closes(conn, key="paper"|"bridged")` (lazy SQLAlchemy; `{}` when the table
  does not exist; raises `UnverifiedMarkersUnreadable` on a read error);
  `filter_model_trades` and `excluded_round_trip_flags` treat a non-empty `unverified_reason`
  like an `EXCLUDED_TRADES` match (spread to the merged round trip). Producers attach it:
  `PaperAccountStore.get_full_closed_trades` (freeze count, post-mortem),
  `TransactionsStore.closed_trades_df` (Kelly, by `paper_closed_trades.bridged_trade_id`), the
  probe gate's SQL (`main_orchestrator._model_paper_closed_count_from`), `pilots/paper_outcomes`
  and the Experiments detail. `scripts/feature_freeze_status.py::_exclusion_reason` reads it.
* **Unreadable markers.** Sizing and gates fail closed: the probe gate raises (its caller runs no
  probe), and `closed_trades_df` sets `unverified_reason` to `UNVERIFIED_MARKERS_UNREADABLE` on
  every row, so Kelly has no evidence that cycle (ERROR log; the reason is on each row). Reports
  count and disclose, the existing `EXCLUSIONS_UNREADABLE` pattern: the freeze summary gets
  `exclusions_unreadable: true` and a printed warning, paper outcomes `exclusions_unreadable`, the
  Experiments detail `EXCLUSIONS_UNREADABLE`.

## Tests (fail on origin/main first)

* `tests/test_paper_corporate_actions.py::TestSplitFeeRefundAndUnverified`: long and short fee
  refund (cash, commission, P&L, Kelly row), unrecorded fee, run twice; unmatched oversell marked
  and excluded by freeze / probe / Kelly with the reason, resolved -> counted again; unreadable
  markers.
* `tests/test_round_trip_count_readers.py`: randomized agreement extended with unverified markers
  (freeze == probe == paper_outcomes == Kelly).
* `tests/test_model_trade_policy*.py`: the policy helpers.
* Every test file importing the touched modules; `make local-ci ARGS="--profile quick"`.

## Docs

`docs/known_issues/paper_corporate_actions_2026_11.md` (follow-up section, the review-4 item 4
text updated), `docs/architecture/data-layer.md` (corporate-actions ledger, marker table),
walkthrough + task under `.claude/paper_split_fee_refund_oversell_exclusion_*`.

## Paper defaults changed

None added. Behaviour: a missed-reverse-split re-booking refunds the phantom exit fee; an
unmatched late-split close stops counting toward the track record and Kelly until resolved.
