# Paper volume-aware fills — walkthrough

Branch `paper-volume-aware-fills`, base `origin/main` @ `13d461e`. Plan:
`.claude/paper_volume_aware_fills_implementation_plan.md`. Closes audit P3 and P4
(`.claude/paper_fill_realism_audit_2026_11_findings.md`, verdicts 3 and 4).

## What changed

| Area | Change |
|------|--------|
| `execution/cost_model.py` | `IMPACT_Y = 1.0` (square-root law, cited); `calculate_cost(..., *, market_impact=False, adv_shares=None, daily_vol=None, unknown_cap_tier=None)`; impact keys returned only when asked for; `get_liquidity_tier(cap, unknown_tier=None)` |
| `execution/paper_liquidity.py` (new) | ADV + daily vol from daily bars (window ending yesterday, ≥10 sessions), FMP profile `averageVolume`/`marketCap` fallback; per-(symbol, ET day) cache, incomplete results retried after 600 s |
| `execution/fmp_paper_broker.py` | `_volume_plan`: participation cap → partial fill (or reject when it rounds to 0); impact inputs; unknown cap → profile → `mid_cap`; `OrderResult.fill_context`; short collateral on filled qty. Stale-quote block untouched |
| `execution/broker_base.py` | `OrderResult.fill_context: Optional[dict] = None` |
| `data/paper_account_store.py` | `apply_fill(ordered_qty=)` records ordered vs filled qty; `_TERMINAL_FILL_STATUSES` = filled + partially_filled for idempotency, the overwrite guard and `get_filled_order` |
| `settings.py` | `PAPER_FILL_MAX_ADV_PARTICIPATION` 0.05, `PAPER_EXT_MAX_ADV_PARTICIPATION` 0.005, `PAPER_FILL_MARKET_IMPACT_ENABLED` True (all paper-only, default on) |
| Tests | new `tests/test_paper_volume_aware_fills.py` (32 tests); two `test_fmp_paper_broker_extended.py` insufficient-funds tests now use an unknown touch size so they still reach the funds check; root conftest `_stub_paper_liquidity_network_in_tests` + `real_paper_liquidity` marker; cache registered in `tests/_process_global_caches.py` |
| Docs | `docs/architecture/execution.md`, `docs/known_issues/paper_unknown_market_cap_tier_2026_11.md`, `docs/HOW_TO_GUIDE.md` §11, regenerated `docs/settings_field_census.*`, `docs/settings_liveness.json` |

## Decisions and why

* **ADV source.** FMP's stable `/quote` has no `avgVolume` (live AAPL row checked 2026-11-25:
  `price, volume, marketCap, priceAvg50, priceAvg200, timestamp, …`). `/profile` has `averageVolume`.
  So ADV = daily bars (primary) or the profile (fallback). Never the quote, never a default.
* **k / Y.** The brief's `impact_bps = k·sqrt(participation)` is used in its literature form
  `Y·σ·sqrt(Q/V)` so that k = Y·σ uses the symbol's own measured volatility instead of one constant
  for every stock. Y = 1.0: Tóth et al. 2011 (Phys. Rev. X 1, 021006), Tóth–Eisler–Bouchaud (options,
  arXiv:1602.03043) and Zarinelli et al. (arXiv:1412.2152) all report Y "of order unity"; 1.0 is the
  conservative end. I could not open the papers from this container (arxiv.org not reachable), so the
  "order unity" statement comes from search-result abstracts of those papers, not from reading the tables.
* **Partial fill vs reject.** Partial. `OrderManager` registers `PARTIALLY_FILLED`; every paper caller
  books cash from `filled_qty`; sleeves re-target each cycle so the remainder is worked next cycle. The
  one gap was the store: it treated only FILLED as spent, so a retried partial would have filled again.
  Fixed by making a paper partial terminal (IOC semantics; there is no resting book).
* **Unknown cap → mid, paper only.** The class default stays `large_cap` because every backtest caller
  passes no cap by convention; changing it would move them all. The broker passes `unknown_cap_tier`.
