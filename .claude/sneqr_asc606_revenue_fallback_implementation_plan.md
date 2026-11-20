# SNEQR: read ASC 606 revenue in the gross-profit fallback

## Context
`SNEQR_LIVE_QUALITY_FACTS_ENABLED` was turned on 2026-11-20. In its first cycle (14:11 ET), only 5 of 36 tickers had both quality inputs.
- Most of the gap is honest. Banks, mortgage REITs, BDCs and lenders have no gross profit.
- One part is a bug in `data/sneqr_quality_facts.py`. When `GrossProfit` isn't tagged, the fallback computes revenue minus cost of revenue. But it reads revenue only from `Revenues` / `SalesRevenueNet`.
- Since ASC 606 (2018), most US filers tag revenue as `RevenueFromContractWithCustomerExcludingAssessedTax`. Checked against live SEC data: MPC (with `CostOfGoodsAndServicesSold`) and PBF (with `CostOfRevenue`) both have revenue and cost, yet get NaN.
- The same miss very likely explains part of the backtest's 36/100 tickers that never get gross profitability.

This counts as an enhancement to an existing signal's inputs, which the freeze allows since #1234. It still changes scores, so it goes through a PR and a validation re-run. The flag is already on in live.

**Left as NaN on purpose (CONSTRAINT #4):**
- **XOM:** has `Revenues` but only `CostsAndExpenses`, which is total costs, not COGS. Revenue minus that is operating profit, not gross profit.
- **V and AAL:** report no cost-of-revenue line at all.
- **Banks and REITs:** no gross profit. They keep being ranked on accrual quality alone.

## Changes
1. **`data/sneqr_quality_facts.py`**
   - Set `_REVENUE = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet")`.
   - Keep `Revenues` first. It is total revenue (the Novy-Marx / Compustat REVT convention). `_best_flow` already picks the latest-ending twelve-month value, with ties broken by list order.
   - `SNEQR_US_GAAP_CONCEPTS` is derived from the groups, so the live cache automatically keeps the new tag.
   - Update the `fetch_sneqr_quality_facts` docstring.
2. **`data/sneqr_live_quality_facts.py`**
   - Bump `CACHE_SCHEMA_VERSION`. Cache entries trimmed under the old tag set lack the new tag; without the bump they would keep giving NaN for up to 24 h.
   - `_read_cache` already treats a schema mismatch as a miss, so no other change is needed.
   - Expect about 36 EDGAR re-fetches in the next cycle, within the existing 60 s budget.
3. **Tests**
   - `tests/test_sneqr_quality_facts_periods.py`: a filer with only `RevenueFromContract…` plus `CostOfRevenue` gets GP = rev − cost.
   - Same file: when `Revenues` and the ASC 606 tag tie on period end, `Revenues` wins.
   - Same file: `CostsAndExpenses` alone still gives NaN.
   - `tests/test_sneqr_live_quality_facts.py`: an old-schema cache entry is a miss, and a trimmed payload keeps the new tag. The existing trimmed-equals-full contract test covers the rest.
   - The existing lookahead perturbation tests must stay green.
4. **Validation re-run.** Run from the main checkout, which has `.env`. Same settings as 2026-11-20 (`--start 2005-01-01 --n-cpcv-splits 15 --n-test-splits 4 --workers 1 --json`). Record:
   - the new gate numbers;
   - the new count of tickers with both ratios (was 62/100) and the per-sector breakdown.
5. **Docs**
   - `docs/signals/sector_quality_rank.md`: a new Backtest Validation entry.
   - `docs/VALIDATION_STRATEGY_FIX_LOG.md`: a new entry.
   - `docs/known_issues/sneqr_missing_quality_inputs_2026_11.md`: a coverage note.
   - PR artifacts: `.claude/sneqr_asc606_revenue_fallback_{implementation_plan,walkthrough}.md`.

## Verification
- Targeted:
  - `pytest tests/test_sneqr_quality_facts_periods.py tests/test_sneqr_live_quality_facts.py tests/test_sector_quality_rank.py tests/test_refresh_validations.py -k "Sneqr or SectorQuality or sneqr"`.
  - Then `make local-ci`, alone, with `PYTEST_XDIST_AUTO_NUM_WORKERS=4`. Paste its table into the PR.
- Live check: recompute inputs from fresh EDGAR for MPC and PBF (gross profitability not NaN, a plausible 0.05–0.4). XOM, V and AAL stay NaN.
- Gate: if the re-run still passes, merge. If it fails, report it honestly. Then ask whether to turn the live flag back off before merging.
- After merge: the daemon needs a restart to load the code. That's yours to do (or someone you choose). Then check the next cycle's "N/36 tickers with both ratios" line.
