# Paper volume-aware fills — implementation plan

Branch `paper-volume-aware-fills` (from `origin/main` @ `13d461e`). Operator-approved brief
(coordinated paper-trading improvement wave). Source: `.claude/paper_fill_realism_audit_2026_11_findings.md`
verdicts 3 and 4, proposals P3 and P4.

## Facts checked before designing

* FMP stable `/quote` has **no** `avgVolume` (live AAPL row: `price, volume, marketCap,
  priceAvg50, priceAvg200, timestamp, ...`). `/profile` carries `averageVolume` and `marketCap`.
  So ADV comes from daily bars (primary, via `data/market_data.py::get_provider().get_daily_bars_between`,
  FMP-first) or the FMP profile's `averageVolume` (fallback). Nothing is fabricated.
* `aftermarket-quote` `bidSize`/`askSize` are small integers (AAPL: 71 / 15). FMP does not document the
  unit; treated as **shares** (the tighter, conservative reading), disclosed.
* `TieredCostModel` is shared by `validation/harness.py`, `validation/lab_books.py`,
  `validation/paper_rules_replay.py`, `simulation_engine.py`, `pairs/simulation.py`, `execution/rule_shadow.py`,
  `execution/rule_study_read.py`, scripts. All of them call it without ADV and (mostly) without a market cap.
  Changing the class-wide unknown-cap tier or adding an always-on impact term would silently move every
  backtest and the deployability verdicts.
* Partial fills: `OrderManager` already registers `PARTIALLY_FILLED`; every caller (main_pipeline
  `_fill_cash_delta`, forward-test / module / rule-arm sleeves) books cash from `filled_qty`, and the sleeves
  rebalance to target every cycle, so an unfilled remainder is re-ordered next cycle (a real work-up). The
  store writes `qty = filled_qty` and treats only FILLED as terminal for idempotency, so it needs a small change.

## Design

### (a) Market impact in `TieredCostModel` (opt-in inputs, harness unchanged)
* `calculate_cost(..., adv_shares=None, daily_vol=None, unknown_cap_tier=None)`.
* Square-root law (Tóth et al. 2011, Phys. Rev. X 1, 021006; Tóth, Eisler & Bouchaud 2016 for options;
  Zarinelli et al. 2015): impact = Y · σ_daily · sqrt(Q / V), Y "of order unity". Use **Y = 1.0**
  (upper end of the reported order-unity range = conservative), σ = the symbol's own measured daily
  log-return std, V = ADV in shares.
* Unknown ADV or σ → no impact term and an explicit `impact_note` reason, never 0 presented as measured.
* Not charged when `spread_paid=True` (extended-hours fills at the displayed touch, capped at its size).
* New keys (`impact`, `impact_bps`, `participation`, `impact_note`) are returned only when the caller passes
  ADV/σ, so existing dict consumers (and the harness) see the identical dict.

### (b) Participation cap, paper only, default ON
* `PAPER_FILL_MAX_ADV_PARTICIPATION` = 0.05 (regular hours), `PAPER_EXT_MAX_ADV_PARTICIPATION` = 0.005
  (extended hours, also capped at the displayed touch size). 0 disables either.
* Above the cap → **partial fill** up to the cap (IOC: remainder cancelled), `OrderStatus.PARTIALLY_FILLED`,
  `paper_orders.qty` = ordered, `filled_qty` = filled. Cap rounds to 0 → REJECTED with reason.
* Why partial, not reject: callers already account from `filled_qty`; the sleeves re-target next cycle;
  a reject would leave a thin name untradeable forever and re-send the same oversized order every cycle.
  Store change: PARTIALLY_FILLED is terminal for paper (IOC), so `_already_filled`, the overwrite guard
  and `get_filled_order` treat it like FILLED (a retry of the same coid must never fill twice).
* ADV unknown → no cap (logged reason in `OrderResult.fill_context`). Extended hours: touch size
  if known, ext-participation × ADV if known, the tighter of the two; neither → no cap, logged.

### (c) Unknown market cap
* Quote `marketCap` → else FMP profile `marketCap` (same cached liquidity lookup) → else the **mid_cap**
  tier via `unknown_cap_tier="mid_cap"`, logged. Paper broker only; class default stays `large_cap` for the
  backtest callers (disclosed; no deployability verdict moves).

### Liquidity lookup: new `execution/paper_liquidity.py`
* `get_liquidity(symbol) -> LiquidityInfo(adv_shares, adv_source, daily_vol, vol_source, market_cap,
  market_cap_source, notes)`; bars over the last ~45 calendar days ending yesterday (no partial today bar),
  ≥10 sessions; profile only when ADV or cap still missing. Cached per (symbol, ET date) under a lock;
  failures are not cached for long (no stuck "unknown"). Seams `_fetch_daily_bars` / `_fetch_profile`
  stubbed by a root-conftest autouse fixture (network-free tests); cache registered in
  `tests/_process_global_caches.py`.

### Broker edits
Only after the quote/limit checks and in the cost/fill section; the stale-quote fallback block
(`paper-stale-exit-bid-ask` worker) is untouched.

## Verification
* Tests: new `tests/test_paper_volume_aware_fills.py`; every test importing `execution/cost_model.py`,
  `execution/fmp_paper_broker.py`, `data/paper_account_store.py`; offline harness tests.
* `.venv/bin/python scripts/local_ci.py --profile quick`; regenerate `docs/settings_*` if the census says stale.
* Before/after fixture script: liquid large cap, thin small cap, extended-hours order; harness cost fixture
  before/after (expected identical).

## Documentation
`docs/architecture/execution.md`, `docs/known_issues/paper_unknown_market_cap_tier_2026_11.md`,
`docs/HOW_TO_GUIDE.md` paper section, PR "Paper behaviour changed" section, walkthrough.
