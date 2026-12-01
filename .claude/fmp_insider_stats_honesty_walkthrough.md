# FMP insider statistics honesty: walkthrough

Branch `fmp-insider-stats-honesty` (from `origin/main` aa207240). Plan and tracker are the sibling files.
Runtime tier: `make local-ci ARGS="--profile quick"` is the gate. No live DB was touched.

## What changed, by file

| File | Change |
|---|---|
| `data/fmp_feeds_market.py` | `_insider_ratio` (NaN unless `disposed_transactions > 0`; share-based fallback removed); `cik` parsed |
| `data/historical_store.py` | `cik` column + `_migrate_add_insider_cik_column`; `insider_stats_versions` table; `upsert_insider_stats` normalises the ratio, keeps `cik`, appends version rows; `get_insider_stats(real_only, min_lag_days, as_of)`; `prune_insider_junk`; `python -m data.historical_store prune-insider-junk` |
| `pipeline/production_steps.py` | `_int_setting`; `_apply_fmp_insider` split into a budgeted fetch loop and an unbudgeted store read; the two new columns |
| `config.py`, `settings.py` | `Insider_Purchases_Q`, `Insider_Sales_Q` in `COLUMN_SCHEMA` (108 -> 110); header of the old column; setting description |
| `tests/` | new `test_fmp_insider_stats_honesty.py`; `test_config.py` (count + EXPECTED), `test_fmp_feeds_market.py`, `test_historical_store.py` updated |

## Verification of the review's claims

All eight defects were confirmed against the code. Corrections to the review:

- Defect 1: the vendor ratio is a transaction-count ratio, so the fix recomputes from transaction counts
  when the vendor field is absent (same unit) rather than storing nothing; share totals never stand in.
- Defect 8: the live table's 52 year-0 rows are all `fmp-no-data` sentinels per the review's own table,
  so the "48 year-0 rows" are junk only if their `source` is not `fmp-no-data`. The prune keys on the
  full sentinel signature (`year=0, quarter=0, source='fmp-no-data'`), never on year 0 alone; the dry run
  will show the real split.
- The fetch loop's `date.today()` is machine-local, not ET (at most one day); left as is.

## Existing tests changed (the old behavior was the bug)

- `test_fmp_feeds_market.py::test_ratio_is_derived_when_the_vendor_field_is_absent`: asserted the share
  ratio; now asserts the transaction ratio, plus a share-only payload giving NaN.
- `test_historical_store.py::TestInsiderStats::test_restated_quarter_replaces_rather_than_duplicates`:
  rows now carry `source="fmp"` (the default reader excludes sourceless rows).
- `test_historical_store.py::TestInsiderStats::test_reader_does_not_apply_the_min_lag_filter_itself`:
  replaced; the still-accruing quarter is no longer returned, and the lag applies only when asked.
- `test_config.py`: column count and the FMP diagnostic key list.

## Operator steps

1. Open the PR (not opened by this session).
2. After merge and the next daemon start: the schema migrates in place (`cik`, version table) and
   `DailySignals` gains the two columns.
3. `python -m data.historical_store prune-insider-junk` (dry run), read the report, then `--apply`.
4. After two quarters, `insider_stats_versions` gives FMP's restatement rate (query in
   `docs/FMP_INTEGRATION.md` section 17).

## Defaults changed

None. No setting default moved. Behavior changes: the honesty fixes above, and two new dashboard columns
(NaN whenever `FMP_INSIDER_ENABLED` is off).

## Review round

An independent review found these; all are fixed in one follow-up commit, each with a test that fails
without it (`TestReviewRound` and the updated tests in `tests/test_fmp_insider_stats_honesty.py`).

1. **Prune deleted the in-progress quarter** (important). Junk used the quarter END, so every current-quarter
   row looked "future". Junk is now a quarter that STARTS after today (`_insider_junk_reason`, shared by the
   prune and the upsert). The default read still returns completed quarters only; the two meanings are
   documented in `get_insider_stats` and `docs/FMP_INTEGRATION.md` section 18.
2. **False restated/baseline pairs from legacy share-based ratios.** The ratio is derived from the counts, so
   `_insider_change_kind` no longer compares it (a restated ratio always shows in the counts).
3. **A failed `cik` ALTER was memoised.** `_migrate_add_insider_cik_column` returns a bool and
   `_ensure_tables_once` returns False on failure, so the next construction retries. Reads and upserts do not
   additionally probe for the column.
4. **`FMP_INSIDER_REFRESH_DAYS = 0`** is floored to 1 day (0 would refetch about 555 symbols every cycle);
   None or invalid gives the 7-day default. The LAG setting still honours 0.
5. **The prune undid itself.** `upsert_insider_stats` now refuses junk (year < 1990, quarter outside 1-4, a
   quarter starting after today) with a debug count and no version rows. The `fmp-no-data` sentinel path
   (`mark_insider_fetched`) is unchanged. Tests that seeded junk through the upsert now insert it with SQL.
6. **CLI logging.** `logging.basicConfig` moved under `if __name__ == "__main__"`; documented that the dry run
   opens the DB normally (creates the version table and `cik` column).
7. **Write lock.** `upsert_insider_stats` runs `BEGIN IMMEDIATE` before its first SELECT when the connection is
   not already in a transaction. No dedicated test (a lock race is not reproducible offline).
