# FMP per-symbol quote pass: two requests in flight (implementation plan)

Operator request (2026-12-04): "yeah do that so we aren't double pulling the same data. we should be reusing it as
much as we can" (approving 2-at-a-time post-phase pricing).

## Context
- `/batch-quote` is out of plan, so `FMPProvider._quotes_one_by_one` is a serial `/quote` loop.
- Measured on the 11:09 ET cycle: 92 calls in 38.9 s (~0.42 s each). The shared throttle spaces issuance by only 0.25 s.

## Change
1. `data/market_data.py`: `_QUOTE_PASS_WORKERS = 2`. `_quotes_one_by_one` runs the per-symbol calls on a 2-thread pool;
   a single symbol runs inline. Results, the unusable set (calling thread) and per-symbol dead-lettering are unchanged.
2. `data/fmp_usage.py`: `attributed_to(label)` thread-local override. `caller_label` uses it only when the stack has no
   non-plumbing frame, so pool requests keep the real caller's label in the byte ledger.

## Not changed
Request count, symbols and bytes (same requests; the shared throttle sets the rate), the quote cache, the paper fill
quotes, every price rule. No setting.

## Tests
- `tests/test_fmp_pr8_quote_once_ttm_cache.py`: peak in-flight is 2, each symbol asked once, good/unusable/crash outcomes
  kept, labels are not `concurrent...`; a single symbol runs inline.
- `tests/test_fmp_pr4_ledger_attribution.py::TestAttributedTo`: override only without a real caller, nesting/restore,
  per thread.
- Each new behavior test fails on main (checked).

## Docs
`docs/FMP_INTEGRATION.md` §26. CLAUDE.md: no rule change.
