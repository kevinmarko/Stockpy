# Data-fetch timeout discarded every finished symbol (2026-11-16)

**Status:** Fixed (PR #1173, merged 2026-11-16) behind an opt-in flag (`DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT`, code default off). The runtime-flags store has it `true`
since 2026-11-16 20:14Z ("operator approved 2026-11-16: 'turn both on'"), and the daemon has run on the code since the 2026-11-19 13:21 ET restart.

## What happened

At 13:29 ET on 2026-11-16 the daemon cycle started fetching data for 37 tickers. Both the
fundamentals batch and the technical-bars batch in
`main_orchestrator.fetch_all_data_async` hit `DATA_FETCH_TASK_TIMEOUT_SECONDS` (180 s) with
no error lines. The fundamentals log shows 12 of 37 symbols finished before the fetch stalled
from 13:29:31 to 13:31:32. The likely cause was CPU and network load on the Mac (six agent
sessions running test suites, plus a live HMM smoke run); this is unproven.

Each sub-fetch is a single `asyncio.wait_for(asyncio.to_thread(batch_fn, tickers))`. On a
timeout the coroutine receives a `TimeoutError` and the batch's return value is lost, even
though its worker threads had already finished many symbols. The handler then returned `{}`.
An empty price map trips `AsyncDataFetchStep`'s `MockDataEngine` fallback, so the whole cycle
ran on synthetic data. The synthetic-data gate worked as designed: no queue, orders, pushes or
snapshot were written, and a CRITICAL alert fired. But the hour's real data was lost. The next
cycle (14:29) completed normally on real data in 3.5 minutes.

## Fix

With `DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT=true`:

- `DataEngine.fetch_fundamentals_raw`, `fetch_technical_raw`, `fetch_technical_raw_cached` and
  `HistoricalStore.get_bars_bulk` accept an optional `sink`
  (`data/partial_results.py::PartialResults`, thread-safe). They record each symbol the
  moment it finishes. Their return values are unchanged.
- `fetch_all_data_async` passes a sink only to fetchers whose signature accepts one
  (`MockDataEngine` and test fakes keep their exact call shape). On a **timeout** it keeps
  the sink's snapshot instead of `{}`:
  - technical bars only when they cover at least `DATA_FETCH_PARTIAL_MIN_COVERAGE` (default
    0.8, benchmarks included) of the requested symbols. Below that floor the batch is
    discarded and the synthetic fallback stands as before;
  - fundamentals under the same `DATA_FETCH_PARTIAL_MIN_COVERAGE` floor (since 2026-11-17;
    the first version kept any finished symbol, see the follow-ups below).
- Any other exception never salvages: the batch itself broke, so its partial output is not
  trusted.
- Both outcomes log a WARNING giving the kept or required counts. The existing universe-funnel
  `tech_raw_count` and the drop warning record the shrink in `state_snapshot.json`.

The flag is off by default because of the default-value policy: it changes what a cycle
trades on (a partial universe instead of no write at all). Python threads cannot be
cancelled, but on a failed batch the caller closes the sink: late writes are ignored and the
fetchers start no new symbol once it is closed (a request already in flight still runs to
its own timeout).

## Review follow-ups (same PR)

An independent honesty review of the first version found two disclosure gaps. Both are fixed:

- **Required symbols.** A salvaged technical batch must contain every benchmark (SPY) and
  every symbol the platform holds:
  - main-account held positions;
  - Agentic-account holdings;
  - open `main_pipeline` paper positions (`UniverseBuild.pipeline_held`, new).

  If one did not finish, the batch is discarded even when the coverage floor is met. A held
  position missing its bars would otherwise drop out of the cycle silently, and a missing
  benchmark would remove every relative-strength input. (Refined 2026-11-17: a held symbol
  that *finished with no data* no longer vetoes; see below.)
- **Partial cycles are marked.** A salvaged cycle sets `context_extras["data_fetch_partial"]`
  and `universe_funnel["partial_fetch"]`, which is persisted in `state_snapshot.json`. It
  also never stamps the data-freshness marker, so the next interval run re-pulls the full
  universe.

**Disclosed, not changed.** In a salvaged cycle, cross-sectional `pre_compute` ranks run over
the symbols that happened to finish. That set is decided by fetch timing, not by a universe
rule, so the ranks are not comparable with a full cycle's. With the flag off,
`AsyncDataFetchStep` keeps its exact two-argument `fetch_all_data_async` call.

## Follow-up fixes (2026-11-17)

A review of the merged version (#1173) found four problems, all on the flag-on path:

- **A held symbol that always returns empty vetoed every salvage.** The sinks only recorded
  symbols *with* data, so a held ticker that finished empty (delisted, bad symbol) or failed
  looked the same as one still running, and the whole salvaged batch was discarded: the exact
  synthetic cycle the flag exists to prevent. The fetchers now also call
  `PartialResults.mark_no_data()` for a symbol that finished empty or raised, and the salvage
  distinguishes "did not finish" (still discards) from "finished with no data" (dropped from
  the cycle exactly as a complete fetch drops it; logged and listed in the report entry's
  `required_no_data`). **Benchmarks stay strict:** a benchmark (SPY) that finished with no data
  still discards the batch, because the vendor failed on the one series every
  relative-strength, beta and HMM input reads, and a partial batch built without it is not
  trusted (fail closed).
- **Fundamentals had no coverage floor** (`min_coverage=0.0`), so 2 of 37 finished symbols
  were kept and `signals/multifactor.py`'s cross-sectional z-scores ran over n=2 (every
  factor ±0.707). Fundamentals now use `DATA_FETCH_PARTIAL_MIN_COVERAGE` like the bars.
- **Fetch order was random.** `list(set(...))` ordered the bar batch by per-process string
  hash, and the batch fetchers work through their list in order, so whether a held symbol
  finished before the deadline was luck. With the flag on the bar batch is fetched
  benchmarks first, then required symbols, then the rest alphabetically
  (`main_orchestrator._fetch_order`); fundamentals put required symbols first and keep the
  caller's order otherwise. Flag off keeps today's exact arguments.
- **The abandoned batch kept fetching.** The salvage now `close()`s the sink; a closed sink
  ignores writes and `HistoricalStore.get_bars_bulk` / `DataEngine.fetch_technical_raw` /
  `fetch_fundamentals_raw` skip every symbol they have not started yet.

The coverage figure still counts only symbols *with* data (a finished-empty symbol does not
raise it).

Tests: `tests/test_partial_fetch_on_timeout.py`, `tests/test_partial_fetch_salvage_fixes.py`.
