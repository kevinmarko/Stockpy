# Batch review 23 fixes: implementation plan

Reviewed set: #1663 (review 22's fix PR, re-read), #1662, #1661, #1664, #1665 on main 3f8f7dd6.
Three Sonnet reviewers ran in-session (no API spend); the lead verified every finding in the code.

## Fixes
1. **br001/br002: `sizing/kelly.py`.**
   - The caches serve one owning scope (`_CYCLE_OWNER`) and are cleared when it closes.
   - A nested scope on the same thread inherits ownership under a fresh epoch.
   - A scope left open by another thread never does.
   - The warn-once set resets when a thread opens or closes its outermost scope.
2. **br004/br005/br006: `data/sentiment_sources.py`.**
   - Re-check the download deadline after `_throttle()`.
   - Add an `errors` counter.
   - Reword the summary to "symbols attempted".
3. **br007/br008: `data/market_data.py`.**
   - A pool `RuntimeError` falls back to the serial loop.
   - The composite passes its quote cache to the FMP pass on a thread-local; the pass reads before and writes after each request, and the composite skips re-storing a served quote.
   - `_QuoteCache` gets a lock.

## Unchanged
Prices, fills, sizing math, trade counts, request rate. Defaults changed: none.

## Docs
- `docs/known_issues/batch_review_23_fixes_2026_12.md` and its README row.
- `docs/FMP_INTEGRATION.md` §26 addendum.

## Gate
Targeted tests, then the full `scripts/local_ci.py`, because the PR touches `tests/_process_global_caches.py`.
