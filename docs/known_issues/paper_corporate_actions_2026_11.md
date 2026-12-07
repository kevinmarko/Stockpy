# Paper corporate actions: splits read as losses, dividends never credited (2026-11)

**Status:** Fixed (2026-11-25), paper ledger only. Branch `paper-corporate-actions`.
Found by the paper fill realism audit (`.claude/paper_fill_realism_audit_2026_11_findings.md`
§5, proposals P1 and P2).

## Symptom

Paper positions are marked at raw (unadjusted) FMP quotes, and nothing read splits or
dividends (`grep -i "dividend\|split"` over the paper store, the broker and the sleeve modules
found only string `.split()` calls).

* **Splits (bug).** After a 4-for-1 split the quote drops to a quarter while `qty` and
  `avg_entry_price` stayed put. Measured on a fixture (100 sh at $100, post-split mark $25):
  unrealized **−$7,500.00 (−75%)**, account equity down $7,500 although a real account's value
  is unchanged. That fake loss reaches the daily-loss check, the ATR stop (entry ATR in old
  dollars), `RISK REDUCE`, and, if the position is closed, a −75% trade bridged into the Kelly
  ledger. Rule-shadow legs anchored at the old price read the same fake drop.
* **Dividends (gap).** On the ex-date the quote drops by the dividend and nothing is credited:
  −$100.00 on 100 sh for a $1.00 dividend (1.00% of a $100 position). A paper short gained
  the drop and never paid the dividend (+$100.00). Over a year this understates a long's return
  by roughly its yield, and biases the SPY forward-test sleeves against their dividend-adjusted
  backtests.

## Fix

