# FMP PR 8 task tracker

- [x] Load quant-integrity skill, CLAUDE.md, merge-pr-flow 1-2, fmp-usage-measure
- [x] Diagnose every `/quote` caller and the TTM store (plan file)
- [x] `FMPProvider._quote_payload` seam, in-flight sharing, short usable-answer window
- [x] `get_fundamentals` through the seam; `FMPQuoteUnusable` and the batch fallback skip
- [x] Tests `tests/test_fmp_pr8_quote_once_ttm_cache.py`; two existing tests advance the clock past the window
- [x] Docs: FMP_INTEGRATION section 21, testing.md
- [ ] Targeted tests + `local_ci --profile quick` on the committed sha (result in walkthrough)
- [ ] Push (no PR, no merge: operator)
