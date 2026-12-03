# FMP insider statistics honesty: implementation plan

Branch `fmp-insider-stats-honesty`, from `origin/main` aa207240. Runtime tier (data layer and one
pipeline feed): plan, PR, `make local-ci ARGS="--profile quick"`. Source: the 2026-12-01 insider
study design review (section 1 and section 5, "Code traps").

Out of scope: no new signal, no scoring, sizing or exit change, no new downloads, no change to the
fetch cadence. Nothing here writes to the live DB; the junk cleanup is an operator-run command.

## Defects and the fix for each

1. **Undefined ratio stored as 0.0** (`data/fmp_feeds_market.py::fetch_insider_stats`). The vendor
   writes `acquiredDisposedRatio = 0.0` when there are no dispositions; the parser stores it. The
   fallback divides share totals, a different unit from the vendor's transaction ratio. Fix: the
   ratio is NULL/NaN unless `disposed_transactions > 0`; the share-based fallback is removed (a
   fallback, when the vendor ratio is absent, uses transaction counts, the vendor's own unit).
   `HistoricalStore.upsert_insider_stats` and the reader apply the same rule so the 5,870 stored
   0.0 rows read back as NaN without a rewrite.
2. **Misleading diagnostic** (`Insider_Buy_Sell_Ratio`). Add `Insider_Purchases_Q` and
   `Insider_Sales_Q` (open-market `total_purchases` / `total_sales` counts of the latest quarter
   usable under the lag rule). Keep the old column (it is in `DailySignals`; the additive
   migration never drops columns) with honest NaN semantics and a corrected header. This changes
   `config.COLUMN_SCHEMA` (+2 columns): `database_setup.migrate_daily_signals_schema` adds them
   in place; `tests/test_config.py` pins the count (108 -> 110).
3. **`get_insider_stats`**: real rows only (`source = 'fmp'`, quarter 1-4, year >= 1990, quarter
   end not after today), with an optional `min_lag_days` filter; `real_only=False` keeps the raw
   audit read. The lag filter and `limit` apply after the quarter filters, so `limit=1` is the
   latest usable quarter.
4. **Read-back inside the budgeted loop**: split `_apply_fmp_insider` into a budgeted fetch loop
   and an unbudgeted store read for every symbol.
5. **Lag of 0 became 45**: a helper treats only None/invalid as "use the default". Same for
   `FMP_INSIDER_REFRESH_DAYS`.
6. **`cik`**: parsed, stored in a nullable column, `ALTER TABLE` in place on first connect.
7. **Append-only `insider_stats_versions`**: a row (with `observed_at` UTC) when a fetched row is
   new or differs from the stored one; a one-off `baseline` row captures a pre-existing stored row
   the first time it is restated. A `cik` filling in from NULL is not a restatement. Not in
   `COLUMN_SCHEMA`.
8. **Junk cleanup**: the read filter already excludes it. `python -m data.historical_store
   prune-insider-junk` is dry-run by default (`--apply` writes), idempotent, never deletes the
   `(symbol, 0, 0, 'fmp-no-data')` cadence sentinels, and re-stamps a symbol's cadence if a
   deleted junk row was its freshest `fetched_at`.

## Verification

New `tests/test_fmp_insider_stats_honesty.py` (each fix has a test that fails without it), the
existing historical-store, production-steps, fmp-feeds and insider tests, then
`make local-ci ARGS="--profile quick"`.

## Documentation step

`docs/FMP_INTEGRATION.md` (insider section), `docs/architecture/data-layer.md`,
`docs/architecture/testing.md`, plus the task tracker and walkthrough next to this file.
`CLAUDE.md`/`AGENTS.md` are untouched (no rule, command or top-level fact changes).

## Defaults changed

None. No setting default moves. The only behavior changes are the honesty fixes above and two new
dashboard columns (NaN whenever `FMP_INSIDER_ENABLED` is off).