`execution/paper_corporate_actions.py` + `PaperCorporateActionsStep` (right after the data
fetch, before anything marks or trades the paper account) + a ledger in
`data/paper_account_store.py`. Details: `docs/architecture/execution.md` ("Paper corporate
actions") and `docs/architecture/data-layer.md` ("corporate-actions ledger").

* **Source:** FMP only, through the shared client and throttle: new `fmp_client.splits`
  (stable `/splits`), existing `fmp_client.dividends` (raw `dividend` and `paymentDate`).
  `data/market_data.py`'s `CompositeProvider` has no splits fallback, and its dividend chain is
  split-adjusted with no pay dates, so no yfinance fallback is used. A split is never inferred
  from a price move.
* **When:** each held symbol once per ET session (fetch marker); FMP unavailable or a malformed
  payload → nothing applied, WARNING, no marker, retried next cycle.
* **Exactly once:** the `paper_corporate_actions` row, PK `(symbol, ex_date, action_type)`, is
  inserted in the same transaction as the position/cash changes. Tested across two runs, a
  second cycle the same day, the next day and a store restart.
* **Splits:** positions with `entry_ts` before the ex-date start (00:00 ET) → `qty × ratio`,
  `avg ÷ ratio`; shorts keep the sign; entry snapshot price/qty/`atr_at_entry` and open
  rule-shadow legs rebased in the same transaction. No cash in lieu (fractional paper qty kept).
* **Dividends:** qty held at the prior close × raw declared dividend; long receivable, short
  payable; cash moves on the pay date (ex-date if FMP has none); accruals count in equity, not
  buying power; attributed to the holding `strategy_id`; never a trade.

Measured after the fix on the same fixtures (zero-cost fills): split 4:1 equity change
**$0.00** (was −$7,500.00); long $1 dividend ex-date equity change **$0.00** (was −$100.00),
cash +$100.00 on the pay date; short **$0.00** (was +$100.00), cash −$100.00 on the pay date.

## Paper behaviour changed

* The first cycle after deploy applies every past split and books every past dividend for open
  paper positions held across them (catch-up; only ex-dates after the position's `entry_ts`).
* Account equity includes accrued, unpaid dividends. Every sleeve's equity includes its dividend
  income, reported apart as `income_pnl` (sleeve reports, `pilots/forward_tests.py`).
  `closed_trade_stats_by_strategy` is unchanged: closed trades only.

## Not handled (operator items)

* An open position with **no `entry_ts` and no order rows at all** is never adjusted (nothing
  shows when it was opened). Listed in `unknown_entry_ts` every cycle. With orders, it is now
  handled (follow-up 2026-11-26).
* A corrected close that was **already copied into `transactions_store`** (a bridged
  main_pipeline trade, part of the Kelly sample) is now corrected there too (operator decision
  2026-11-26, below). Only a correction that fails is left for review:
  `kelly_ledger_rows_correction_failed=N` in `attention`. A row flagged
  `kelly_ledger_rows_not_corrected=N` by the earlier code is corrected by the one-off
  `scripts/backfill_split_kelly_rows.py` (below).
* A **spin-off** (FMP `splitType` `spin-off`) is never applied: the parent shares stay as they
  are and the new company's shares are not modelled (the feed gives no child symbol). Flagged in
  `attention` as `not_a_split:spin-off`. An unrecognised `splitType` is treated the same way.
* Fills placed through the untagged fallback or moved with `retag_position` are attributed to
  their recorded `strategy_id` when walking back qty.
* **Not modelled:** options; mergers and symbol changes (a renamed symbol stops getting quotes
  and is marked at cost, flagged unpriced); borrow fees on paper shorts (neither FMP nor Yahoo
  publishes borrow rates, so any rate would be made up). Shadow legs are rebased for splits but
  earn no dividends (they measure price exits).
* Plan coverage: the coordinating session probed the operator's live FMP plan on 2026-11-25:
  `/splits` and `/dividends` both return data (NVDA 10:1 on 2024-06-10; a $0.25 dividend paying
  2026-12-23). An out-of-plan 403 would latch the endpoint and every fetch would fail closed.

## Visibility

`state_snapshot.json` → `paper_corporate_actions` (null when the step did not run that cycle):
splits applied / positions skipped, dividends booked / skipped, payments, `fetch_failed`
(`split:SYM`, `dividend:SYM`, `error:SYM` — each retried next cycle, and a failed split fetch
holds back that symbol's dividends), `unknown_entry_ts`, `new_attention` and `attention` (the
ledger's outstanding skipped/old-basis items). One symbol's failure never skips the others.

## Open orders

No paper order rests across sessions, so none needs a split adjustment: the store writes only
terminal `paper_orders` rows (FILLED, REJECTED, and since #1461 PARTIALLY_FILLED, whose remainder
the participation cap cancels), `FMPPaperBroker` fills or
rejects each order at submission (`cancel_order` returns False: nothing rests), and `ACCEPTED`
exists only as an in-memory result for dry-run and duplicate submissions, never stored.

## Follow-up 2026-11-25: partial fills in the split / dividend replays

Batch review 3 found that `_filled_after` and `_rebase_split_through_fills` in
`data/paper_account_store.py` counted only `filled` orders. #1461 (volume-aware
fills) stores capped fills as `partially_filled`, so:

- **Late split:** 100 sh @ $100 before the ex-date, a *partial* +40 @ $25 after
  it, then the 4:1 split → the ledger showed 560 sh @ $19.64 instead of
  440 @ $25.00, a phantom +$3,000 at a $25 mark.
- **Late dividend:** a partial sell or buy after the ex-date changed the
  eligible quantity (60 instead of 100 for a partial sell of 40).

Fix: both queries use `_TERMINAL_FILL_STATUSES` (filled + partially_filled),
like `filled_qty_between`. Pinned by
`tests/test_paper_corporate_actions.py::TestReplaysCountPartialFills` (3 tests
that fail on the old code). No ledger row was affected before the fix: no late
split or catch-up dividend had been booked against a partial fill.

## Follow-up 2026-11-26: order-history holdings, corrected closes, split types

Branch `paper-corporate-actions-followups`.

* **Who held it at the prior close** now comes from the order history: today's qty (0 when
  closed) walked back through every later FILLED/PARTIALLY_FILLED order and applied split. So:
  * a position with no `entry_ts` is handled when it has orders (watchlist anchor = its first
    order);
  * a holding **closed since the ex-date** is found: it is still owed its dividend, and a late
    split re-books its closes. Closed trades from the last 45 days are watched.
* **Late split, old-basis closes corrected.** Every post-ex close of the holding is re-booked at
  its new-basis entry price (`entry_price`, `realized_pnl`, `realized_pnl_pct`; costs unchanged),
  matched to the replayed reductions in time order (a count or qty mismatch corrects nothing and
  is flagged `closed_trades_unmatched`). Example (tested): 100 sh @ $100, FMP down on a 4:1
  ex-date, the -75% mark trips a stop that sells the 100 shares the ledger thinks it has at $24
  (booked -$7,600). When the split arrives: the close is re-booked at $25 (-$100) and the other
  300 split shares are **reinstated** as an open position at $25 (a real account still holds
  them). Shorts mirror this (tested).
* **FMP `splitType`.** The live splits calendar (checked 2026-11-26) carries `stock-split`,
  `stock-dividend` (e.g. VABK 27:25), `bonus-issue`, `adr-change`, `spin-off` (e.g. CTVA
  1333:200) and blank. Share-count changes are applied; a blank type is applied and flagged
  (`split_type_blank`); a spin-off or an unrecognised type is never applied (flagged). **Before
  this fix a spin-off would have been applied as a split** (CTVA: qty × 6.665). Operator check of
  the live ledger for any such row:
  `SELECT symbol, ex_date, ratio, detail_json FROM paper_corporate_actions WHERE action_type =
  'split' ORDER BY ex_date;` and compare each against FMP's `splitType` for that date.
  **Done 2026-11-26:** the coordinating session ran it on the live ledger: 0 applied split rows,
  so no spin-off was ever applied as a split.

## Follow-up 2026-11-26 (2): holding closed and re-opened after the ex-date

Branch `paper-ca-reopened-holdings` (gap found in review of the follow-up above).

* **Gap.** A strategy that held the symbol at the prior close, closed it after the ex-date and
  re-opened it before the split or dividend was processed (FMP late or down) was skipped
  silently: `_held_at_prior_close` returned `opened_after` from the **new** position's
  `entry_ts` and never looked at the order history, so the dividend was never booked and a late
  split neither corrected the close nor reinstated the split shares.
* **Fix.** An open position with `entry_ts` on/after the ex-date is now walked back through its
  post-ex fills like any other; it counts as held when the walk-back leaves a prior-close qty
  (`how` / effect reason `reopened_after_ex_date`). With no post-ex fills, or a walk-back to
  zero, it is still `opened_after` (a genuinely new position is untouched; tested).
* **Entry snapshot.** On a split, a re-opened position's entry snapshot was taken at a post-split
  price, so it is **not** divided by the ratio again (note `entry_snapshot_post_ex_unchanged`).
* Example (tested): 100 sh @ $100, stopped out at $24 on the unadjusted 4:1 mark (booked
  -$7,600), re-bought 50 @ $25. When the split arrives: the close re-books at -$100 and the
  position becomes 300 reinstated + 50 bought = 350 @ $25. The dividend case books the full 100
  prior-close shares.

## Operator decision 2026-11-26: correct the Kelly ledger row too

Decision (relayed by the coordinating session): **"Corrected, of course."** When a late split
re-books a paper close that was already bridged into `transactions_store` (the Kelly sample),
the `trades` row is corrected as well, not only flagged.

* **What is rewritten.** Only `trades.entry_price` of the bridged row (`bridged_trade_id`). The
  ledger stores prices only (Kelly derives each return from them), and the bridge stored a
  net-of-cost exit `entry + realized_pnl/qty` (minus for a short). The re-booking moves `entry`
  and `realized_pnl/qty` by the same amount, so `exit_price` is already right and is not
  touched. No other field or row is written.
* **Where.** `transactions_store.TransactionsStore.correct_split_rebooked_entry`, called from
  `data/paper_account_store.py::_correct_old_basis_closes` in the split's own transaction,
  inside a SAVEPOINT. It refuses (nothing written) unless the row exists, is closed, and matches
  the close's symbol, share count and old entry price (relative 1e-9): an already-corrected or
  otherwise changed row is never rewritten.
* **Audit.** A new `trade_corrections` table (same database) holds one row per correction:
  `trade_id`, `field` (`entry_price`), `old_value`, `new_value`, `reason`, `corrected_at`.
* **Failure.** A refused or failed correction (or no companion store) keeps the paper
  correction, logs an ERROR, and flags the effect `kelly_ledger_rows_correction_failed=N`, which
  is listed in `paper_corporate_actions.attention` and sent as a high-priority alert. Success is
  noted as `kelly_ledger_rows_corrected=N`.
* Example (tested): 100 sh @ $100, 40 sold at $25 before a late 4:1 split, bridged as entry $100
  / exit $25 (a -75% Kelly sample return). After the split: the paper close is $0, the `trades`
  row is entry $25 / exit $25, and Kelly's sample reads 0%.


## Follow-up 2026-11-26 (3): batch review #4, four replay defects

Branch `paper-ca-replay-review4`. An independent review on main `705d2b47` found four defects in
the late-split / dividend replay. Each was reproduced first by a test that fails on main
(`tests/test_paper_corporate_actions.py::TestReplayReview4`, 10 tests, all failing there).

1. **A re-opened holding that sold anything** left the old close uncorrected but still wrote the
   rebuilt qty. The replay emits one reduction per post-ex sell, including the re-opened holding's,
   while only closes with `entry_ts` before the ex-date were matched (`closed_trades_unmatched=2`).
   **Fix:** reductions are matched against **every** post-ex close of that (symbol, strategy), in
   time order (`_post_ex_closes`). The split shows one continuous holding, so the re-opened closes
   re-book at the holding's average cost.
   Example: 100 @ $100; stop sells 100 @ $24; re-buy 50 @ $25; trim 20 @ $26; then the 4:1
   arrives. The stop close re-books at −$100, the trim at +$20, and the position becomes
   330 @ $25. The Kelly row is corrected too.
2. **A dividend booked while a split was still unlisted was never re-based** (silent). Example:
   100 sh held, a 4:1 with ex-date 03-02 not yet listed, a $0.25 dividend (per post-split share)
   with ex-date 03-04: $25 was booked where $100 was owed. Shorts were under-charged the same way.
   **Fix:** once a split is applied, every dividend of that symbol with a **later** ex-date is
   re-derived from the corrected history (`_rebase_dividends_for_split`):
   * an accrued effect gets the new qty and amount;
   * a paid one also moves the difference in cash;
   * a dividend the ledger missed is booked (a stop sold the ledger's 100 between the two
     ex-dates, and the split reinstates 300 shares that were held).
   Each change is recorded in the effect's reason (`rebased_for_split_<ex>:<old>-><new>`, plus
   `cash_adjusted=` when it was paid), and the split's effect notes `dividends_rebased=N`. A
   dividend on the split's **own** ex-date is left as booked: which share basis FMP's per-share
   amount uses is ambiguous there.
