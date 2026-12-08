# Task: eod-store-ohlc-session-bound

- [x] Root-cause the lgbm `n_train` 460 → 90 drop from the live retrain log and the bar store (read-only)
- [x] Design review with Fable (row probe over session normalisation)
- [x] Reproduction tests that fail on main (9 of 10)
- [x] `_ohlc_missing` helper; `_ensure_one`, `_bytes_needed` and `manifest` use it; `incomplete_reason` gets `ohlc_missing=`
- [x] Known-issues doc, README row, FMP_INTEGRATION.md, testing.md
- [x] Targeted tests and callers' tests green
- [x] `local_ci --profile quick`
- [ ] Merge, deploy (operator OK), lgbm retrain (operator OK)
- [ ] Follow-up: check the 11-27 pickle's adjustment basis vs FMP (GOOGL 499/499 close mismatches)
