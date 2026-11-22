# PIT fundamentals reads ignored the write date (2026-11)

**Status: Fixed (2026-11-22), before it affected any live row.** Found while speeding up
`ml.training_data.build_training_panel`.

## Problem

`HistoricalStore.get_fundamentals_asof` (used by the ML training panel and
`validation/pit_fundamentals.py`) and `get_fundamentals_raw_json_asof` returned the latest
`fundamentals_history` row with `report_date <= date`, ignoring `as_of`, the date the row was
written. The daily snapshot writer (`_upsert_fundamentals`) stores `as_of = today` with the
day's price-based ratios, but its `report_date` comes from the payload's quarter end
(yfinance `mostRecentQuarter`/`lastFiscalYearEnd`), which can be weeks earlier. A row fetched
on 2026-03-01 with report_date 2025-12-31 would answer a 2026-01-15 decision with March data.

On 2026-11-22 no live row could leak: only EDGAR rows have a `report_date`, and the EDGAR
backfill sets `as_of = report_date`. Current FMP/yahoo_computed payloads carry no report date.

## Fix

Both reads now share `_PIT_FUNDAMENTALS_WHERE`: `report_date <= date AND as_of <= date`,
ordered by `report_date DESC, as_of DESC`. The row-to-dict conversion is
`HistoricalStore._pit_fundamentals_from_row`, also used by the new one-read-per-symbol
`get_fundamentals_pit_rows` that the training panel uses.

## Tests

`tests/test_training_panel_vectorized.py::TestPitFundamentals`.
