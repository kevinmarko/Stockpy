# Cycle quote reuse + fundamentals quote reuse — implementation plan

Operator-approved in chat on 2026-12-04 ("build the flipped version, and widen the 30-second windows";
scope answer: "Cycle steps only").

## Problem (measured, live FMP ledger, 13:09 ET cycle on 2026-12-04)
217 `/quote` calls in the hour: data engine fundamentals refresh 52 (:09), `pilots.price_provider` marking 92 (:14),
advisory live quotes 56 (:16), an unlabeled pool 17 (:17). 39 symbols fetched twice, 5–7 min apart. The composite
quote cache TTL is 30 s, so the first idea (data engine fills the composite cache) saves nothing.

## Design
1. `FUNDAMENTALS_QUOTE_REUSE_SECONDS` (3900): `FMPProvider.get_fundamentals` reuses any caller's usable `/quote` answer
   (`_quote_memo`) up to 65 min old (never below the cache TTL). 45/52 measured hits.
2. `CYCLE_QUOTE_REUSE_SECONDS` (480): a context variable set by `AsyncPipelineRunner.run` for the cycle;
   `FMPProvider.get_latest_quote` reuses the memo within it. Propagation: `asyncio.to_thread` (automatic), the advisory
   pool (`copy_context().run`), the FMP quote pass (captured on the calling thread, passed explicitly).
3. Scope "cycle steps only": outside the runner nothing changes (screens, ws ticks, Quick Trade, MCP,
   `broker_live_execution_mcp.py`). Paper fills call `fmp_client.quote` directly and never reuse.
4. Honesty: `Quote.fetched_at` (compare=False) carries the real fetch time; `_QuoteCache.put` ages from it, so a reused
   quote never gets a fresh TTL; unreadable/future age is not cached; unusable answers are never memoized.

## Docs
`docs/FMP_INTEGRATION.md` §27, `docs/architecture/data-layer.md` (quote cache paragraph). CLAUDE.md: no rule change.

## Verification
Targeted tests (market_data*, fmp_quote*, pipeline_runner*, price_provider, settings census, the files touching
AdvisoryOverlayStep/production_steps/get_fundamentals) + new `tests/test_market_data_cycle_quote_reuse.py`;
`local_ci.py --profile quick`. After deploy: `fmp-usage-measure` on a warm cycle vs the 13:09 baseline.
