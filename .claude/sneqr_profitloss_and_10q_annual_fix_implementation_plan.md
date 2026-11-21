# SNEQR: ProfitLoss net-income fallback and 10-Q "fiscal year" fix

## Context
After the ASC 606 fix (#1244), the first live cycle had 7/36 tickers with both
SNEQR ratios and 27 with at least one. A review of the 29 tickers missing a
ratio found two input bugs. The rest of the gap is honest: no SEC CIK, no
gross-profit line, a SPAC with no full fiscal year, or an IFRS filer.

1. **ABR**: `NetIncomeLoss` was last tagged in 2016. The filer now tags
   consolidated `ProfitLoss`, so net income looked ten years stale and the
   accrual ratio was NaN.
2. **PSEC**: its Q1 10-Q (filed 2026-11-04) tags a mis-dated twelve-month
   net income for 2025-09-01..2026-08-31, against a June fiscal year.
   `fundamentals_crosscheck.edgar_latest_annual` took any ~one-year span as a
   fiscal-year total. Net income's "fiscal year" therefore ended 08-31 while
   cash flow's ended 06-30, and the same-period match returned NaN.

## Changes
1. `data/sneqr_quality_facts.py`: set `_NET_INCOME = ("NetIncomeLoss", "ProfitLoss")`.
   `NetIncomeLoss` wins a tie. `ProfitLoss` has the same consolidated scope as
   operating cash flow.
2. `data/fundamentals_crosscheck.py`: new `_is_fiscal_year_point`, which
   accepts a ~one-year span unless it comes from a 10-Q. Used by
   `edgar_latest_annual` and by `edgar_ttm`'s Q4-derivation annuals.
   Points with no `form` are kept.
3. `data/sneqr_live_quality_facts.py`: `CACHE_SCHEMA_VERSION` 2 -> 3. An entry
   with an older integer schema now logs at INFO and is re-fetched, instead of
   logging a "malformed" WARNING per ticker.
4. Tests:
   - ProfitLoss fallback, and the NetIncomeLoss tie-break.
   - The PSEC-shape 10-Q twelve-month point.
   - `edgar_latest_annual` skips a 10-Q twelve-month point.
   - A trimmed payload keeps `ProfitLoss`; an older-schema entry logs INFO.
   - Each new test was shown to fail on the old code.
5. Gate re-run with the same settings as the 2026-11-20 runs.
6. Docs: `docs/signals/sector_quality_rank.md`, `docs/VALIDATION_STRATEGY_FIX_LOG.md`,
   `docs/known_issues/sneqr_missing_quality_inputs_2026_11.md` (with the live
   7/36 result from 2026-11-20 18:03).

## Reach
`edgar_flow_ttm` (which calls `edgar_latest_annual`) is also used by
`data/edgar_fundamentals.py` and so feeds the forecast backfill and the
validation harness. In the 32 cached live tickers, PSEC's point was the only
annual pick sourced from a 10-Q. DEF 14A re-reports carry the same span as the
10-K and are kept.

## Verification
- Targeted tests: `test_sneqr_quality_facts_periods`, `test_sneqr_live_quality_facts`,
  `test_fundamentals_crosscheck`, `test_sector_quality_rank` and `test_edgar_fundamentals`.
- `make local-ci`.
- The deployability gate.
- Live check after the operator's daemon restart: expect 29/36 tickers with at
  least one ratio.
