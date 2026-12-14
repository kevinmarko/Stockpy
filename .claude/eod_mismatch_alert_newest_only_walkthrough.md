# Walkthrough: eod-mismatch-alert-newest-only

The bar store compares the last ~6 stored bars with FMP's fresh answer on every top-up. Rule 1 lets the
newest stored bar change (a late revision: it is upserted). Anything else means FMP rescaled or rewrote
history, and the store refetches that symbol's whole history.

The alert was meant to catch "FMP revises more than the newest bar", but it divided *all* mismatches by the
compared count. Rule 1's late revisions are the bulk of mismatches (7,858 of 7,967 in the first week), so it
fired every night and said nothing.

`_log_compare` now also counts `history_revised` (a mismatch whose action is not `upsert_newest`), and
`_alert_on_mismatch_rate` uses that count, naming the newest-bar revisions it left out. The stored daily
rate is unchanged (raw), and `status` prints the pattern counts so the raw rate can be read correctly.

Verification: `tests/test_eod_bar_store.py` (53 tests; the 3 new ones fail on the old code), quick local-ci.

## Review round (5 reviewers: correctness, tests, docs, honesty, callers)

- Correctness and callers: no findings (every non-`upsert_newest` mismatch is a full refetch; nothing parses
  the alert text or `status` output).
- Tests: the counter keys on the action, not the pattern; added the dropped-newest-bar test (pattern
  `newest_only`, action `full_refetch`), which a pattern-keyed regression would fail.
- Honesty: (1) newest-bar upserts are now measured (one INFO line per job: count and largest Close change);
  (2) pre-existing hole fixed: a one-bar overlap with older bars held is a full refetch, not an upsert;
  (3) alert wording now says "compares needed a full refetch"; (4) `status` also returns and prints
  `mismatch_actions`.
- Docs: 98.6% (not 98.7%), the `immutable=1` caveat, RUNBOOK wording, the symptom's job names.
- All six new tests fail on origin/main's `data/eod_bar_store.py` and pass on this branch.