3. **Reinstated split shares counted as two trades** (the stale full close plus the later close of
   the reinstated shares). **Fix:** every re-booked close of a holding that continues is tagged
   `partial_close`, except the close that ended it. Its bridged `trades.notes` gets the
   `PARTIAL_CLOSE_NOTE` marker. A re-opened position and its closes take the holding's original
   `entry_ts`. The freeze count, the probe gate and Kelly then each read **one** trade
   (tested: 100 @ $100, stop 100 @ $24, late 4:1 reinstates 300 @ $25, exit 300 @ $30).
4. **A missed reverse split left phantom cash and a fabricated gain.** Example: 100 @ $10, a 1:10
   missed, and the ledger sold "100" @ $100 when only 10 existed: +$9,000 booked, cash $109,000.
   **Fix:** the replay records each reduction's true and booked qty. A close that sold more than
   really existed is re-booked at the true qty: qty 10, entry $100, P&L re-derived with the booked
   costs unchanged. The excess proceeds (90 × $100) are taken back out of cash; a short over-cover
   is refunded the same way. The bridged Kelly row's `shares`, `entry_price` and net exit are
   corrected. The effect notes `oversold_shares_removed=N`. (Superseded 2026-11-26, below: the
   exit fee on the phantom shares is now refunded pro rata, and a close the replay cannot match
   is excluded from the track record and Kelly until resolved.)

