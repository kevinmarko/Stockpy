# Paper fill realism audit — findings (2026-11-25)

Branch `paper-fill-realism-audit`, base `origin/main` @ `3c8ac6c`. Scope: how realistic and
honest paper fills, costs and P&L are. Audited `execution/fmp_paper_broker.py`,
`execution/cost_model.py`, `execution/extended_quotes.py`, `data/paper_account_store.py`,
`execution/order_manager.py`, `shared/market_hours.py` and the sleeve paths
(`execution/forward_test_sleeves.py`, `module_sleeves.py`, `rule_arm_sleeves.py`).

Every number below was measured on a fixture with the code at `3c8ac6c`
(script: the "Fixture" block at the end; re-run it to reproduce). Fixture values (prices,
dividend amounts, split ratios) are illustrative inputs, not market data.

Verdicts: **REALISTIC**, **GAP** (with measured error size) or **BUG**.

| # | Question | Verdict | Action |
|---|----------|---------|--------|
| 1 | Regular-hours MARKET fill price; spread charged once or twice | REALISTIC (on the conservative side) | none |
| 2 | Extended-hours LIMIT fills; does a limit ever set the price | REALISTIC for equities; **BUG** in the multi-leg options branch | fixed (F3, F4) |
| 3 | Slippage/cost scaling with size vs ADV and tier; commission | GAP (no size/ADV term; unknown cap = cheapest tier) | proposal P3 |
| 4 | Partial fills; orders above a sane share of volume | GAP (always all-or-nothing, no volume or touch-size cap) | proposal P3/P4 |
| 5 | Dividends, splits, corporate actions on open positions | **BUG** (splits) / GAP (dividends): neither handled | proposals P1, P2 |
| 6 | Marks: last close vs live; `mark_is_estimated` in equity/P&L | REALISTIC | none |
| 7 | Cash, buying power, shorts; stale overnight/weekend prices | GAP (short proceeds spendable: 3.00x gross on 1x equity) | fixed (F1) |
| 8 | Idempotency: FILLED coid no-op; dedup registers only accepted | **BUG** (broker re-prices a FILLED retry) | fixed (F2) |
| 9 | Time handling: half days, holidays, pre/post sessions, DST | REALISTIC (one disclosed calendar edge) | none |

---

## 1. Regular-hours MARKET fills — REALISTIC (conservative)

* **Price = FMP `/quote` `price` (last trade), not bid/ask/mid.** `execution/fmp_paper_broker.py:370-379`
  (`raw_price = float(quote_data.get("price"))`), `fill_price = raw_price` at `:478`. FMP's
  `/quote` carries no bid/ask, so the last trade is the only real price available.
* **Spread is charged once, in the cost, not in the price.** `TieredCostModel.calculate_cost`
  (`execution/cost_model.py:86-96`) charges a half-spread by liquidity tier plus
  `slippage_bps_market_order` (5 bp) for market orders. The broker deducts the bundled
  `total_dollars` from cash (`fmp_paper_broker.py:476-478`, `commission_and_fees`) and records
  the fill at the raw last; the price itself is never moved. So the spread is paid exactly
  once. The entry cost is carried in `PaperPosition.entry_fees` and prorated into
  `realized_pnl` on close (data-layer.md "Entry costs and NaN guards").
* Measured per side, $10k order at $100 (fixture): large cap **5.50 bp buy / 5.79 bp sell**
  (0.5 bp half-spread + 5 bp slippage + SEC/TAF on the sell); mid 6.50/6.79; small 9.00/9.29;
  illiquid 15.00/15.29. A ~11 bp large-cap round trip is above the real cost of a small
  marketable order in a mega-cap (a quoted half-spread of ~0.5–1 bp), so paper costs err
  pessimistic for the names main_pipeline mostly trades. Not changed: pessimistic is the
  safe direction for a test bed, and the harness uses the same model
  (`validation/harness.py` → `TieredCostModel`), so paper and backtest agree.
* Stale prices: a fill needs a quote no older than `PAPER_FILL_MAX_QUOTE_AGE_SECONDS`
  (900 s; `fmp_paper_broker.py:389-423`). Not touched here (the stale-quote reject block is
  being changed on `paper-stale-quote-reject-hygiene`).
