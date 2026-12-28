> **Correction found while building.** This plan says no bad order was possible today (strongest SELL 0.64 against
> 0.65). That is wrong: a STRONG BUY turned into a SELL by a held loss and a bearish forecast keeps 0.85, so 0.68
> after the stale discount, and was placeable. The fix is unchanged. See the walkthrough.

# Finish the missing-price cleanup: a crashing signals screen, and Yahoo's previous close labelled "live"

## Context

PRs 1828, 1830 and 1832 fixed how missing and frozen prices reach the advisory. "Plan it" is read here as the
two leftovers still open after them. I checked both against main (`df9d807`).

| Leftover | What I found | Severity |
|---|---|---|
| **1. Signals screen** (`api/metrics_api.py`) | If a stock's newest daily bar is completely blank, `GET /metrics/signals/{symbol}` returns a **500 error, even with a good live quote**. Reproduced. The cause is `int(NaN)` on the bar's volume in `_bar_dto` | Real bug, display only |
| **2. Yahoo previous close** (`engine/advisory.py`) | When FMP fails and Yahoo has no last price, Yahoo's *previous close* is used and labelled `live_quote`, the label the Robinhood queue requires | Wrong label, no bad order possible today |

**Why leftover 2 cannot place an order today.** Yahoo quotes are always marked stale, which multiplies
conviction by 0.8. The strongest SELL then scores 0.64 and the queue needs 0.65; the strongest BUY scores 0.68
and needs 0.85. So the SELL side is blocked by a margin of 0.01 that nobody designed as a safety check. Raising
one conviction constant slightly would open it.

**How it can be wrong.** Yahoo's previous close is the close *before* its newest day, so our stored bar can be a
session newer than the "live" price that replaced it.

**PR 1832 does not cover this:** it checks Yahoo's age only when FMP is *frozen*. A plain FMP failure keeps the
old rule (its own "Known limits").

## Behaviour after the change

| Situation | Today | After |
|---|---|---|
| Signals screen, newest bar blank | 500 error | Loads; the breakdown shows its existing "no data" state |
| Signals screen, no usable price at all | Scores worked out on a missing price; relative strength reads 0 as if measured | Same "no data" state |
| Signal-driver weights, same stocks | Blank-bar stock skipped; no-price stock counted | Both left out of the averages |
| Forecast screen, no price | Blanks | Same (already honest) |
| Advisory, Yahoo previous close, stored close available | Previous close, `live_quote`, conviction x0.8 | Newest stored close, `bar_close`, conviction x0.6, never placeable |
| Advisory, Yahoo previous close, no stored close | Previous close, `live_quote` | HOLD, size 0, `unavailable` |
| Any FMP quote, or a Yahoo *last* price | - | Identical |

No setting, model, threshold, execution mode or paper-trading rule changes.

## Changes

**1. `api/metrics_api.py`**
- `_current_price`: pass both the quote and the bar close through `data.market_data._usable_price`. An unusable
  quote falls back to the bar; if neither is usable, return NaN as now. The forecast screen relies on that.
- `_module_breakdown`: with no usable price, or when `_bar_dto` cannot be built, return the existing
  `{"final_score": None, "modules": []}`. The web app already shows this as an empty state, so no web change.

**2. `data/market_data.py` and `engine/advisory.py`**
- `Quote` gets `from_previous_close: bool = False`, next to PR 1832's `replaces_frozen` and in the same style
  (not part of equality). Only `YFinanceProvider.get_latest_quote` sets it, from the variable it already has.
- The advisory's `_fetch_quote` treats such a quote as "no live quote". The existing path then does the rest:
  `quote_unavailable` flag, newest stored close, or HOLD.

The provider still returns the price, because other screens show it, correctly marked stale.

**Left alone:** the Yahoo fundamentals path (`market_data.py:852`) lets a NaN last price hide a good previous
close. The result is a blank valuation figure, not a wrong one, so it is noted in the docs only.

## Tests (written first, each seen failing on main)

- `tests/test_metrics_api.py`
  - blank newest bar with a good quote: 200, null score, no modules
  - no usable price: the same; NaN quote with a good bar: priced from the bar
  - driver weights: a no-price stock does not enter the averages; forecast with no price still returns blanks
- `tests/test_market_data_yfinance_quote_validity.py`: the flag is set only for the previous-close fallback
- `tests/test_advisory_no_price.py`, reusing `_market` and `_evaluate`
  - previous-close quote: priced from the stored bar as `bar_close`; no stored close: HOLD
  - live-mode queue, held SELL, with the stale and partial discounts switched off so only the label can refuse:
    not placeable
  - control: an ordinary Yahoo last price keeps its current result

## Documentation

- New `docs/known_issues/previous_close_labelled_live_2026_12.md` plus its index row; one-line updates to the
  "Not covered" note in `advisory_no_price_sized_buy_2026_12.md`
- `docs/architecture/`: one line each in `orchestration-entrypoints.md`, `data-layer.md` and `webapp-and-gui.md`
- `.claude/previous_close_not_live_{implementation_plan,task,walkthrough}.md`; regenerate the settings docs
- No CLAUDE.md change

## Verification and delivery

1. **Avoid another duplicate.** Before starting and again before opening the PR, check main and open PRs for the
   same fix. I will not create a task card. [PR 1831](https://github.com/kevinmarko/Stockpy/pull/1831) is open and
   also edits `engine/advisory.py`, but in different places.
2. **Restart my branch** `goteamgo/vigilant-fermi-dpwyqq` from current main. This force-pushes over its one leftover
   commit, `feb73cb`, the superseded fix from closed PR 1829. That commit stays visible on the closed PR.
3. New tests red, then green, plus the metrics API, market data, frozen quote, advisory, queue, compose and
   preflight tests.
4. Rerun the real-endpoint reproduction, and a 40-stock before/after comparison: every result with an FMP quote or a
   Yahoo last price must be identical.
5. Two independent reviews, both on Sonnet because the change is small and fully specified. Every finding is fixed
   or shown wrong.
6. `/verify`, then `make local-ci ARGS="--profile quick"`, with results in the PR.
7. Open a new PR. I will ask before merging. It takes effect at the next stack restart on the Mac.
