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
* Account equity includes accrued, unpaid dividends; `closed_trade_stats_by_strategy`'s
  `realized_pnl` (and so every sleeve's equity and the forward-test read) includes dividend income.

## Not handled (operator items)

* A position with **unknown `entry_ts`** (legacy rows) is never adjusted: whether it was held
  across the ex-date cannot be told. Logged at WARNING each run, skipped rows at ERROR.
* A position that **traded after a split it missed** (FMP down on the ex-date and a fill on the
  symbol before the split was applied) is skipped with reason `fills_after_ex_date`: its pre-
  and post-split cost cannot be separated. Fix by hand from `paper_corporate_action_effects`.
* A dividend for a position **closed before the catch-up ran** (opened before the ex-date,
  fully closed after it, the dividend not yet booked) is not booked: only open positions are
  scanned.
* Fills placed through the untagged fallback or moved with `retag_position` are attributed to
  their recorded `strategy_id` when walking back qty.
* Options, special/stock dividends paid in shares, spin-offs, mergers and symbol changes are out
  of scope. Shadow legs are rebased for splits but earn no dividends (they measure price exits).
* No borrow fee on paper shorts (audit P2 remainder).
* `fmp_client.splits` was shape-checked through the FMP connector, not against the operator's own
  plan; an out-of-plan 403 latches the endpoint for the process and every split fetch then fails
  closed (nothing applied, WARNING every cycle).