* Note for the operator: `sec_fee_rate=0.0000278` (`cost_model.py:24`, "as of 2024-2025") is
  a dated constant. I could not check the current SEC §31 rate from this container; on a
  sell it is 0.278 bp, so the error bound is below 0.3 bp per sell either way. Not changed.

## 2. LIMIT fills — REALISTIC for equities; BUG in the multi-leg branch

* **Extended hours (`pre`/`post`)**: LIMIT only (`fmp_paper_broker.py:597`), filled only from
  the injected shared `ExtendedQuoteBook` (`:600`), only while the wall clock is in the
  session before AND after the quote fetch (`:611-620`, `:662-670`), BUY at the **ask** /
  SELL at the **bid** (`:681-686`), marketable only when ask ≤ limit / bid ≥ limit (`:683`,
  `:686`, reject `ext_not_marketable` `:687-692`); the fill price is the touch, the limit
  only bounds it (`:700`). Cost uses `spread_paid=True` (`:362-364`, `cost_model.py:90-95`),
  so the spread already crossed in the price is not charged again. Quote validity
  (positive, not crossed, size > 0, age ≤ `PAPER_EXT_MAX_QUOTE_AGE_SECONDS`, printed after the
  session start, spread ≤ `PAPER_EXT_MAX_SPREAD_BPS`) is in `extended_quotes.py:240-260`,
  `:340-350`. REALISTIC.
* **Regular-hours equity LIMIT**: marketable against the last (`fmp_paper_broker.py:443-459`),
  fills at the last (`:478`), never at the limit. Half-spread charged, no market slippage
  (`cost_model.py:95`). REALISTIC (bounded by the limit).
* **BUG — multi-leg options LIMIT sets the fill price.** `fmp_paper_broker.py:276`:
  `exec_net_price = intent.limit_price if is_debit else -intent.limit_price`. After the
  marketability check passes, the order is booked AT the limit instead of at the legs' net
  price. That breaks CLAUDE.md's "a limit price bounds a fill, never sets it". Measured
  (fixture, debit spread: long leg 3.00, short leg 1.00, net debit 2.00, limit 2.50,
  1 contract): booked at **2.50**, cash debited **$251.30** instead of **$201.30**, i.e.
  $50.00 (25% of the debit) overpaid. Credit side: net credit 1.50, limit 1.20 → booked
  credit 1.20, cash **+$118.70** instead of **+$148.70**, $30.00 less received. → **F3**.
* **BUG — multi-leg leg price fabricated from the limit.** `fmp_paper_broker.py:239-240`: a
  leg with no price gets `limit_price / len(legs)`, a made-up number (CONSTRAINT #4), and the
  fill then goes through at it. Measured (fixture, 2 legs, no prices, limit 2.00): FILLED at
  2.00, cash −$201.30, from two invented 1.00 legs. → **F4**.
* No production caller sends multi-leg intents today (the options executor/desk was archived
  in step 3e/4b; `grep` finds no `OrderIntent(..., legs=...)` outside tests), so F3/F4 are
  latent: they change no current paper P&L, they stop a revived options path from booking
  wrong prices.

## 3. Cost scaling — GAP

* `TieredCostModel.calculate_cost` has **no order-size or volume term**: cost in bp is
  identical for 10, 1,000 or 100,000 shares (measured 5.50 bp each, large cap, $100).
  Tier comes only from `marketCap` (`cost_model.py:49-60`), not from ADV or spread.
* Unknown market cap → `"large_cap"`, the cheapest tier (`cost_model.py:51-52`;
  `fmp_paper_broker.py:432-433` passes None when FMP omits it). The comment there records the
  earlier decision (a fabricated 0.0 routed to "illiquid"); "unknown = cheapest" is still
  optimistic when it happens. Size: up to 9.5 bp/side understated if the name is really
  illiquid (15.00 vs 5.50 bp).
* Commission: `commission_per_share=0.0` (`cost_model.py:23`) — right for a zero-commission
  broker; the cost is in spread + slippage + SEC/TAF. REALISTIC on that point.
* Not fixed here (larger change) → **P3**.

## 4. Partial fills and size vs volume — GAP

* Every paper order is all-or-nothing: FILLED at the full qty or REJECTED
  (`fmp_paper_broker.py:545-553`, `filled_qty=intent.qty`); `cancel_order` returns False,
  there is no resting book (`:828-831`). No check against ADV, the quote's `volume`, or (in
  extended hours) the displayed touch size: `qty_over_touch_size` is recorded in
  `quote_context` (`:696-698`) but never enforced. By the code path above (not separately run), a
  500-share pre-market BUY against a 100-share ask fills all 500 at the ask with
  `qty_over_touch_size` 5.0; a real book would fill 100 there and walk the rest up.
