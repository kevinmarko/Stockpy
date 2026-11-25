# The real-money BUY round-up floor could raise a BUY past the 5% name cap or buying power (2026-11)

**Status:** Fixed 2026-11-25 (review finding O1 on PR #1390; operator approved "add the floor check").
Real-money queue sizing, but **no live effect**: `ROBINHOOD_MIN_NOTIONAL_PER_ORDER` defaults to `0`
(off), and the operator has no minimum set.

## Symptom

`execution/queue_builder.py` rounded **any** positive sized BUY up to `ROBINHOOD_MIN_NOTIONAL_PER_ORDER`, then
applied the per-order cap `ROBINHOOD_MAX_NOTIONAL_PER_ORDER`. A probe with `suggested_position_pct = 1e-9`
came out at `$100`. On a `$1,500` account that is 6.7% of equity, above the advisory's 5% single-name cap
(`engine/advisory.py` `CONFIG["max_single_position_pct"]`). Nothing checked the floor against buying power
(only the Agentic preflight did, later). And #1371's regime × meta-label sizing shrinks BUYs on purpose,
which the floor then undid.

## Root cause

The floor had one upper bound (the cap, applied after it) and no affordability check. With the cap unset,
nothing bounded it at all.

## Fix

A below-floor BUY is rounded up only when
`floor <= min(cap (when > 0), max_single_position_pct × total_equity, buying_power)`
(`_floor_binding_limit`; `total_equity` is the equity the BUY is sized from). Otherwise the BUY is **dropped**:

- logged at INFO with the symbol, the sized notional, the floor and the binding limit;
- listed in the payload's new `min_notional_dropped` list, `[{symbol, sized_notional, floor, binding}]`
  (the builder had no existing convention for dropped intents). The key is present only while the floor is on.

Fail closed: unknown or non-finite buying power (`binding: "buying_power_unknown"`), or a single-name pct that
cannot be read (`"max_single_position_pct_unknown"`), drops the BUY. A BUY already at or above the floor is
unaffected, and the cap still applies last. The advisory config is read only while the floor is on.

One behaviour change while the floor is on: a floor above the cap now **drops** a below-floor BUY instead of
capping it (floor `$100` / cap `$50` used to give a `$50` order for a `$40` BUY). Keep the floor at or below
the cap. `min_notional_applied: true` now always means the final notional equals the floor (the review's
cosmetic note).

With the floor at `0` the queue is byte-identical: `tests/test_queue_min_notional.py::TestFloorOffIsIdentical`
pins it, including that the bounds are never read.

## Tests

`tests/test_queue_min_notional.py::TestFloorBounds` and `TestCapAlwaysWins` (16 cases failed on the unfixed
builder, all 36 pass after). Walkthrough: `.claude/queue_min_notional_floor_bounds_walkthrough.md`.