**Kelly ledger corrections** (`TransactionsStore.correct_split_rebooked_entry`) now also take
`new_shares`, `new_exit`, `new_entry_ts` and `partial`. Every changed field gets its own
`trade_corrections` row; `entry_ts` and `notes` changes carry their values in `reason`.

**The lab ledger (closed 2026-11-26).** `PaperCorporateActionsStep` used to cover the main paper
account only, not the separate paper-lab ledger (`LOCAL_DATA_ROOT/paper_lab.db`,
`execution/paper_lab_ledger.py`). It now also runs `run_paper_corporate_actions` on the lab store
once the lab database exists (never creating it), with its own once-per-session FMP check markers.
The lab report goes to `context_extras["paper_corporate_actions_lab"]` and the log; a failure on
either ledger never skips the other. Lab closes are never bridged to the Kelly ledger, so no Kelly
row is ever corrected for them. Nothing is held there until the lab sleeves trade from
2026-12-01 (moved from 2027-01-04 on 2026-11-30), so today it makes no FMP calls. Tests:
`tests/test_paper_corporate_actions.py::TestLabLedgerCorporateActions`.


## Operator decisions 2026-11-26 (2): phantom-share fees, unmatched closes

Branch `paper-split-fee-refund-oversell-exclusion`. Both decided by the operator in the
coordinating session; plan `.claude/paper_split_fee_refund_oversell_exclusion_implementation_plan.md`.