* Materiality today: main_pipeline sizes small (probe 1% of equity; Kelly capped by
  `MAX_POSITION_WEIGHT`), so for large caps the participation is tiny. It matters for
  module sleeves picking smaller names and for thin extended-hours books.
* → **P3** (impact) and **P4** (touch-size cap in extended hours).

## 5. Corporate actions — BUG (splits), GAP (dividends)

Nothing in the paper store or the broker reads dividends or splits (`grep -i "dividend\|split"`
over `data/paper_account_store.py`, the broker and the three sleeve modules finds only string
`.split()` calls). Positions are marked at raw (unadjusted) quotes
(`paper_account_store.py:798-873`), so:

* **Dividends are never credited.** On the ex-date the quote drops by the dividend and the
  position loses it with no offsetting cash. Measured (fixture, 100 sh bought at $100,
  $1.00 dividend, ex-date mark $99.00): equity falls by $100.00 with no credit — paper P&L
  understated by **$100.00 = 1.00% of the position** per such dividend. For a buy-and-hold of
  an index ETF yielding *y* per year, paper return is understated by ~*y* per year. This
  biases the SPY forward-test sleeves against their own backtests, which earn on
  `dividend-adjusted` closes (`settings.FMP_BARS_ADJUSTMENT`), and any main_pipeline
  dividend payer held over an ex-date. (Shorts would be the mirror: a real short pays the
  dividend; paper never charges it.)
* **Splits are never applied — BUG.** Measured (fixture, 100 sh at $100, 4-for-1 split,
  post-split quote $25): qty stays 100, avg stays $100, unrealized **−$7,500.00** (−75%),
  account equity drops from ~$99,994 to **$92,494.50**. A real account would show the same
  value. That fake loss would hit the daily-loss check, the ATR stop and `RISK REDUCE`
  logic, and — if the position is then closed — a −75% trade bridged into the `trades`
  ledger that feeds Kelly. Frequency is low (a held name splitting), damage per event is
  large.
* Both need a corporate-actions source and a ledger → **P1** (splits, do first) and **P2**
  (dividends). Not fixed here: the brief lists a full corporate-actions ledger as a larger
  improvement.

## 6. Marks — REALISTIC

* Stocks are marked from `_fetch_stock_prices` → `pilots.price_provider.get_latest_prices` →
  `CompositeProvider.get_quotes_batch` (`paper_account_store.py:44-62`): a live quote in
  regular hours, the last close otherwise (disclosed in execution.md: marks stay `/quote`
  outside RTH). Frozen quotes are dropped (data-layer.md, 2026-11-20).
* No real mark → valued at cost basis so equity stays defined, flagged in
  `last_unpriced_symbols` and `PositionSnapshot.mark_is_estimated`
  (`paper_account_store.py:858-873`, `:1206-1231`). Consumers refuse to act on such
  P&L: the risk gate (`execution/risk_gate.py:400-420`, `:482`), every sleeve
  (`forward_test_sleeves.py:135`, `:335`; `module_sleeves.py:331`; `rule_arm_sleeves.py:1491`),
  main_pipeline's start-of-day equity (`main_orchestrator.py:1802`), and the circuit-breaker
  sampler. `AccountSnapshot` itself carries no flag, so a consumer reading `equity` alone
  can't tell — the current consumers all also read the positions. REALISTIC.

## 7. Cash, buying power, shorts, stale prices — GAP (fixed: F1)

* `buying_power` is plain cash (`paper_account_store.py:889-914`, `:1258-1264`).
* **Short-sale proceeds are spendable cash.** A stock short (`allow_short`, forward-test
  sleeves: `forward_test_sleeves.py:363`, `:763`) checks `collateral_required = qty × price`
  against cash (`paper_account_store.py:1726-1730`, `fmp_paper_broker.py:54-62`), then
  credits the proceeds to `cash_balance` (`:1732-1733`). Nothing reserves them, so the next
  BUY can spend them (`:1639-1644` checks only `cash_balance`). Measured (fixture, $100k
  account): short $100k → cash **$199,942**, buying power **$199,942**, equity $99,942; then a
  $199k long BUY **fills** → gross **$299,000 = 3.00× equity** in an account the docs call
  cash-collateralised. No real broker allows that (Reg T initial margin caps a margin
  account near 2× gross; a cash account cannot short). → **F1**.
