# Walkthrough: SNEQR ProfitLoss fallback and 10-Q "fiscal year" fix

Plan: `.claude/sneqr_profitloss_and_10q_annual_fix_implementation_plan.md`.

## What changed
- `data/sneqr_quality_facts.py`: `_NET_INCOME = ("NetIncomeLoss", "ProfitLoss")`. `_best_flow`
  picks the latest-ending period and breaks ties by list order, so `NetIncomeLoss` wins a tie.
  `SNEQR_US_GAAP_CONCEPTS` is derived from the groups, so the live cache keeps the new tag.
- `data/fundamentals_crosscheck.py`: new `_is_fiscal_year_point(p)`. It accepts a 350–380-day
  span unless `form` starts with `10-Q`. Points with no `form` (hand-built fixtures) are kept.
  Used by `edgar_latest_annual` and the annuals branch of `edgar_ttm` (Q4 derivation).
- `data/sneqr_live_quality_facts.py`: `CACHE_SCHEMA_VERSION` 2 → 3. `_read_cache` logs a
  schema mismatch at INFO and returns a miss, instead of the "malformed" WARNING it used to log.

## Why
- ABR: the last `NetIncomeLoss` was in 2016, so net income looked ten years stale and the accrual ratio was NaN.
- PSEC: its Q1 10-Q (filed 2026-11-04) tags net income for 2025-09-01..2026-08-31. That point
  was taken as the fiscal year, so it didn't line up with cash flow's 06-30 fiscal year, and the same-period match gave NaN.

## Evidence
- New tests (each fails on the old code):
  - `test_profitloss_is_the_net_income_fallback`, `test_net_income_loss_wins_a_tie_with_profitloss`
    and `test_twelve_month_point_inside_a_10q_is_not_a_fiscal_year` (`tests/test_sneqr_quality_facts_periods.py`).
  - `test_latest_annual_ignores_a_twelve_month_point_from_a_10q` (`tests/test_fundamentals_crosscheck.py`).
  - `test_trimmed_payload_keeps_the_profitloss_tag` and `test_older_schema_entry_logs_info_not_a_malformed_warning`
    (`tests/test_sneqr_live_quality_facts.py`).
- Live EDGAR on the branch code: ABR's accrual ratio is 0.0151 and PSEC's 0.0601 (both were NaN).
- Gate re-run (`--start 2005-01-01 --n-cpcv-splits 15 --n-test-splits 4 --workers 1`):
  deployable=True, Sharpe 0.900, PBO 0.000, DSR 1.000, MaxDD 22.4%, coverage 100/100. Tickers with both ratios went from 66 to 67 of 100.

## Reach and limits
- `edgar_flow_ttm` (which calls `edgar_latest_annual`) also feeds `data/edgar_fundamentals.py`,
  and through it the forecast backfill and the validation harness. Across the 32 cached live tickers, PSEC's was the
  only annual pick that came from a 10-Q.
- IFRS filers (SHEL, CMCL) are still not read.
- After the daemon restart, the next live cycle re-fetches every ticker once, because of the schema bump.
  Expect about 29/36 tickers with at least one ratio.
