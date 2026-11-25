# `get_provider()` built one CompositeProvider per racing thread (2026-11)

**Status:** Fixed (2026-11-25). Found by the T4 `data/` bug sweep
(`.claude/bug_sweep_data_layer_2026_11_findings.md`, finding F1). Severity 3 (MEDIUM: performance /
cache correctness). No setting or default changed.

## Symptom

On a cold process, the first `HistoricalStore.get_bars_bulk(symbols)` call with no explicit `provider`
ran up to `DATA_FETCH_MAX_CONCURRENCY` (default 8) worker threads that each built their own
`CompositeProvider`. Only the last one assigned stayed in `data.market_data._default_provider`; the
others were used for that batch and then dropped, along with everything they had cached (quotes, bars,
fundamentals, dividends). Each one also ran its own provider selection (an `FMPProvider` build and the
startup banner). Measured with a slowed constructor: 8 concurrent first calls built 8 instances.

## Root cause

`data/market_data.py::get_provider()` and `get_options_provider()` were an unlocked check-then-set:

```python
if _default_provider is None:
    _default_provider = CompositeProvider()
return _default_provider
```

`get_bars_bulk` runs `get_bars -> _resolve_provider(None) -> get_provider()` inside a
`ThreadPoolExecutor`, so several threads can pass the `is None` check before any of them assigns.
This is the `docs/BUG_HUNTING_PROCESS.md` §4.E "Lazy Shared Init Is Locked" item.
(`FMPProvider` already used double-checked locking for its own lazy members.)

## Fix

Double-checked locking under one module lock (`_SINGLETON_INIT_LOCK`) for both singletons. The
already-built path takes no lock. `reset_provider()` / `reset_options_provider()` are unchanged.

## Regression test

`tests/test_market_data.py::TestSingleton::test_concurrent_first_access_builds_one_instance`
(parametrized for both getters): 8 threads released by a barrier call the getter against a
constructor that sleeps 50 ms. Before the fix: 8 instances. After: 1, and every thread gets it.

## Not changed

`data.sentiment_sources.get_sentiment_source()` and `data.attention_sources.get_attention_source()`
have the same unlocked shape, but every production caller fetches them once on the orchestrating
thread before fanning out, so no concurrent first access was found. They are listed as PLAUSIBLE in
the findings file, not fixed.
