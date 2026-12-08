# Walkthrough: bar-store OHLC check vs a non-session window start

1. **Evidence.** The live retrain log shows 8 tickers dropped as `ohlc_missing`. A read-only
   query of `fmp_eod_bars.db` shows those 8 are pickle-seeded with `ohlc_from` 2024-12-09.
   AAPL's rows from 2024-12-09 onward were OHLC-filled by that same job, and the window
   started on Saturday 2024-12-07.
2. **Mechanism.** `incomplete_reason`, `_ensure_one` and `_bytes_needed` all tested
   `ohlc_from > lo`. That is a bar date compared with a calendar date, so it is true for any
   non-session `lo`, even after a correct fill.
3. **Fix.** `_ohlc_missing` asks the rows instead: is there a stored row in
   `[lo, ohlc_from)`? That set holds the newest Close-only row exactly when that row is on
   or after `lo`, because `ohlc_from` is the first row after it. The common case returns
   without touching the database.
4. **Fail closed.** A Close-only session inside the window is still missing. With no probe,
   `incomplete_reason` keeps the strict rule. If `ohlc_from` is None, any stored row in the
   window means missing.
5. **Verification.** See the PR body for the targeted tests, the callers' tests and the
   quick gate.
