# SEC filing rows: use as-traded prices

**Problem:** the filings backfill multiplies as-filed share counts by adjusted closes
(`docs/known_issues/edgar_adjusted_price_ratios_2026_12.md`).

1. `scripts/backfill_edgar_fundamentals.py`: `load_traded_closes()` reads `non-split-adjusted` closes
   from `data/eod_bar_store.py` in one admitted job; refused, it reads what is stored. No adjusted fallback.
2. A filing with no price yet keeps its other values and is retried; `--recompute` never blanks a
   ticker that has no as-traded prices.
3. `HistoricalStore.get_pit_report_dates(priced_only=True)` finds the rows to retry.
4. Tests, then a read-only trial on the live data before the PR.
5. Docs: `data-layer.md`, `FMP_INTEGRATION.md`, known issue, validation fix log.

Not in scope: trailing EPS across a split, leftover JPM rows, re-running validations.
