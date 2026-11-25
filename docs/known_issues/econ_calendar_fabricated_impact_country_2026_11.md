# Economics calendar invented "High" impact and "US" country for unrated rows (2026-11)

**Status:** Fixed (2026-11-25). Found by the T4 `data/` bug sweep
(`.claude/bug_sweep_data_layer_2026_11_findings.md`, finding F6). Severity 3 (MEDIUM; CONSTRAINT #4).
Reachable whenever `FMP_ECON_CALENDAR_ENABLED` is on (the feed defaults on). No setting changed.

## Symptom

`data/fmp_feeds_market.py::fetch_economics_calendar` normalised each FMP `/economic-calendar` row with

```python
"country": str(row.get("country") or "US"),
"impact":  str(row.get("impact")  or "High"),
```

so a row FMP had not rated (no `impact`) or not located (no `country`) became a measured-looking
US / High-impact event. Its only production consumer, `pipeline/production_steps.py::_apply_fmp_econ_calendar`,
picks the earliest upcoming **US + High** row and broadcasts it as every ticker's `Next_Macro_Event` /
`Next_Macro_Event_Date`. An unrated row dated before a real CPI/FOMC release therefore won. Reproduced through
the real fetcher: an unrated row tomorrow plus a US/High CPI next week gave `Next_Macro_Event = "Unrated Event"`.

The flaw was already known: `data/catalyst_calendar.py`'s docstring says this function "defaults a missing
impact to 'High' and is deliberately not reused here".

## Fix

A missing or blank `country` / `impact` is `None`. The consumer's US/High filter does not match `None`, so an
unrated row is only chosen when no rated upcoming event exists at all, which is the consumer's existing last
fallback.

## Regression test

`tests/test_fmp_feeds_market.py::TestApplyFmpEconCalendar::test_row_without_impact_or_country_is_not_promoted_as_us_high`
patches only the FMP client call, so the real normaliser and consumer both run. Failed before (`impact == 'High'`),
passes after (`impact`/`country` are `None`, `Next_Macro_Event == "CPI MoM"`).

## Not changed

`_ECON_CALENDAR_CACHE` has no TTL or size bound; its key includes the date window, so a long-lived process adds
about one entry per day and never refreshes a day's `actual` values. Low impact; listed in the findings file. Fixed later the same day: [`data_sweep_quotes_and_fmp_feeds_2026_11.md`](data_sweep_quotes_and_fmp_feeds_2026_11.md) (P13).
