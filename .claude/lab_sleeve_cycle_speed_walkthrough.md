# Lab sleeve cycle speed: walkthrough

## Why

A cycle profile of the live log (2026-12-20, warm weekday cycles 12-14 to 12-18) showed
`LabSleeveStep` was the largest fixable cost in the cycle:

| Cycle | Orders | mark | quotes | step |
|---|---|---|---|---|
| 12-17 10:16 | 160 | 120.4 s | 139.8 s | 393.9 s |
| 12-17 11:16 | 0 | 99.4 s | 131.0 s | 230.5 s |
| 12-18 10:16 | 52 | 93.2 s | 126.8 s | 237.8 s |
| 12-18 11:16 | 0 | 93.9 s | 131.1 s | 225.3 s |

Two causes:

1. **The 11:16 pass was only a check.** A fill day was marked `done` only when a cycle computed no
   orders. The cycle that placed the orders couldn't close the day, so the next cycle re-marked and
   re-quoted the whole book just to find nothing to send.
2. **The prelude asked FMP twice for the same prices.** The live mark puts each FMP `/quote` answer
   in `FMPProvider._quote_memo`; a minute later the planning prelude asked FMP again, one name at a
   time through the shared 0.25 s throttle. `/batch-quote` is refused on this plan.

## What changed

- `execution/lab_sleeves.py`
  - `_settled_after_fills(store, sid, plan, results, prices, free_cash)`. When every order of a
    sleeve filled, it reads the sleeve's quantities from the lab ledger (`open_positions_by_strategy`:
    a table read, no quote, no mark) and runs `remaining_orders` on them. If nothing is left, the day
    is `done` with `done_reason: "settled_in_cycle"`. Anything else leaves it to the next cycle, as
    before: an order not filled, a halt, preview, an abandoned cycle, or a failed read.
  - The prelude uses `broker.get_planning_quote` when the broker has it (test fakes keep
    `get_live_quote_price`). It counts `timings["quotes_reused"]`, records `quotes_reused` in each new
    plan, and the summary line adds `, N reused` when N > 0.
- `execution/fmp_paper_broker.py`
  - `_validated_quote_price(resp)`: the validity and age rules, factored out of `get_live_quote_price`
    unchanged.
  - `get_planning_quote(symbol) -> (price, reused)`: the cycle's own recent answer through those
    rules, else `get_live_quote_price`. `submit_order` (fills) is untouched.
- `data/market_data.py`
  - `FMPProvider.peek_quote_payload(symbol, max_age_s)`: a memo read only. No request, no flight
    join, nothing stored; returns a deep copy.
  - `CompositeProvider.peek_recent_fmp_quote(symbol)`: only inside a cycle (the reuse window is
    above 0) and only when FMP serves quotes.

## Paper behavior that changes (defaults)

- A lab fill day is marked done one cycle earlier. Nothing is traded differently.
- A lab plan's share counts can be sized on the cycle's own FMP quote up to
  `CYCLE_QUOTE_REUSE_SECONDS` (480 s) old instead of a new request. The operator chose this on
  2026-12-20, and each plan lists the reused names. Fill prices are unchanged.
- No setting was added or changed. No real-money path is touched.

## Verification

- `tests/test_lab_sleeve_cycle_speed.py`: 36 passed. Mutation check: forcing the settle check to
  False fails 3 tests; disabling the reuse count fails 1.
- Related suites: 1063 passed. They cover lab sleeves, the new file, cycle quote reuse, the
  market-data and paper-broker test families, the Yahoo outage memo, the FMP PR8 quote cache, and
  the module, rule-arm and forward-test sleeves.
- Quick gate: see the PR body.
- After deploy: profile the next weekday's 10:16 and 11:16 cycles with `cycle_profile.py`.
  - Expected at 11:16: lab sleeves log "none with work" instead of a ~230 s pass. This is an
    estimate until measured.
  - Expected at 10:16: the LabSleeves line shows `, N reused` and a lower `quotes_s`. Up to ~130 s
    saved, depending on how many target names the mark already priced; also an estimate.
