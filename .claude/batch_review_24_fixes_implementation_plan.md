# Batch review 24 fixes — implementation plan

Operator asked (2026-12-04) to run review 24 now on the API credit for #1667 and #1668. Per the skill, review 23's fix
PR (#1666) was re-read too. Message Batches API, 6 requests (3 PRs × defects/speed), worst case $6.58, actual $2.91.

## Fixes
1. br001/br004: `CompositeProvider.__init__` reuses the quote `FMPProvider` for fundamentals (one memo, one in-flight
   table, shared static/bars caches).
2. br003: `_quote_payload_entry` returns `(payload, arrived_at, reused)`. Fresh, joined and memo answers all carry
   their arrival time, so `_QuoteCache.put` ages every FMP quote from its arrival.
3. br005: `Quote.reused`; `CompositeProvider.get_latest_quote` skips the latency sample for reused quotes.
4. br006: `_stamp_quote_price(payload, quote, quote_at)`; `get_fundamentals` passes the quote's arrival time.

## Follow-up (task card)
br002 and br007: sizing cycle cache ownership after a step timeout (`sizing/kelly.py`). Concurrency design; own PR.

## Docs
`docs/known_issues/batch_review_24_fixes_2026_12.md`, README row, `docs/FMP_INTEGRATION.md` §27 note.