1. **Fees on phantom shares are refunded, prorated.** When the replay re-books a close that sold
   (or covered) more shares than really existed, the exit fee charged on the phantom shares is
   refunded: `refund = commission x phantom_qty / booked_qty`, where `commission` is the close
   row's recorded exit fee (`apply_fill` prorates the order's fee by the closed qty; the order
   rows record no fee). The close's `commission` drops by the refund, cash rises by it (a sale
   and a short cover alike), and `realized_pnl` / `realized_pnl_pct` and the bridged Kelly row's
   net exit follow. Entry fees in the close's P&L were paid on real shares and stay charged.
   Example (tested): 100 @ $10 with a $3 entry fee, a 1:10 missed, the ledger sold "100" @ $100
   with a $5 exit fee. Before: cash $99,992.00 ($100,000 - $3 - $5), P&L -$8.00. Now: cash
   $99,996.50 ($100,000 - $3 - $0.50), commission $0.50, P&L -$3.50, Kelly row 10 sh, entry
   $100, net exit $99.65. A fee that was not recorded (non-finite or negative) is never guessed: no refund,
   WARNING, effect note `oversold_fee_unrecorded`. Audit: the per-close entry in the split
   event's `detail_json` (`old_commission`, `new_commission`, `fee_refund`, next to the clawback's
   `cash_adjustment`), effect note `oversold_fees_refunded=X.XX`, and the Kelly row's
   `trade_corrections` rows. Exactly once: the split event's primary key, and a re-booked close's
   `qty` is the true qty, so a re-run sees no excess (tested: two runner cycles and a direct
   re-apply).
