# Batch review 24 fixes — walkthrough

## How the main bug was found twice
- **Live measurement.** The first warm cycle after #1667 (14:09 ET) made 262 `/quote` calls with no reuse: the data
  engine 97 (cold after the restart), marking 92, advisory 56, fills 17.
- **The API review.** br001 and br004 named the same cause independently: `CompositeProvider` builds one
  `FMPProvider` for quotes and another for fundamentals, and the quote memo is per instance.

#1667's own tests each used a single `FMPProvider`, so they never exercised the real wiring. The new
`test_br001_fundamentals_quote_is_reused_by_the_cycle_quote_path` builds a real `CompositeProvider` with
`FUNDAMENTALS_SOURCE=fmp`, and it fails on 699eb120.

## Design note: arrival time on every FMP quote
#1667 set `fetched_at` only on reused quotes; `None` meant "just now". br003 showed that a fresh quote re-stored after
its cache entry expired mid-pass got a fresh TTL. Now every FMP quote carries its arrival time (fresh, joined in flight,
or from the memo), and a separate `reused` flag says whether it was fetched for this call. yfinance quotes keep `None`,
which means "now".

## Verification
- `tests/test_market_data_cycle_quote_reuse.py`: 35 passed.
- Related set: 5,301 passed.
- Mutation check: with the second `FMPProvider` restored, both br001 tests fail.
- Quick gate: in the PR.
