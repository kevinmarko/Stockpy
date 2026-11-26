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
