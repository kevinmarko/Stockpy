# The advisory could rate a stock BUY or SELL with no price (2026-12)

**Status:** fixed. Takes effect at the next daemon restart.

## What was wrong

When a stock's live quote failed and its latest daily bar had no close, `engine/advisory.py::evaluate()`
should have returned its "no usable price" HOLD. Instead it carried on:

1. The bar-close helper rejected the missing close, but a leftover branch assigned it anyway, so the price
   became NaN.
2. The guard asked `current_price <= 0.0`. Every comparison with NaN is False, so the guard let it through.
3. `price_source` starts as `"live_quote"` and nothing changed it.

In a simulation of 40 stocks in that state (Kelly fixed at 4%, calm market), 19 came back BUY, up to 3.6% of
the portfolio, labelled as live-priced.

**How far it could go.**

- *A quote that failed:* not into the queue. A failed quote marks the result PARTIAL, which multiplies
  conviction by 0.6, so it cannot exceed 0.60. The queue needs 0.65 for a SELL and 0.85 for a BUY. The wrong
  rating did reach the snapshot, the screens and the alerts.
- *A quote that returned NaN instead of failing:* into the queue, marked placeable in live mode, because it kept
  full conviction and the `live_quote` label. The agentic preflight vetoes such a BUY
  (`signal_price_unavailable`) but not a SELL, and every live order still needs the operator's confirmation.
  The quote providers reject NaN prices, so this was a gap waiting for a provider bug, not one seen in use.

## The rule now

| Live quote | Latest bar close | Result |
|---|---|---|
| Finite and positive | Any | Live price, `live_quote` |
| Failed, or not finite and positive | Finite and positive | Bar close, `bar_close` (never placeable) |
| Failed, or not finite and positive | Missing | HOLD, size 0, `unavailable` |

A SELL or RISK REDUCE on a held stock waits too, until a cycle with a price. That is the 2026-12-02 operator
rule: a decision without a live price is not placed.

For that one cycle the screens show HOLD, and an `action_change` alert can fire twice (SELL to HOLD and back).
That is how the fallback HOLD has always behaved.

The paper pipeline is separate and already skips a stock with no price.

## Tests

`tests/test_advisory_quotes_candidates_only.py::TestNoPriceIsAHold` and
`tests/test_queue_decision_price_not_live.py` (a NaN quote on a held stock, through the real queue
builder in live mode).

Related: `missing_close_bars_2026_12.md` (the review that found this), `yfinance_quote_nan_price_cached_2026_11.md`.
