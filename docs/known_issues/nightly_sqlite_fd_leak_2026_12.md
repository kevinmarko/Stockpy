# Nightly CI: "unable to open database file" from leaked SQLite handles in tests (2026-12)

**Status:** fixed in tests (2026-12-20, branch `fix-test-sqlite-connection-leaks`). Production
code is not affected.

## Symptom

The 2026-12-19 nightly (`make local-ci --profile nightly`, 2 xdist workers, run by launchd) failed one
test out of 27,012:

```
tests/test_forecast_rebuild_f1.py::TestCleanForecastLedgerCategories::test_c_without_a_counts_test_duplicates
  tests/test_forecast_rebuild_f1.py:411: in _insert
      with sqlite3.connect(db) as conn:
  E   sqlite3.OperationalError: unable to open database file
```

The test passed 3/3 when run alone, so it looked like a flake.

## Root cause

1. **`with sqlite3.connect(db) as conn:` does not close the connection.**
   `sqlite3.Connection.__exit__` commits or rolls back; it never closes. In CPython 3.12 the dropped
   connection often sits in a reference cycle, so its handles stay open until the cyclic garbage
   collector happens to run.
2. **The seeding helper opened one connection per row.** `_seed_ledger` in that file inserts about 20
   rows, so each test left **41 handles open**: 21 on `ledger.db` and 20 on `ledger.db-wal`. Every
   test in `TestCleanForecastLedgerCategories` added about 12 more net. A probe measured the class
   climbing 13 → 156 open files; on the full suite with 2 workers, one worker peaked at **246**.
3. **launchd's soft open-file limit on the Mac is 256** (`launchctl limit maxfiles` → `256 unlimited`).
   Nothing in the repo raises it. macOS processes also start with more handles open than the Linux
   container does. So on the Mac the climb crosses 256, and SQLite reports that as `SQLITE_CANTOPEN`:
   "unable to open database file".

**Why only sometimes:** the cycle collector's timing and xdist's test distribution vary between
runs. A failure needs the leaking class to land on one worker after enough other leaked handles,
before a collection frees them.

**Measured** with a per-test fd-count pytest plugin, run in the cloud container:
- The offline suite on 2 workers, before the fix: peak 246 on one worker, inside this class.
- After the fix, the class stays flat at 13 open files for all 22 tests.

## Fix

- **All 148 test sites rewritten** (36 files) to `with closing(sqlite3.connect(...)) as conn, conn:`.
  This closes the connection and keeps the commit/rollback the tests relied on. No assertion changed.
- **Guard test:** `tests/test_sqlite_connection_closed_guard.py` (AST) fails if a test uses the bare
  form again.
- **Production:** only `scripts/backfill_naive_forecasts.py` (one call per run) and the
  `Gravity AI Review Suite.py` audit tool use the bare form. Neither runs in the daemon, so they are
  left alone.

## Not done (operator's call)

- **Raise the nightly's open-file limit** in `scripts/com.investyo.nightly-local-ci.plist`
  (`SoftResourceLimits` → `NumberOfFiles`, for example 4096). That would be defence in depth for the
  next handle leak of any kind. It is a launchd change on the Mac, so it is left to the operator.

## Follow-up: the 2026-12-20 nightly (leak fix confirmed; red from Yahoo)

The 12-20 nightly (head `2dcf358f`, with the fix) had **0 failed tests** (27,323 passed), which confirms
the fix on the Mac. It was still red from **2 errors** in
`tests/test_validation_xsec_momentum_registry.py`: its network fixture downloads 9 tickers from Yahoo
and asserted at least 5, but Yahoo returned 2. That is upstream data, not code. (The traceback named
`/Users/kevinlee/Desktop/Stockpy/...`, a directory that no longer exists: the stale `.pyc` still
records where the repo was compiled before it moved. It is harmless.)

The same assert sat in five network-marked fixtures (`test_validation_{xsec_momentum_registry,
multifactor,lgbm_ranker_registry,edgar_pit_strategies,sector_quality_rank}.py`). Each now:
- treats a raising `yf.download` as a missing ticker;
- **skips** with a message naming how many came back and which are missing, instead of erroring.

`xsec_momentum` also skips when SPY, the adapter's required benchmark, is missing. Simulated short
night: 16 errors on the old code, 16 skips with reasons on the new. Healthy Yahoo: 17 passed.

Since 2026-12-22 the nightly's pytest call uses `-rfEs`, so the log says why each test skipped. Before
that, `-q` hid the reasons and a Yahoo skip could not be told apart from any other skip.
