# Paper corporate actions: re-opened holdings (plan)

Brief: the coordinating session's review of PR #1482 (2026-11-26). Gap: a holding closed after
the ex-date and re-opened before a late split/dividend is processed is skipped silently, because
`_held_at_prior_close` returns `opened_after` from the new position's `entry_ts`.

1. `data/paper_account_store.py::_held_at_prior_close`: when `entry_ts >= ex_start` and post-ex
   fills exist, walk back like any holding; non-zero prior-close qty → `reopened_after_ex_date`;
   otherwise `opened_after`.
2. `_apply_split_to_strategy`: do not re-divide the entry snapshot of a position opened after the
   ex-date (`entry_snapshot_post_ex_unchanged`).
3. Tests (`tests/test_paper_corporate_actions.py::TestReopenedAfterExDate`): dividend, late split
   (close corrected + reinstated into the new position, snapshot untouched), genuinely new
   position untouched. The first two must fail on main's code.
4. Docs: `docs/known_issues/paper_corporate_actions_2026_11.md` follow-up section; record the
   live spin-off check as done.
5. Gate: targeted tests + `scripts/local_ci.py --profile quick`.

## Part 2: Kelly ledger correction (operator decision 2026-11-26, "Corrected, of course.")

Sizing-adjacent: it changes rows production Kelly reads (paper aggregate path and the advisory /
live-queue path both read `transactions_store.trades`).

1. `transactions_store.py`: `TradeCorrection` audit table (`trade_corrections`) and
   `TransactionsStore.correct_split_rebooked_entry(trade_id, *, symbol, shares,
   expected_old_entry, new_entry, reason, session=None)`. It writes only `entry_price` and only
   when the row exists, is closed, and matches symbol, shares and the old entry price
   (relative 1e-9). One audit row per correction. Readonly/offline stores raise.
2. Why `entry_price` alone: the bridge stored a net-of-cost exit `entry + pnl/qty`; re-booking
   moves entry and pnl/qty by the same amount, so the exit is invariant.
3. `data/paper_account_store.py::_correct_old_basis_closes` calls it per bridged close inside a
   SAVEPOINT in the split's transaction. Success → `kelly_ledger_rows_corrected=N`. Failure keeps
   the paper correction and flags `kelly_ledger_rows_correction_failed=N` (attention + alert).
4. Tests:
   - corporate actions: a bridged close corrected, with Kelly's sample reading the new return and
     nothing else in `trades` changed; a mismatched row refused and flagged; no companion store
     flagged; exactly once;
   - `tests/test_transactions_store.py`: the method's refusals and its audit row.
5. Docs: decision section in `docs/known_issues/paper_corporate_actions_2026_11.md`;
   `docs/architecture/simulation-eval-reporting.md` (transactions_store bullet).
6. Gate: kelly*, transactions_store*, corporate actions, track record and every importer of the
   changed modules + `make local-ci ARGS="--profile quick"`.
