# Walkthrough: SNEQR reads IFRS filers

Plan: `.claude/sneqr_ifrs_fallback_implementation_plan.md`.

## What changed
- `data/sneqr_quality_facts.py`:
  - New IFRS concept groups and `SNEQR_IFRS_CONCEPTS`. `_CONCEPT_GROUPS` and `SNEQR_CONCEPTS_BY_NAMESPACE` are keyed by taxonomy.
  - New `sneqr_taxonomy(facts)`: returns `us-gaap` if the filer tags any SNEQR concept there, otherwise `ifrs-full` if it tags any there, otherwise None.
  - `sneqr_quality_ratios_asof` reads every value (assets, flows, the gross-profit fallback) in that one taxonomy. The `_best_flow` and `_same_period_flows` helpers gained a `namespace` argument.
  - `fetch_sneqr_quality_facts` scans filed dates in the chosen taxonomy.
- `data/sneqr_live_quality_facts.py`:
  - `trim_companyfacts` keeps the SNEQR tags from both taxonomies.
  - `CACHE_SCHEMA_VERSION` 3 → 4.

## Behavior
- US GAAP filers are unchanged. The backtest gate is bit-identical: Sharpe 0.9110345823641779.
- USD only: an IFRS filer reporting in another currency stays NaN.
- The two taxonomies are never mixed. A US GAAP filer with stray `ifrs-full` points never uses them to fill a gap.
- On by default. There is no setting.

## Evidence
- Real EDGAR data (full companyfacts files saved earlier this session):
  - SHEL: accrual ratio 0.0668, gross profitability NaN (no `CostOfSales`).
  - CMCL: NaN live, because its data is past the 548-day cap. With no cap: 0.054 and 0.221.
  - ABR: unchanged.
  - Trimmed and full files give identical ratios.
- New tests:
  - 7 in `tests/test_sneqr_quality_facts_periods.py`, including a non-vacuous IFRS lookahead perturbation.
  - 2 in `tests/test_sneqr_live_quality_facts.py`: a trimmed IFRS file keeps its IFRS tags, and the schema is 4.
- Gate: deployable=True, Sharpe 0.911, PBO 0.000, DSR 1.000, MaxDD 22.3%, coverage 100/100.

## Limits
- Twelve-month points from a 6-K are not excluded the way those from a 10-Q are. A mis-dated one could only make the same-period match fail (NaN).
- Non-USD IFRS filers are not read.
