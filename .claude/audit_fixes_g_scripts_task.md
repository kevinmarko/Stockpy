# Audit fixes G (scripts): task tracker

- [x] w004 retire `repair_forecast_errors_horizon.py` to `legacy/scripts/`, README entry, doc references, test
- [x] w005 DB + sidecars one unit in `migrate_to_local_data_root.py`, 4 tests (3 fail on old code)
- [x] w012 naive price in the siblings' scale in `backfill_naive_forecasts.py`, 2 tests (fail on old code)
- [x] docs: known-issue write-up + README row, legacy/README
- [x] targeted tests green
- [x] local_ci quick run (result in the PR)
- [x] commit, push, draft PR (not merged)
