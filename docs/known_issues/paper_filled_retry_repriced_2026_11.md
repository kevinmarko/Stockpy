# Paper broker re-priced a retried FILLED order (2026-11)

**Status: Fixed (2026-11-25), branch `paper-fill-realism-audit`. Paper ledger only.**
Audit: `.claude/paper_fill_realism_audit_2026_11_findings.md` §8.

## What was wrong

The store already made a FILLED `client_order_id` a no-op (`PaperAccountStore.apply_fill`
→ `_already_filled`), and `OrderManager` registers only accepted ids. But
`FMPPaperBroker.submit_order` fetched a fresh FMP quote and computed new costs *before*
calling `apply_fill`. On a resubmitted FILLED id the store returned True (no-op), and the
broker reported **FILLED at the new quote** and pushed a second `fill` event. If the new
quote was stale, it reported **REJECTED** for an order the ledger shows as FILLED.

Reachable whenever the same id reaches a broker without the in-process `OrderManager`
dedup: a daemon restart inside the 60 s id bucket, or a caller that builds a new manager.

Fixture (first fill with the quote at $100.00, retry with it at $105.00):

| | Before | After |
|-|--------|-------|
| Retry result | FILLED @ **105.00** | FILLED @ **100.00** (the stored fill) |
| Ledger | FILLED @ 100.00 | FILLED @ 100.00 |
| Fill events | **2** | 1 |
| Retry with a stale quote | **REJECTED** ("Stale quote") | FILLED @ 100.00, no quote fetched |
| Cash | debited once | debited once |

## Fix

New `PaperAccountStore.get_filled_order(client_order_id)` returns the stored FILLED
`OrderResult` (ledger price, qty, timestamp) or None. `submit_order` checks it right after
the dry-run interception, for real ids only (the `"unknown"` placeholder is shared by
id-less intents), and returns it with no quote fetch, no cost calculation and no event. A
lookup failure falls through to the old path, where `apply_fill` still dedups. REJECTED /
ERROR ids are not FILLED, so they stay retryable. The stale-quote reject block is untouched.

## Paper behaviour changed

Only for a resubmitted FILLED id: it now reports the booked fill instead of a new price or
a false rejection. No cash or position change (there was none before either).

Test: `tests/test_paper_fill_realism_audit_2026_11.py::TestFilledRetryReturnsStoredFill`.
