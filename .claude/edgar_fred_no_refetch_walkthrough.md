# EDGAR / FRED no-refetch walkthrough

Plan: `.claude/edgar_fred_no_refetch_implementation_plan.md`. Branch `edgar-fred-no-refetch`
(on `fmp-pr2b-eod-bar-store`). Operator principle: once history is stored, fetch only what
changes. Only **when a download happens** changed; every as-of read returns what it did.

## What changed

| Item | Change |
|---|---|
| New `data/edgar_disk_cache.py` | Stdlib-only leaf under `LOCAL_DATA_ROOT/edgar_cache`: daily CIK map, per-CIK trimmed submissions (8-K/10-Q/10-K/amendments/20-F/40-F/6-K), filing marker, backfill state. No HTTP: callers pass their own throttled downloader. |
| B1 `data/sneqr_live_quality_facts.py` | Entry keeps the filing marker (schema 4 -> 5). `load_companyfacts` reuses an entry until the marker moves; 30-day safety maximum (`CACHE_MAX_AGE_SECONDS`); no stored marker -> old 24 h rule (`CACHE_TTL_SECONDS`); marker unreadable -> keep entry; marker read before the download; failed refresh serves the older entry. |
| B2 `scripts/backfill_edgar_fundamentals.py` | Skips the companyfacts download when the stored marker and `--since` match; `--recompute` never skips; state written only after a successful run with a known marker. |
| B3 `data/sentiment_sources.py` (`EdgarSource`) | Submissions through the shared disk cache (4 h interval); CIK map shared with `get_cik` (disk, 24 h, stale copy when SEC is down). `data/edgar_fundamentals.py` gains `fetch_submissions`, `current_filing_marker`, and `get_cik` reads/writes the disk map. |
| B4 `data/sneqr_quality_facts.py` | `fetch_sneqr_quality_facts` reads `load_companyfacts` (trimmed payload; the math reads only `SNEQR_CONCEPTS_BY_NAMESPACE`). Also serves `ml/forecast_backfill.py` and, unedited, `scripts/lab_backtest.py`. |
| C1 `data_engine.py`, `data/historical_store.py` | `fetch_macro_history(observation_start=None)`; `get_macro` passes one common start (stalest live series' newest real date minus 120 d); full pull for a missing required series or an oldest row fetched > 90 d ago. |
| `conftest.py` | autouse `_isolate_edgar_disk_cache_in_tests`. |

## Defaults changed (paper-visible)
* Live SNEQR companyfacts refresh: flat 24 h -> filing-driven, 30-day max. Same values for the same payload.
* EDGAR 8-K sentiment: submissions refreshed at most every 4 h per symbol (was every hourly cycle), so a new 8-K can reach the sentiment archive up to 4 h later than before.
* Macro history top-up: incremental. A revision older than 120 days is picked up by the 90-day full pull, not at once.
No setting added; no real-money switch touched.

## Why 4 h / 120 d / 90 d / 30 d
* 4 h: 8-K text is all `EdgarSource` reads, its sentiment decays over a session; 218 -> ~55 submissions requests per hour.
* 120 d overlap: FRED restates recent daily values and BLS restates the two prior months of monthly series.
* 90 d full pull (oldest `fetched_at`): rows outside the overlap are never re-fetched, so this heals UNRATE's January seasonal-adjustment restatement and any gap, at about 4 full pulls a year instead of one per day.
* 30 d: a filing the submissions index never showed us (it lists the newest ~1000 rows) cannot pin a payload forever.

## Deviations
* B2 does not share the trimmed payload cache (it needs the full payload; `get_all_filed_dates` scans every dei/us-gaap concept, so a trimmed payload would change the report dates written). It shares the filing check, CIK map and submissions cache.
* No conditional GET (nothing shows `data.sec.gov` honouring If-Modified-Since/ETag).
* The first backfill run after deploy has no state file and downloads once per ticker.
* 8-K filings count as "a newer filing" for companyfacts (as specified), so an earnings 8-K triggers one extra refresh per quarter even though 8-Ks rarely carry XBRL facts.

## Tests
New: `tests/test_edgar_no_refetch_cache.py` (39), `tests/test_fred_incremental_macro_history.py` (15).
Existing tests changed: `tests/test_sneqr_live_quality_facts.py` (schema pin 4 -> 5; the `edgar`
fixture stubs `fetch_submissions` so the filing check is "unavailable" and the old 24 h rule these
tests were written against still applies). Mutation check: disabling the marker comparison and the
backfill skip fails 9 of the new tests.

## Docs
`docs/architecture/data-layer.md`, `docs/architecture/testing.md`, `docs/signals/sector_quality_rank.md`.
