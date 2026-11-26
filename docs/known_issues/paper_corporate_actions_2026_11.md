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

* A position with **unknown `entry_ts`** (legacy rows) is never adjusted: whether it was held
  across the ex-date cannot be told. Logged at WARNING each run, skipped rows at ERROR.
* A position that **traded after a split it missed** (FMP listed it late, or was down on the
  ex-date, and the symbol filled before the split was applied) is rebuilt exactly from its fills:
  average-cost bookkeeping is walked back to the prior close, the split applied there, and the
  fills replayed. Closes booked after the ex-date keep their (old-basis) realized P&L — the
  closed-trade ledger is never rewritten — and are flagged
  (`closed_trades_after_ex_on_old_basis=N`). A fill with no usable price cannot be rebuilt: that
  position is skipped (`fills_after_ex_date_unreconstructable`). Both stay in the state
  snapshot's `paper_corporate_actions.attention` every cycle and send one high-priority push.
* A dividend for a position **closed before the catch-up ran** (opened before the ex-date,
  fully closed after it, the dividend not yet booked) is not booked: only open positions are
  scanned.
* Fills placed through the untagged fallback or moved with `retag_position` are attributed to
  their recorded `strategy_id` when walking back qty.
* Options, special/stock dividends paid in shares, spin-offs, mergers and symbol changes are out
  of scope. Shadow legs are rebased for splits but earn no dividends (they measure price exits).
* No borrow fee on paper shorts (audit P2 remainder).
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
FILLED or REJECTED `paper_orders` rows (every `_insert_order` call), `FMPPaperBroker` fills or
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
