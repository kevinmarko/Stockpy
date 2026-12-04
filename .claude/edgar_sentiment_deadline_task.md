# EDGAR sentiment deadline: task tracker

- [x] Read EdgarSource / CompositeSentimentSource / ingestion loop
- [x] Failing tests first (8 of 9 fail on origin/main; the 9th is the download-before-deadline control)
- [x] Deadline + budget-share gate on cache-miss downloads
- [x] Per-cycle INFO summary line
- [x] Setting `SENTIMENT_EDGAR_DOWNLOAD_BUDGET_SHARE` (census/liveness tests pass without regeneration)
- [x] Docs: known issue, README row, testing.md, data-layer.md
- [x] Targeted tests
- [x] `scripts/local_ci.py` quick profile: all selected steps passed
- [ ] Operator: PR, merge, deploy-and-verify; read the new summary line in the next live cycle
