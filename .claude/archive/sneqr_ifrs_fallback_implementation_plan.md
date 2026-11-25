# SNEQR: read IFRS filers

## Context
After #1263, SNEQR ranked 29 of 36 live tickers. SHEL was the one remaining gap with
data behind it. It files a 20-F with `ifrs-full` facts and no `us-gaap` facts, and SNEQR read
only `us-gaap`. The operator approved the change on 2026-11-21.

## Change
1. `data/sneqr_quality_facts.py`:
   - New IFRS concept groups:
     - Net income: `ProfitLoss`
     - Operating cash flow: `CashFlowsFromUsedInOperatingActivities`
     - Assets: `Assets`
     - Gross profit: `GrossProfit`, or `Revenue` minus `CostOfSales`
   - New `SNEQR_IFRS_CONCEPTS`, `SNEQR_CONCEPTS_BY_NAMESPACE` and `sneqr_taxonomy(facts)`.
   - A filer is read in exactly one taxonomy: `us-gaap` if it tags any SNEQR concept there,
     otherwise `ifrs-full`. The two are never mixed within one filer.
   - USD only. An IFRS filer reporting in another currency stays NaN.
   - `fetch_sneqr_quality_facts` scans filed dates in the chosen taxonomy.
2. `data/sneqr_live_quality_facts.py`:
   - `trim_companyfacts` keeps the SNEQR tags from both taxonomies.
   - `CACHE_SCHEMA_VERSION` 3 → 4, so schema-3 entries (us-gaap only) re-fetch once.
3. On by default (2026-11-21 policy). No setting.

## Expected effect
- **SHEL:** accrual ratio 0.0668 from real EDGAR data. No gross profitability, because it
  presents costs by nature and reports no `CostOfSales`.
- **CMCL:** stays NaN live; its latest 20-F data (FY2024) is past the 548-day cap.
- **Live:** 29 → 30 ranked.
- **Backtest:** the 100-name universe is US GAAP filers, so the gate re-run should be
  unchanged.

## Not covered
6-K interim twelve-month points are not excluded from "fiscal year" the way 10-Q points are.
A mis-dated one could only make the same-period match fail, giving NaN, never a wrong value.

## Tests
- IFRS accrual ratio.
- IFRS revenue minus cost of sales.
- IFRS filer without cost of sales.
- A us-gaap filer is never mixed with IFRS facts.
- A non-USD IFRS filer stays NaN.
- Taxonomy selection.
- IFRS lookahead perturbation (non-vacuous).
- A trimmed IFRS payload keeps the IFRS tags and gives identical ratios.
- Schema is 4.

## Verification
- Targeted suites.
- Gate re-run.
- `make local-ci`.
- Live cycle: expect 30 ranked, with SHEL added.

## Docs
- `docs/signals/sector_quality_rank.md`
- `docs/VALIDATION_STRATEGY_FIX_LOG.md`
- `docs/known_issues/sneqr_missing_quality_inputs_2026_11.md`
- Walkthrough
