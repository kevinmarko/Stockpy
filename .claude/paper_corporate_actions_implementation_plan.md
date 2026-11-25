# Paper corporate actions — implementation plan

Branch `paper-corporate-actions` (from `origin/main` @ `1bb0cd1`). Brief: the operator's
coordinating session (plan approved there; no plan mode). Source findings:
`.claude/paper_fill_realism_audit_2026_11_findings.md` §5, proposals P1 (splits) and P2
(dividends).

## Problem (measured in the audit)

* A 4:1 split on a $10k paper position shows **−$7,500 (−75%)**: qty and avg stay put while
  the raw FMP mark drops 4x. That fake loss reaches the daily-loss check, ATR stops,
  `RISK REDUCE` and, on close, Kelly.
* Dividends are never credited: −1.00% of position value per $1 dividend on a $100 stock.

## Design

### Data (FMP only, through the shared client and throttle)
* `data/fmp_client.py::splits(symbol)` → stable `splits?symbol=` (new wrapper, same
  `_fmp_get`). Row shape checked through the FMP connector on 2026-11-25 (NVDA):
  `{symbol, date, numerator, denominator, splitType}`.
* `data/fmp_client.py::dividends(symbol)` (existing) → `{date (ex), recordDate, paymentDate,
  declarationDate, adjDividend, dividend, ...}`. We use the **raw `dividend`** (as declared,
  per share at that date) and `paymentDate`.
* No yfinance fallback: `CompositeProvider` has none for splits, and its dividend chain returns
  a split-adjusted series without pay dates. A split is never inferred from a price drop.
* Fetched once per ET session per symbol; a successful fetch writes a check marker. FMP
  unavailable → no marker, nothing applied, a WARNING, retried next cycle.

### Ledger (paper store schema, `create_all` = CREATE TABLE IF NOT EXISTS)
* `paper_corporate_actions` — one row per event, PK `(symbol, ex_date, action_type)`. Inserting
  it in the same transaction as the adjustments is the exactly-once guard (restart, retry, two
  cycles a day, two processes: the second insert hits the PK and the whole transaction rolls
  back).
* `paper_corporate_action_effects` — one row per affected position/leg (strategy_id, before/after
  qty and avg, eligible qty, cash amount, pay date, status `applied`/`skipped`/`accrued`/`paid`,
  reason).
* `paper_corporate_action_checks` — `(symbol, session_date, action_type)` fetch markers.

### Splits (part 1)
* Eligible: open, non-option paper positions with `entry_ts` before the ex-date's start
  (00:00 America/New_York). `qty × ratio`, `avg_entry_price ÷ ratio` (cost basis and market
  value unchanged; shorts keep their sign; short-proceeds reserve invariant).
* Position opened on/after the ex-date: untouched. `entry_ts` unknown: skipped, logged.
* A position with FILLED orders at or after the ex-date start (the split was missed and the
  position traded since) is **skipped** with reason `fills_after_ex_date` and an ERROR: its
  pre/post-split cost cannot be separated honestly. Operator item.
* Entry snapshot of an adjusted position: `entry_price ÷ ratio`, `qty × ratio`, `atr_at_entry ÷
  ratio` (ATR stops use it), originals kept under `key_indicators.corporate_actions`.
* Rule-shadow legs (`rule_shadow_legs`, same DB): open legs of the symbol opened before the
  ex-date start get `source_entry_price ÷ r`, `qty × r`, `entry_atr ÷ r` in the same
  transaction. A leg-only symbol (main_pipeline already closed) is still checked.
* Sleeves (forward-test, module, rule-arm) re-read qty/avg from `paper_positions` every cycle;
  their JSON state files hold targets/exposures/scores, no quantities or entry prices. Verified
  by reading the three modules; nothing to adjust.
* Options: out of scope, never adjusted (a split position in an option symbol is logged and
  skipped).
* Realized P&L and closed trades are untouched.

### Dividends (part 2)
* On the ex-date: for each eligible position (entry before ex-date start) the entitlement is
  `qty at the prior close × dividend` — qty reconstructed from today's qty by walking back the
  FILLED orders and applied splits after the ex-date start. Long → receivable, short → payable.
* Paid on `paymentDate` when FMP has it, else on the ex-date (documented). Accrued, unpaid
  amounts are counted in account equity (like a broker's dividend accrual) so equity is
  continuous over the ex-date; buying power stays cash-only until paid.
* Not a trade: no `paper_orders` row, no closed trade, nothing in `transactions_store`/Kelly, no
  freeze count. Attributed to the holding `strategy_id`; every sleeve adds it to its equity
  and reports it as `income_pnl`, apart from realized trade P&L; `closed_trade_stats_by_strategy`
  stays closed trades only (changed after review, item 2).

### Cycle hook
`PaperCorporateActionsStep` right after `AsyncDataFetchStep` (the first point the synthetic flag
is known; before any paper mark in the advisory overlay and before any paper order). Skips on a
synthetic, abandoned or dry-run cycle; `should_persist(ctx)` checked again before every write.
Setting `PAPER_CORPORATE_ACTIONS_ENABLED` (default on, paper only).

## Paper behaviour changed (disclosed in the PR)
* First cycle after merge applies past splits and credits past dividends for every open paper
  position held across them (catch-up).
* Account equity now includes accrued unpaid dividends; sleeve equity includes dividend income.

## Documentation
`docs/architecture/execution.md`, `docs/architecture/data-layer.md`,
`docs/known_issues/paper_corporate_actions_2026_11.md` + README row, `docs/HOW_TO_GUIDE.md` paper
section. CLAUDE.md: the daemon step list gains the new step.

## Verification
Tests importing `data/paper_account_store.py` / `execution/fmp_paper_broker.py`, the new
`tests/test_paper_corporate_actions.py`, then `scripts/local_ci.py --profile quick`.
