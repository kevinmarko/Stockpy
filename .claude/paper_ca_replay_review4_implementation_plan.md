# Paper corporate actions: batch review #4 fixes (plan)

Brief: the coordinating session relaying batch review #4 (independent reviewer, main 705d2b47):
four defects in the late-split / dividend replay. The operator asked for them to be fixed.
Each defect is reproduced first by a test that fails on main; one that doesn't reproduce is
skipped. Sizing-adjacent: items 3 and 4 change rows production Kelly reads.

1. Re-opened holding with a post-ex sell: match reductions to every post-ex close
   (`_post_ex_closes`), not only those with `entry_ts` < ex.
2. Dividends booked before a split was listed: `_rebase_dividends_for_split` re-derives every
   later-ex dividend from the corrected history (accrued: qty/amount; paid: + cash difference;
   missing: new accrued row). Audited in the effect's reason.
3. Reinstated shares as one round trip: tag the re-booked closes `partial_close` (except the one
   that ended the holding), set the bridged notes marker, and give re-opened closes and the
   position the original `entry_ts`. Freeze count, probe gate and Kelly each read 1.
4. Missed reverse split oversell: the replay records true vs booked qty. Re-book at the true qty,
   claw back (or refund) the excess proceeds, and correct the Kelly row's shares and exit.
5. `TransactionsStore.correct_split_rebooked_entry`: optional `new_shares`, `new_exit`,
   `new_entry_ts`, `partial`, each audited.
6. Docs: `docs/known_issues/paper_corporate_actions_2026_11.md` follow-up (3), including the
   lab-ledger gap for phase 2.
7. Gate: corporate actions, transactions_store*, kelly*, freeze/track record and round-trip tests,
   plus `make local-ci ARGS="--profile quick"`.
