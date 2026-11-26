# batch3-review-fixes — walkthrough

Post-merge review of #1461 (volume-aware paper fills). Paper only: no
Robinhood, queue, credential or `.env` change. **Defaults changed: none** (no
new setting; the exit budget uses the existing
`PAPER_FILL_MAX_ADV_PARTICIPATION` / `PAPER_EXT_MAX_ADV_PARTICIPATION`).

## 1. Exit budget (`execution/fmp_paper_broker.py::_volume_plan`)
Before: every order in a symbol subtracted *all* of the ET day's fills in that
symbol (every strategy, both sides). With ADV 200k, sleeves buying 10k shares
in regular hours left the post-market cap (0.005 x 200k = 1,000) at
1,000 - 10,000 -> 0, so every post-market exit (ATR stops included) was
REJECTED. Those rejects never reached `paper_stuck_exits`.

Now:
* `_reduces_existing_position(intent)` decides the budget (a lookup failure
  falls back to the stricter entry budget).
* Entry budget = cap - every fill in the window (unchanged rule).
* Exit budget = cap - the window's *reducing* fills only
  (`PaperAccountStore.reduced_qty_between` = sum of `paper_closed_trades.qty`,
  one row per reducing fill for exactly the reduced qty).
* Window = the ET day in regular hours, the session itself in extended hours
  (`paper_session_window`; unknown -> ET day, i.e. more fills counted).
* A cap-rejected or partially capped exit is recorded in
  `execution/stale_quote_rejects.py` with `kind="participation_cap"` (rows now
  carry `kind`), so `paper_stuck_exits` lists it; a full fill of a reducing
  order clears the entry.
* `fill_context` adds `cap_budget` (`entry`/`exit`) and `cap_window`.

Tests (`tests/test_batch3_review_fixes.py`): entries cannot use up a stop-loss
budget; the exit budget counts only reducing fills and records the stuck exit
(partial, then rejected, count 2); a full exit fill clears it; unknown position
-> entry budget; the review's post-market scenario (10k regular-hours entries,
post-market exit fills in full); post-market entries count only the post
session; a capped post-market exit is a stuck exit.

## 2. One round trip = one trade
Write-time tag + reader-side merge; the ledgers are never rewritten.
`_record_closed_trade` tags a close that leaves the position open
(`paper_closed_trades.partial_close`, deferred nullable column; the bridged
`trades` notes start `Paper bridge (partial close)`). Readers merge the closes
of one `(strategy, symbol, side, entry_ts)` only if the group holds a tagged
row: qty summed, entry/exit price qty-weighted (so the Kelly return is the
round trip's), realized P&L summed, last close's exit_ts/reason.

Why the tag: a first version merged any rows sharing the key. The targeted
suite failed 26 tests: fixtures reuse one symbol+entry_ts for distinct trades,
and, more importantly, a read-only store on a DB the daemon had not migrated
could not read closed trades at all (the freeze script would have broken on
the live DB). With the tag, untagged rows (every row written before this
change) are returned unchanged by construction, and the deferred column is
read only when it exists.

Readers changed: `scripts/feature_freeze_status.py` (count + new
`closed_pipeline_rows`), `sizing/kelly.py` (`aggregate_kelly_lower_bound` and
the per-strategy sample), `main_orchestrator._model_paper_closed_count` (probe
gate). Sleeve isolation: the strategy is part of the key and grouping runs
after the main_pipeline / model filter and the `EXCLUDED_TRADES` check.

**Effect on today's live count:** none. Only rows written from this change on
can carry the tag, and the live DB had 0 partial fills as of 2026-11-25 19:15
ET. Older trims stay counted as before.

Deliberate test change: `tests/test_paper_track_record_integrity_e2e.py` ran
its scenario through the store, so its DDD 4-of-10 trim is now tagged: freeze
count 6 -> 5, Kelly all/sample 6/5 -> 5/4. That is the requested behavior.

## 3/4. `execution/paper_liquidity.py`
* A cold lookup's per-key lock is acquired with `timeout=_LOCK_WAIT_SECONDS`
  (10 s); a waiter that times out gets "unknown (wait timed out)", uncached.
* Empty/None daily bars are a failed fetch, retried after 600 s (the provider
  has no explicit "no data" signal; an outage also returns an empty frame).
  Too-few-sessions is still a cached source answer.

## 5. Webapp
`PaperBrokerOrder.status` gains `"partially_filled"`; mock order
`mock_partial_thin_1`; the Paper Broker orders table shows "partially filled"
and "5000 of 8000 @ $10.02". Vitest case added. Browser check (`vite`, mock
mode, Playwright): row text `THIN main_pipeline Regular SELL 8000 $10.02
partially filled 5000 of 8000 @ $10.02`, console errors `[]`.

## Verification
* Targeted: every existing test importing fmp_paper_broker, paper_liquidity,
  paper_account_store, feature_freeze_status, sizing.kelly, model_trade_policy
  or stale_quote_rejects, plus main_orchestrator's tests and the new file:
  3530 passed, 3 skipped, 0 failed.
* `make local-ci ARGS="--profile quick"`: see the PR body.
