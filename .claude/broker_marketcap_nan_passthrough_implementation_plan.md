# Broker marketCap NaN passthrough: implementation plan

Branch `broker-marketcap-nan-passthrough`. Follow-up to #1432 (backlog B10, execution sweep P2).

## Problem

`FMPPaperBroker.submit_order` (`execution/fmp_paper_broker.py`) parses the quote's market cap with
`float(raw) if raw else None`. A NaN is truthy, so `float(nan)` reaches
`TieredCostModel.calculate_cost(market_cap=nan)`. The same is true of +/-inf and of the JSON string
`"NaN"`. Since #1432 the cost model maps a non-finite cap to its unknown tier, so the price is
already right. But the broker still hands a value that looks like a measurement to the cost model,
where a missing cap should be `None` (CONSTRAINT #4), and the cost model logs a warning for every
such order.

## Change

- Parse the cap once: a value that is not finite (NaN, +/-inf) is `None`, with a logged reason. A
  falsy value (missing, 0) stays `None` as before. A finite value is unchanged.
- Unchanged: a non-numeric `marketCap` string still raises inside the quote block and rejects the
  order as "FMP quote failed" (fail-closed; no evidence FMP sends one).

## Tests

`tests/test_fmp_paper_broker.py`: the broker hands `calculate_cost` `None` for a NaN, +inf, -inf or
`"NaN"` cap, and the order still fills at the large-cap cost. Run red before the fix, green after.

## Docs

Update `docs/known_issues/paper_store_cost_model_nan_guards_2026_11.md` (its "Not changed" note
named this gap) and its README row.

## Real-money effect

None: `FMPPaperBroker` is the paper broker. No defaults change.