* No borrow fee is charged on paper shorts (real general-collateral borrow is cheap but not
  free; hard-to-borrow names are expensive). Noted in P2.
* Overnight / weekend prices: a regular fill needs a fresh quote (§1); an extended fill
  needs a quote printed after its own session's start (`extended_quotes.py:251`) and at most
  300 s old; marks outside RTH are the last close (§6). No fill is ever priced at a stale
  overnight or weekend price. REALISTIC.

## 8. Idempotency — dedup REALISTIC; BUG in the broker (fixed: F2)

* `OrderManager` registers a coid only for PENDING/ACCEPTED/PARTIALLY_FILLED/FILLED
  (`execution/order_manager.py:82-89`, `:375-386`); REJECTED/ERROR stay retryable. Correct.
* The store makes a FILLED coid a no-op (`paper_account_store.py:1556-1563`, `_already_filled`
  `:2385-2390`) and never overwrites a FILLED row (`:2419-2429`). Correct.
* **BUG — the broker re-prices a FILLED retry.** `FMPPaperBroker.submit_order` fetches a new
  quote and computes new costs *before* calling `apply_fill`; the store's no-op returns
  True; the broker then returns FILLED **at the new quote** and pushes a second `fill` event.
  Measured (fixture): first fill @ 100.00, retry with the quote at 105.00 → result
  **FILLED @ 105.00**, ledger still FILLED @ 100.00, **2** fill events for one fill. With a
  stale quote on the retry the broker returns **REJECTED** ("Stale quote") for an order that
  is in fact FILLED. Reachable when the same coid is resubmitted from a new `OrderManager`
  (a daemon restart inside the 60 s coid bucket, or any caller building a fresh manager).
  A caller that books the result (entry decisions, logs, sleeve fill handling) records a
  price the ledger never had. → **F2**.

## 9. Time handling — REALISTIC

* Sessions: `shared/market_hours.py:289-340` `paper_session` — pre 04:00–09:30 ET, regular,
  post 16:00–20:00 (13:00–17:00 on an early-close day), None overnight/weekend/holiday;
  `paper_session_window` `:343-376` gives the UTC bounds. All in `ZoneInfo("America/New_York")`
  (`:14`, `:19`), so DST transitions are handled by the tz database.
* Holidays: `holidays.NYSE()` (`:225-258`); unknown calendar → None (fail closed).
* Half days: `nyse_early_close` (`:261-286`): July 3, Black Friday, Dec 24 when trading
  days. Fixture check: 2026-11-27 (Friday after the 26th) → early close. Disclosed edge
  (in its docstring): a year where NYSE closes early on another day (e.g. a July 2 before an
  observed July 5) is not modelled. On such a day the regular path still needs a <15 min old
  quote, which bounds the damage.
* Regular-hours gating for submission is `is_us_market_open_now` (FMP `isMarketOpen`, 60 s
  cache; offline fallback has no half-day data, corrected by `paper_session`'s 13:00 rule).

---

## Fixes in this PR (most impactful first)

| ID | Fix | Commit subject |
|----|-----|----------------|
| F1 | Stock short-sale proceeds are reserved: buys and new shorts are checked against `cash − Σ open stock-short proceeds`; `buying_power` reports that free cash | `paper: reserve stock short-sale proceeds from buying power` |
| F2 | A FILLED client_order_id resubmitted to `FMPPaperBroker` returns the stored fill (price/qty/time from the ledger), fetches no quote, emits no event | `paper: a FILLED client_order_id retry returns the stored fill` |
| F3 | Multi-leg LIMIT books at the legs' net price; the limit only bounds it | `paper: multi-leg limit bounds the fill, never sets it` |
| F4 | A multi-leg leg without a real price rejects the order instead of borrowing `limit / n` | `paper: never fabricate a multi-leg leg price from the limit` |

## Proposals (not done here), with estimated payoff

* **P1 — split adjustment (do first).** Once per session, for each open paper stock position,
  read FMP's split history (stable `splits?symbol=` — check the plan covers it; else the
  yfinance `splits` series via `data/market_data.py`) and, for a split with an effective date
  after `entry_ts` not yet applied, multiply `qty` by the ratio and divide `avg_entry_price`
  (and entry snapshot price) by it, recorded in a `paper_corporate_actions` table keyed by
  (symbol, strategy_id, action date) for idempotency. Payoff: removes a −(1 − 1/ratio) fake
  loss per held split (−75% for 4:1) and the stop/RISK-REDUCE/Kelly damage that follows.
  Rare but catastrophic; ~1 day of work with tests.
