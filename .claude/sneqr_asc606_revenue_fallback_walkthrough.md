# SNEQR ASC 606 revenue fallback: walkthrough

## What changed
- `data/sneqr_quality_facts.py`: `_REVENUE` gains `RevenueFromContractWithCustomerExcludingAssessedTax` (after `Revenues`, before `SalesRevenueNet`). `SNEQR_US_GAAP_CONCEPTS` picks it up automatically.
- `data/sneqr_live_quality_facts.py`: `CACHE_SCHEMA_VERSION` 1 → 2, so cache entries trimmed without the new tag are re-fetched (about 36 EDGAR requests on the first cycle after restart, within the 60 s budget).
- Tests:
  - ASC 606 tag feeds the fallback.
  - `Revenues` wins a tie.
  - `CostsAndExpenses` is never used as COGS.
  - An old-schema cache entry is a miss.
  - Trimmed payloads keep the new tag.

## Evidence
- Live check, fresh EDGAR data as of 2026-11-20:
  - MPC gross profitability now 0.271, PBF 0.201 (were NaN).
  - XOM, V, AAL, AM and PK still NaN, as intended.
- Validation re-run, same settings as earlier 2026-11-20:
  - Sharpe 0.874, PBO 0.000, DSR 1.000, MaxDD 23.1%, price coverage 100/100, `deployable=True`.
  - Tickers with both ratios: 62 → 66 of 100.

## Not done
- The daemon needs a restart to load the code (operator's step).
- Banks, REITs and utilities still have no gross profit and are ranked on accrual quality alone. That is correct, not a gap to fill.