2. **An unmatched close is excluded until resolved.** When the replay cannot match a holding's
   post-ex closes to the order history (`closed_trades_unmatched`), every post-ex close of that
   holding gets a row in the new `paper_trade_exclusions` table (`PaperTradeExclusion`, written in
   the split's transaction; effect note `unverified_closes_excluded=N`). Its reason says whether
   the replay showed an oversell. The marker covers every unmatched replay, not only oversells:
   an unmatched close also stays on the pre-split share basis (a forward split's fake -75%
   loss), which is unverified either way. While unresolved, the round trip is left out of:
   * the freeze count (`scripts/feature_freeze_status.py`, listed in `excluded_pipeline_trades`
     with the reason), the post-mortem, the Experiments detail and paper outcomes;
   * the probe gate (`main_orchestrator._model_paper_closed_count`);
   * Kelly and every other `filter_model_trades` reader of the `trades` ledger
     (`TransactionsStore.closed_trades_df` attaches `unverified_reason` from the marker via
     `paper_closed_trades.bridged_trade_id`; same database).
   One reader, `execution/model_trade_policy.py::read_unverified_closes`; the producers attach
   `unverified_reason` to the rows and `filter_model_trades` / `excluded_round_trip_flags` /
   the freeze count's `_exclusion_reason` honour it like an `EXCLUDED_TRADES` match (whole round
   trip). The hard-coded `EXCLUDED_TRADES` table is not edited. The randomized agreement test
   (`tests/test_round_trip_count_readers.py`) now also checks Kelly.
   **Resolving:** after checking or fixing the close, the operator runs
   `python -c "from data.paper_account_store import PaperAccountStore as S; print(S().resolve_unverified_close(<trade_id>, '<how it was verified>'))"`.
   The marker row is kept (`resolved_at`, `resolution`) and the trade counts again on the next
   read. `PaperAccountStore().unverified_closes()` lists the open markers. Nothing re-matches a
   close automatically: an applied split is never replayed again.
   **Unreadable markers** (the table exists but cannot be read; a missing table means no marker
   was ever written): sizing and gates fail closed, reports disclose. The probe gate raises (no
   probe that cycle); `closed_trades_df` puts `UNVERIFIED_MARKERS_UNREADABLE` on every row, so
   Kelly has no evidence that read (ERROR log). The freeze count, paper outcomes, the post-mortem
   and the Experiments detail count the rows and say so (`exclusions_unreadable`, the existing
   `EXCLUSIONS_UNREADABLE` pattern). Tested.
   **Batch review #6 (2026-11-27), three fixes** (`tests/test_paper_split_unverified_holding_closes.py`):
   * *Which closes are marked:* only the unmatched holding's closes
     (`PaperAccountStore._holding_closes`). A holding re-opened after the old one ended has a new
     `entry_ts` and is no longer marked with it (it was correctly booked).
   * *An oversell booked over several closes:* the replay ends at the first close, but the ledger
     kept selling the same position (same `entry_ts`). Those trailing closes sold shares that no
     longer existed. Before, the first close was re-booked and the trailing one kept its
     fabricated P&L, was counted as a separate trade and was never marked. Now nothing is
     re-booked and the whole holding goes to the unverified path (effect note
     `closes_after_holding_ended=N`; the reason says oversell). The single-close oversell is
     still re-booked as before.
   * *Account reset:* `reset_account` (and `POST /pilots/paper-broker/reset`, which returns 409)
     is refused while a marker is unresolved (`UnresolvedUnverifiedCloses`, nothing changed). A
     reset deletes the paper close, but its bridged Kelly row survives and the marker reaches it
     only through the paper close, so the trade would have re-entered Kelly. Resolve each marker
     first. A reset then deletes the resolved markers with their closes, because
     `paper_closed_trades` ids are reused after a full delete and a kept marker would attach to a
     new, unrelated close.
   **Batch review #7 (2026-11-27): shares left after the real holding ended**
   (`tests/test_paper_split_phantom_remainder.py`). A missed reverse split, the ledger sells
   part of its old-basis position (which already used up every real share), and the split is
   applied before the rest is sold. Before, the close was re-booked but the remaining shares
   stayed open on the old basis; selling them later booked fabricated P&L that no marker caught
   (+$4,495 in the reviewer's case), and the split could not be re-applied. Now:
   * a **long** remainder with **no fills after the end** is all phantom. The closes are
     re-booked; the position's leftover entry fees (real fees on real shares, all of which the
     ending close sold) are charged to that close and its Kelly row; the position is removed.
     Effect notes `phantom_shares_removed=N`, `phantom_entry_fees_charged=X.XX`; logged at ERROR.
     Cash needs no adjustment: the phantom shares carried no cost the closes did not already have.
   * a **short** remainder, later fills mixed in, or a re-booking that fails cannot be separated.
     Nothing is re-booked; the holding's closes go to the unverified path; the position stays for
     the operator. Effect note `ledger_holds_shares_after_holding_ended=N`; logged at ERROR.
     Residual risk: when the operator closes that position, its close is not marked
     automatically, so resolve the split before trading it.
   **Batch review #8 (2026-11-27): dividends after an oversold missed reverse split**
   (`tests/test_paper_split_dividend_real_qty.py`). `_rebase_dividends_for_split` re-derived the
   holding at each later dividend by walking back through the booked order rows, and those still
   carry the phantom shares the ledger sold. With 100 sh bought, a 1-for-10 split missed and a
   $0.25 dividend ex after the split, it entitled 50 or 100 sh ($12.50 / $25.00) instead of the
   real 10 ($2.50). Now `_replay_split` keeps the real quantity path (`qty_path`). When the replay
   saw an oversell, the rebase reads the held qty from that path, and a paid dividend is clawed
   back to the real shares (`cash_adjusted`). Where the path cannot know the qty (fills booked
   after the real holding ended), an accrued dividend is set to `skipped`
   (`dividend_qty_unknown_after_split_<ex>_oversell`, logged at ERROR) and nothing is paid on a
   guess. Without an oversell the order walk-back is unchanged.

