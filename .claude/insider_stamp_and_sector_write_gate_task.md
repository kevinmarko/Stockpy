# Insider-feed stamp + sector write gate: task tracker

- [x] Branch from origin/main (`insider-stamp-and-sector-write-gate`)
- [x] P5: `fetch_insider_stats(strict=True)` + stamp only on `[]` in `_apply_fmp_insider`
- [x] P7: `may_persist` through `_apply_sector_selection` → `run_sector_selection` → `record_correlations`
- [x] Regression tests; run against origin/main sources (fail) and the fix (pass)
- [x] Known-issue write-ups + README rows; FMP_INTEGRATION, findings, backlog, #1406 doc cross-links
- [x] Targeted tests green
- [ ] Quick gate (`scripts/local_ci.py --profile quick`) — result in the walkthrough and PR
- [ ] Draft PR (coordinating session reviews and merges)
