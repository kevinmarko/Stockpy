# Cycle quote reuse — walkthrough

## What changed
- `data/market_data.py`
  - `cycle_quote_reuse(seconds)` / `current_quote_reuse_seconds()`: a context variable for the cycle's window.
  - `FMPProvider.get_latest_quote(symbol, reuse_seconds=None)`: reuses `_quote_memo` within the window (default: the
    context's window, 0 outside a cycle). A reused Quote carries `fetched_at`.
  - `_quotes_one_by_one`: captures the window on the calling thread and passes it to its two pool workers. The
    keyword is passed only when the window is > 0, so calls outside a cycle keep their old shape.
  - `_quote_reuse_seconds()` (the fundamentals window): `max(cache TTL, FUNDAMENTALS_QUOTE_REUSE_SECONDS)`.
  - `_QuoteCache.put`: ages a quote from `fetched_at`; an unreadable or future age is not cached.
  - `Quote.fetched_at`: new last field, `compare=False`, `repr=False`.
- `pipeline/runner.py`: `AsyncPipelineRunner.run` wraps the steps in `cycle_quote_reuse(CYCLE_QUOTE_REUSE_SECONDS)`.
- `pipeline/production_steps.py`: `map_in_copied_contexts(pool, fn, items)`; the advisory step's pool uses it.
- `settings.py`: `CYCLE_QUOTE_REUSE_SECONDS` (480, 0–3600) and `FUNDAMENTALS_QUOTE_REUSE_SECONDS` (3900, 0–86400).

## Review catch (worth remembering)
The first version wrote `pool.map(lambda s: contextvars.copy_context().run(_eval_one, s), symbols)`. The lambda body
runs **in the worker**, so it copied the worker's empty context, and the advisory step never saw the window. That was
safe (fresh quotes) but saved nothing. The source-text test passed anyway. Fix: take one context copy per job on the
submitting thread (one per job because a `Context` cannot be entered by two threads at once). The behavioral test
`test_map_in_copied_contexts_hands_the_window_to_every_worker` fails on the buggy version (every worker saw 0.0) and
passes on the fix.

## Pools in the cycle that do NOT get the window (fail toward fresh)
TrendVolatility and forecasting pools (no quote calls); the `threading.Thread` workers in
`execution/agentic_order_guard.py`, `execution/agentic_preflight.py` and `execution/extended_quotes.py` (the extended
quote book prices fills, which should stay fresh); and `data/portfolio_sync.py`'s `run_in_executor`.

## Tests changed
- `tests/test_fmp_pr4_ttm_static_cache.py` and `tests/test_fundamentals_bottlenecks_2026_11_24.py` step the clock 60 s
  to mean "a new quote". Their `clock` fixtures pin `FUNDAMENTALS_QUOTE_REUSE_SECONDS=0` so they keep testing ratio
  rescaling.
- `tests/test_fmp_pr8_quote_once_ttm_cache.py`: the 30 s-expiry test is replaced by tests at the window's edges
  (3900 s reused, 3901 s refetched) plus one with the window off.

## Verification
- New file: 30 passed.
- Related set (market_data*, fmp_*, runner, production_steps, price_provider, settings census, artifact naming, …):
  6,832 passed, 4 skipped.
- `local_ci.py --profile quick`: lint, webapp typecheck/test/build and bandit PASS; ml-audit and ml-lookahead skipped
  (no watched path). Lint was re-run on the final edit: PASS.
