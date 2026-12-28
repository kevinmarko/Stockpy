# Advisory: a stock with no price must be a HOLD, never a sized buy

> **Corrected after review:** a *failed* quote could never reach the Robinhood queue (PARTIAL conviction is at
> most 0.60, below both floors). Only a quote that returned NaN could. See the walkthrough.

## Context

When a stock's live quote fails **and** its latest daily bar has no close, `engine/advisory.py::evaluate()`
can still return a sized BUY. A review of PR 1828 reproduced it: 19 of 40 synthetic stocks got a BUY of up to
3.6%, labelled as live-priced (with Kelly fixed at 4% and a calm market).

**How it happens (`engine/advisory.py`):**
1. The quote fails, so the price stays at 0 (line 1064).
2. `_latest_bar_close` correctly rejects the missing close, but the next branch (lines 1132-1133) assigns it
   anyway, so the price becomes NaN.
3. The guard asks `current_price <= 0.0` (line 1143). For NaN that is False, so the "no usable price" HOLD is
   skipped.
4. `price_source` was never changed from its starting value, `"live_quote"`.

**What stands between that and a real order today:**

| Layer | Stops it? |
|---|---|
| Queue builder (`decision_price_not_live`) | No, it trusts the label. In live mode the order is marked placeable |
| Agentic preflight | Buys: yes, `signal_price_unavailable`, at its default 3% drift limit. Sells: this check is buy-only |
| Operator | Yes, every live order needs a tap or a typed yes |

So this is a hole in one layer, not a known bad order. It should close at the source.

**Outcome:** with no finite, positive price, the result is always the existing fallback: HOLD, size 0,
`price_source="unavailable"`.

## Behaviour

| Live quote | Latest bar close | Today | After |
|---|---|---|---|
| Good | Any | Live price | Same |
| Failed | Good | Bar close, labelled `bar_close` | Same |
| Failed | Missing | **NaN price labelled live, can be a BUY or SELL** | HOLD, "no usable price" |
| NaN or infinite | Good | NaN or infinite price labelled live | Bar close, labelled `bar_close` |
| Zero or negative | Good | Zero: bar close. Negative: HOLD | Bar close, labelled `bar_close` |

**A held stock is affected too.** A SELL decided with no price is no longer issued that cycle; the next cycle
tries again. That follows the existing rule (operator, 2026-12-02): a decision without a live price waits.

The quote providers already reject NaN and non-positive prices, so the last two rows are protection against a
future provider, not a fix for something seen.

## Changes (`engine/advisory.py` only)

1. `_fetch_quote`: accept the price only when it is finite and positive. Otherwise leave it at 0 and add the
   existing `quote_unavailable` flag, so the bar-close fallback runs.
2. Delete the `elif live_quote:` branch that assigns the rejected close.
3. Write the guard as `if not current_price > 0.0:`, which is also true for NaN.

`_latest_bar_close` and `_fallback_hold` are reused as they are. No setting, model, gate or cap changes.

**Not adding a second check in the queue builder.** Its `decision_price` is worked out from the forecast, so it
is legitimately empty for a live-priced SELL with no forecast. Blocking on it would hold real exits.

## Tests (written first, seen failing)

In `tests/test_advisory_quotes_candidates_only.py`, reusing its `_evaluate` helper:
- failed quote and missing latest close: HOLD, size 0, `price_source == "unavailable"`, for a stock not held
  and for one held
- NaN, infinite and negative quote with a good bar: priced from the bar, labelled `bar_close`
- NaN quote and missing close: HOLD
- `live_quote=False` with a missing close and a failed quote: HOLD

In `tests/test_queue_decision_price_not_live.py`:
- the real result of `evaluate()` for "failed quote, missing close" produces no queue order in live mode

Unchanged guards: the existing tests for a good quote, a failed quote with a good bar, and no bars at all.

## Documentation

- New `docs/known_issues/advisory_no_price_buy_2026_12.md` and its index row
- `docs/architecture/orchestration-entrypoints.md`: one line in the `engine/advisory.py` entry
- `docs/architecture/testing.md`: the new cases
- `.claude/advisory_no_price_hold_{implementation_plan,task,walkthrough}.md`; regenerate the settings docs
- No CLAUDE.md change

## Verification and delivery

1. New tests red, then green, plus the advisory, queue builder, compose, preflight and pipeline step tests.
2. Rerun the reviewer's 40-stock simulation: no BUY without a price, and every stock that has a price gives an
   identical result before and after.
3. Two independent reviews, both on Sonnet: the change is a few lines in one function. Every finding is fixed
   or shown wrong.
4. `/verify`, then `make local-ci ARGS="--profile quick"`, results in the PR.
5. Push `goteamgo/vigilant-fermi-dpwyqq` and open a new PR. I will ask before merging.
6. It takes effect at the next stack restart on the Mac.