**Live state.** No unmatched close can be seen from this session (no access to the operator's
database). The 2026-11-26 check above found 0 applied split rows on the live ledger, and
`closed_trades_unmatched` is only ever written by an applied split, so there was none then. To
check (read-only):
`SELECT symbol, ex_date, strategy_id, reason FROM paper_corporate_action_effects WHERE reason LIKE '%closed_trades_unmatched%';`
and, after this change, `SELECT * FROM paper_trade_exclusions WHERE resolved_at IS NULL;`.
An unmatched close flagged before this change is not marked retroactively (its split will not
replay); if the first query returns rows, mark them by hand or add them to `EXCLUDED_TRADES`.

**Not covered.** A split skipped as `fills_after_ex_date_unreconstructable` leaves its closes on
the old basis too, without a marker (flagged in attention, as before). The ML `paper_*` features
(`ml/training_data.py`) read their own paper frames and do not see the marker.

## One-off backfill: Kelly rows flagged before #1484 (2026-11-27)

`scripts/backfill_split_kelly_rows.py` (operator-requested) corrects the `trades` rows the code
before PR #1484 flagged `kelly_ledger_rows_not_corrected=N` instead of correcting.

* **Inputs (nothing inferred).** It reads each split's `detail_json` entry
  (`closed_trades_corrected[*].kelly_row_not_corrected`, `old_entry`, `new_entry`), the paper close
  and its `trades` row.
* **When it corrects.** Only when the paper close is still bridged to that row at the recorded new
  entry, and the row is closed with the same symbol, share count and the recorded old entry. A row
  already at the new entry is reported as already corrected. Anything else is reported, left
  alone, and makes the script exit 1.
* **What it writes.** `entry_price` (plus the re-derived net exit, normally unchanged) through
  `TransactionsStore.correct_split_rebooked_entry`, audited in `trade_corrections` with reason
  `one-off backfill (...)`. A split effect whose rows are all done has its note renamed
  `kelly_ledger_rows_backfilled=N`, which takes it off `attention`.
* **Not done.** A holding reinstated before #1484 keeps its closes untagged as partial, so it
  still counts as more than one trade. The script lists such split effects; re-tagging them is an
  operator decision.
* **How to run.** Stop the daemon, then run it dry first (the default, which writes nothing). Then
  run it with `--apply`; everything is written in one transaction. Tests:
  `tests/test_backfill_split_kelly_rows.py`.
* **Run on the operator's Mac (2026-11-27).** The dry run found **0 rows** to correct, so
  `--apply` had nothing to write and was not run. No live `trades` row was changed.


## Follow-up 2026-11-29: batch review #12 (exit-state marks and not-a-split events)

Branch `batch-review-12-fixes`; walkthrough `.claude/batch_review_12_fixes_walkthrough.md`.
* **Seed mark time (F2).** A `paper_position_exit_state` seed (S5's adoption keys, off by
  default) was stamped `high_water_at = now`, so a pre-ex position first seeded after the ex-date
  start but before the split was applied (FMP late) kept its old-basis mark while
  `avg_entry_price` moved: a false `stop_trailing` close next cycle. The seed's mark time is now
  its `entry_ts` (the planner passes it; `_seed_exit_state` defaults to it), so the split moves it.
  A seed written after the split is applied is not divided again (the event row blocks re-apply).
* **Not-a-split events (F3, F3b).** A spin-off or unrecognised `splitType` adjusts no position,
  and now no exit-state mark and no open rule-shadow leg either (both used to be divided by the
  factor, e.g. 6.665 for CTVA 1333:200). A real split moves exit-state marks only for the
  strategies it actually applied to (`out["applied"]`).
* **Not repaired.** Rule-shadow legs already divided by a past spin-off's factor (the
  `paper_corporate_actions` row's `shadow_legs_adjusted` > 0 for a `spin-off` event) are not
  repaired by this change; the live ledger is checked separately.

## 2026-12-03: lab split calendar gate (branch `corporate-actions-split-calendar-gate`)

