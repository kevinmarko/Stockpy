# Advisory live quotes: buy-side + held only (2026-12-01)

## Why
The first warm cycle after #1615 (2026-12-01 19:08 ET) still quoted 213 of 235 symbols.
The pipeline marked 129 symbols RISK REDUCE; 109 of them were in no account (81 held names in all).
A sell signal can only act on a held symbol, and every held symbol is already in the live set:
- the Robinhood queue builds SELL intents for held names only (`execution/queue_builder.py`);
- paper closes only its own `main_pipeline` positions.

So those 109 live quotes priced nothing that could trade.

## Change
1. `pipeline/advisory_quote_set.py`: add `SELL_SIDE_ACTIONS` and `is_buy_side()`. The pipeline part of the set keeps buy-side labels only; unknown labels count as buy-side (fail wide).
2. `pipeline/production_steps.py`:
   - the last-cycle candidate file saves buy-side advisory symbols only;
   - the br15-001 live re-price skips a sell-side rec on a symbol neither the main nor the Agentic snapshot holds, since it could never be queued. A held SELL is still re-priced.
3. Unchanged:
   - the held set and the queue set;
   - fail-open on unreadable inputs;
   - scores (price is the only differing input);
   - every order-placing queue field.

## Expected effect
About 93 of 235 symbols are quoted per cycle instead of 213 (estimate from the 19:08 snapshot), so about 120 fewer `/quote` calls per hourly cycle. Bytes stay small (a quote is about 0.4 KB), so this cuts call volume and advisory wall time, not plan bandwidth.

## Docs
- Setting description (`settings.py`)
- `docs/architecture/orchestration-entrypoints.md`
- `docs/FMP_INTEGRATION.md` §23

CLAUDE.md/AGENTS.md: no rule change.

## Verification
- Targeted tests: quote-set, production steps, advisory, queue builder, settings/census.
- `local_ci --profile quick`.
- After deploy, measure the next warm cycle with `fmp-usage-measure`.