* **Extended-hours touch size** read as shares (FMP doesn't document the unit; AAPL showed 71/15). If it
  is really round lots, the cap is 100× too tight: a known, disclosed risk; revisit with live
  `qty_over_touch_size` data.
* **ADV unknown → no cap**, not a reject: a bar/profile outage must not stop paper trading; the reason
  is in `fill_context.notes` and logged.

## Before / after (measured)

Script: `volume_fills_fixture.py` (session scratchpad), run unchanged on an `origin/main` worktree and
on this branch. Fixture inputs are illustrative, not market data. Starting cash and paper store are a
fresh temp DB per scenario.

| Scenario | Tree | Filled | Buy cost | Sell cost | Round-trip P&L (gross) |
|----------|------|--------|----------|-----------|------------------------|
| Liquid large cap: 100 sh @200→202, cap $3T, ADV 50M, σ≈1.5% | before | 100 | $11.00 (5.50 bp) | $11.69 | **$177.31** ($200) |
| | after | 100 | $11.44 (5.72 bp; impact 0.22 bp) | $12.13 | **$176.44** ($200) |
| Thin small cap: 15,000 sh @10→10.5, cap $500M, ADV 200k, σ≈4% | before | 15,000 | $135.00 (9.00 bp) | $148.62 | **$7,216.38** ($7,500) |
| | after | **10,000** (partially_filled, 5% ADV) | $1,007.66 (100.77 bp; impact 91.77 bp) | $1,062.63 | **$2,929.71** ($5,000) |
| Unknown cap: 100 sh @50→51, no cap in quote or profile, ADV unknown | before | 100 | $2.75 (5.50 bp, large tier) | $2.96 | **$94.29** |
| | after | 100 | $3.25 (6.50 bp, mid tier) | $3.47 | **$93.28** |
| Extended hours: pre-market BUY 500 LIMIT 100.2, ask 100.1 × 200, ADV 1M | before | 500 @100.1 | cash out $50,050.00 | – | mark-to-bid −$100.00 |
| | after | **200** @100.1 (touch_size cap) | cash out $20,020.00 | – | mark-to-bid −$40.00 |

Backtest side (same script): `StrategyValidationHarness._apply_cost_model` on a 50-point fixture at
turnover 0.2 → net sum 0.039 and cost 0.00022 per observation **before and after**; `calculate_cost`
with no new keywords for buy/sell × caps {None, 3e12, 5e9, 5e8, 1e8} → identical bps before and after
(5.5 / 6.5 / 9.0 / 15.0 buy, 5.7946 … 15.2946 sell).

## Harness / deployability disclosure

`validation/harness.py` holds a `TieredCostModel` but `_apply_cost_model` charges a flat
11 bp × turnover and never calls it, so **no harness cost moves and no deployability verdict changes**
for any registered strategy. The other model callers (`lab_books`, `paper_rules_replay`,
`simulation_engine`, `pairs/simulation`, `rule_shadow`, `rule_study_read`) pass none of the new
keywords: unchanged dict and numbers. What does move: **paper** fills (main_pipeline, the forward-test,
module and rule-arm sleeves, manual paper trades), so paper realized P&L, and through
`entry_fees`/`realized_pnl` the `trades` ledger that feeds Kelly, now carry the impact term and the
mid-tier unknown-cap cost. Paper is therefore more pessimistic than the backtests for thin names and
large participations, a known divergence until backtests get per-trade ADV.

## Verification

* 110 test files (every file importing `execution/cost_model.py`, `execution/fmp_paper_broker.py` or
  `data/paper_account_store.py`; every file importing `validation/harness.py`; the new file; the
  process-cache, network-guard, census, liveness and artifact-naming guards), offline:
  **3896 passed, 3 skipped, 0 failed** (231.75 s, `-n 8 -m "not network"`).
* `.venv/bin/python scripts/local_ci.py --profile quick`: lint PASS, webapp-typecheck PASS,
  webapp-test PASS, webapp-build PASS, bandit PASS, ml-audit / ml-lookahead SKIPPED (no watched path).
* Not run: the nightly profile (network/slow tests), and any live FMP fill.