The paper lab holds ~500 names, so its once-per-session per-symbol `/splits` calls were 39 (12-01),
625 (12-02) and 564 (12-03) per day. On the **lab ledger only**, a symbol with no split marker today
now skips that call when the day's `/splits-calendar` (`data/split_calendar.py::day_rows`, one shared
fetch) is known, the symbol has a full-check record (`paper_corporate_action_full_checks`) within
the calendar window whose anchor is not later than today's, the calendar has no unapplied ratio != 1
split after the anchor, the cycle memo does not already hold its `/splits`, and it is not its weekly
phase day (ET weekday 0-4 == `crc32(canonical symbol) % 5`). The marker is written as before and
dividends run as before. A split is never applied from a calendar row; a calendar row `/splits` does
not list is a WARNING plus `report.calendar_disagreements`, nothing applied. Unknown calendar, no
record, an earlier anchor, a stale record, a read-only store or any error: the full per-symbol path.
Setting `PAPER_CA_SPLIT_CALENDAR_ENABLED` (default on; off = today's path).

**Main and sleeves ledgers are unchanged** (daily per-symbol full check): they have no price-evidence
backstop and main feeds the paper track record and Kelly. The lab ledger has one (the lab marks'
`unrecorded_split_days`, batch review 16 br013: a missed split is a mark gap, never a wrong mark).

**Residual risk:** a split FMP lists more than 7 days after its ex-date (outside the calendar window)
waits for that symbol's weekly phase day, up to 5 extra lab sessions, covered by the lab marks'
price-evidence gap. A calendar row that is real but never applied (e.g. a spin-off kept as flagged)
re-triggers a full check each day until it leaves the window.

## 2026-12-04: lab dividend calendar gate (branch `paper-ca-dividend-calendar-gate`)

On the **lab ledger only**, a held symbol with no dividend marker today (and its splits done) skips its
per-symbol `/dividends` call when the day's `/dividends-calendar` for `[today-8, today]`
(`data/dividend_calendar.py::day_rows`, one shared fetch) is known, the symbol has a dividend full-check
record (`paper_corporate_action_full_checks`, `action_type` `dividend`) dated within the last 7 days
(`max(window start, today-7)`; the 8-day window then contains every ex-date after the record, with one day
of slack) whose anchor is not later than today's, the calendar lists no unbooked ex-date in (anchor, today]
for it (presence alone triggers, BRK.B == BRK-B, an unreadable date triggers, the calendar amount is never
read), it is not its weekly phase day (the split gate's `crc32 % 5`), and the cycle memo does not already
hold a covering payload. **Nothing is booked from a calendar row**: amounts, pay dates and the raw
`dividend` basis come only from `/dividends` through `parse_dividends`; a calendar row `/dividends` does
not list is a WARNING (once per process and ex-date) plus `report.dividend_calendar_disagreements`, nothing
booked. Unknown calendar (fetch failure, out of plan, 2,500 rows or more, setting off), no record, an
earlier anchor, a stale record, unreadable records or any error: the full per-symbol path.
`pay_due_dividends` never depends on a fetch. Setting `PAPER_CA_DIVIDEND_CALENDAR_ENABLED` (default on).
**Main and sleeves are unchanged.** Details and measurement plan:
`paper_corporate_actions_dividend_calls_2026_12.md`.

**Residual risk (operator-accepted 2026-12-04):** a dividend FMP lists late, or never on the calendar, is
caught by the symbol's weekly full check, so it can be booked up to 5 lab sessions late (booked once, with
order-history eligibility, paid at once when its pay date has passed). There is no price-evidence backstop
for dividends on the lab as there is for splits.

## 2026-12-07: the split calendar gate's savings are logged (branch `goteamgo/practical-maxwell-142nuy`)

`PaperCorporateActionsStep._log` already logged the dividend gate's counts but not the split gate's, so the
12-07 split saving (about 565 → 219 per-symbol `/splits` calls a day) could only be read off the FMP byte
ledger. It now logs, right before the dividend line, one INFO line per ledger that has something to report:
`Paper corporate actions, <ledger> (<session date>): N split call(s) skipped by the calendar, M calendar
row(s) /splits did not list.` (N = `report.split_calendar_skipped`, M = `report.calendar_disagreements`).
Only the lab ledger runs the gate, so only it can log the line; main and sleeves leave both lists empty and
log nothing. The attributes are read with `getattr(..., None) or []` and the whole block is wrapped, so a
stand-in report or a failing log sink never fails the cycle. Telemetry only: no gate, marker, setting or
default changed. Tests: `tests/test_paper_corporate_actions.py::TestCalendarGateTelemetryLines`.