* **P2 — dividend credits (and short dividend debits, borrow fee).** Same ledger: on each
  ex-date while held, credit `qty × amount` to cash (debit for shorts), add it to the
  position's accrued income so `_record_closed_trade` counts it in `realized_pnl` (Kelly sees
  total return, like the dividend-adjusted backtests). Payoff: removes a ~yield-per-year
  understatement (≈1.2–1.5%/yr for SPY-like holdings; 1.00% of position per $1 dividend on a
  $100 fixture) and the paper-vs-backtest bias on the SPY sleeves. ~1–2 days.
* **P3 — volume-aware impact.** Add a participation term to `TieredCostModel`
  (e.g. square-root impact `k·σ·sqrt(qty/ADV)` with ADV from the FMP quote's `avgVolume`,
  unknown ADV → a conservative tier, never the cheapest), and cap paper orders at a
  configurable share of ADV (reject or partial-fill the rest). Must change the harness and
  paper together (single source of truth). Payoff: realistic costs for module sleeves'
  smaller names and any future larger account; negligible for today's 1% probes in mega-caps.
* **P4 — extended-hours touch-size cap.** Fill at most the displayed touch size at the
  touch (or reject `ext_size_exceeds_touch`); `qty_over_touch_size` is already measured, so
  first look at its live distribution in `paper_orders`/entry snapshots before choosing.
* **P5 — `AccountSnapshot.mark_is_estimated`.** Carry "equity includes a cost-basis mark" on
  the account snapshot itself so an equity-only consumer can't miss it.

## Follow-up status (re-checked against main `b2406cd`, 2026-11-26)

| Item | Status |
|------|--------|
| P1 splits | Done: #1457, #1479, #1482 (`execution/paper_corporate_actions.py`, `PaperCorporateActionsStep`) |
| P2 dividends | Done: #1457 / #1479 (accrued on the ex-date, paid on the pay date, shorts owe it). Borrow fee deliberately not modelled: neither FMP nor Yahoo publishes borrow rates (`docs/known_issues/paper_corporate_actions_2026_11.md`) — operator item |
| P3 volume-aware impact | Done: #1461 / #1481 (square-root impact, per-day participation cap, unknown cap → mid tier) |
| P4 extended-hours touch-size cap | Covered by decision: the touch size stays a disclosure because FMP's aftermarket sizes may be round lots; the binding extended-hours cap is ADV-based (#1461, `fmp_paper_broker.py` comment) |
| P5 `AccountSnapshot.mark_is_estimated` | Done in this follow-up (`docs/known_issues/paper_account_snapshot_estimated_mark_2026_11.md`) |
| SEC §31 rate constant | Still open, operator item (`cost_model.py:25` still says "as of 2024-2025"); P10's calibration report (#1459) compares the model to real fills |

## Operator items (out of my scope)

* None of the fixes touch the Robinhood queue, the agentic paths, the risk gate's decisions,
  the kill switch, `DANGEROUS_KEYS` or real-money defaults.
* The SEC §31 rate constant (§1) — verify against the current SEC fee advisory.
* Stale-quote reject block (`fmp_paper_broker.py:389-423`) left alone for
  `paper-stale-quote-reject-hygiene`; nothing found there that needs a finding.

## Fixture (reproduces every "measured" number above)

`/tmp/.../scratchpad/audit_fixtures.py` during the session; the same scenarios are now the
regression tests (`tests/test_paper_fill_realism_audit_2026_11.py`) for F1–F4 and the
before/after tables in the PR. Q1/Q5 numbers come from `TieredCostModel()` defaults and an
`FMPPaperBroker` on a temp SQLite DB with `fmp_client.quote` and
`pilots.price_provider.get_latest_prices` patched.
