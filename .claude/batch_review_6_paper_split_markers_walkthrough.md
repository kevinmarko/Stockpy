# Batch review #6 fixes: paper split unverified markers (walkthrough)

2026-11-27. Batch review #6 covered #1503 to #1508 (`git diff d505f2c1 a8db09bc`). One reviewer
agent ran it. It found three confirmed bugs, all in the late-split path of
`data/paper_account_store.py` that #1508 extended, and reproduced each one with a throwaway
pytest run. I re-checked each one against the code before fixing it.

## Findings and fixes

| # | Bug | Fix |
|---|---|---|
| 1 | `reset_account` deleted the paper closes but kept the markers. The bridged Kelly row survives a reset, and the marker reaches it only through `paper_closed_trades.bridged_trade_id`, so the unverified trade went back into Kelly. And because `paper_closed_trades` reuses ids after a full delete (no AUTOINCREMENT), the stale marker then excluded a new, unrelated close: freeze/probe/outcomes 0, Kelly 1. | `reset_account` raises `UnresolvedUnverifiedCloses` (nothing changed) while a marker is unresolved; `POST /pilots/paper-broker/reset` maps it to 409. Otherwise it deletes the (resolved) markers in the same transaction as the closes. |
| 2 | A missed reverse split whose oversell was booked over several closes (100 sh at $10, a 1-for-10 split missed, sold 50 + 50 at $100). The replay ends at the first close. The first close was re-booked (10 sh, $4 fee refund), but the second kept +$4,495 of fabricated P&L, counted as a second round trip and was never marked. | `_holding_closes` finds the closes the ledger booked against the same position (same `entry_ts` and side) after the replay's holding ended. If there are any, `_correct_old_basis_closes` corrects nothing (None), and the holding goes to the unverified path (note `closes_after_holding_ended=N`; the reason says oversell). |
| 3 | The unverified path marked every post-ex close of the strategy and symbol, including a correctly booked holding re-opened after the old one ended. | `_mark_unverified_closes(..., ended=)` marks only `_holding_closes`. |

**Why fix 1 refuses instead of re-keying markers:** keeping a marker through a reset needs its
Kelly trade id on the marker itself and a surrogate primary key, because the paper `trade_id` is
reused. That is a schema change to a table shipped a day earlier. A refused reset is fail-closed,
needs no migration, and resets are rare operator actions (`POST /pilots/paper-broker/reset`, the
only caller). The webapp's PaperBroker screen already shows a rejected reset's error.

**Design note for fix 2:** the ledger resets a position's `entry_ts` only when it re-opens from
flat. So a close with the ending close's `entry_ts` after the true end was booked against shares
that no longer existed. A re-opened holding has a new `entry_ts`, which keeps fix 3 from marking
it. Cash keeps the fabricated proceeds while the closes are unverified; that is the operator's
"exclude until resolved" decision (2026-11-26), and the marker reason says so.

## Not changed (reviewer's PLAUSIBLE items)

- **A partial bridge failure** (a marked close never bridged while its siblings did): Kelly would
  keep part of the round trip. This was not reproduced, and it needs the marker-side Kelly id from
  the schema change above. Left open.
- **#1505 plan latch:** `intraday(extended=True)` shares the plan-latch key with regular requests.
  This depends on FMP's error wording; no failure has been observed.
- **#1504:** the lab ledger fetches FMP again for symbols both ledgers hold, and builds a
  write-mode lab store every cycle. This is per-cycle cost, small.
- **Other readers:** the Experiments sleeve and lab detail and `execution/rule_study_read.py`
  don't honour markers. The operator decision covered the track record and Kelly only.
- **#1506:** a no-cap name's composite has a slightly wider spread (3 factors, not 4). This
  follows from the operator's "renormalize" decision.

## Behavior and defaults

- **Defaults changed:** none. **Real-money effect:** none. Kelly can only lose an unverified
  trade, never gain one.
- **Paper effect:** an oversell over several closes is now unverified instead of half re-booked.
  The paper reset is refused while markers are unresolved. Live today: 0 markers, so nothing
  changes until a late split hits a traded holding.

## Verification

- New `tests/test_paper_split_unverified_holding_closes.py` (8 tests). Six fail on `origin/main`;
  the two control tests (single-close oversell re-booked, reset with no marker table) pass on both.
- Targeted: `tests/test_paper_*.py`, `test_round_trip_count_readers.py`,
  `test_model_trade_policy*.py`, `test_pilots_api_nonfinite_request_bodies.py`,
  `test_feature_freeze_status*.py`, `test_transactions_store*.py`, `test_pilots_api.py`:
  1,522 passed, 0 failed.
- `make local-ci ARGS="--profile quick"`: see the PR body. Kelly's reader code is unchanged, and this touches no queue sizing, `DANGEROUS_KEYS` or shared test infrastructure, so the full suite runs nightly.
