# Data-fetch timeout discarded every finished symbol (2026-11-16)

**Status:** Fixed behind an opt-in flag (`DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT`, default off).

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
  - fundamentals whenever any finished, because today a fundamentals timeout means no
    fundamentals for any symbol.
- Any other exception never salvages: the batch itself broke, so its partial output is not
  trusted.
- Both outcomes log a WARNING giving the kept or required counts. The existing universe-funnel
  `tech_raw_count` and the drop warning record the shrink in `state_snapshot.json`.

The flag is off by default because of the default-value policy: it changes what a cycle
trades on (a partial universe instead of no write at all). Abandoned worker threads still run
to completion in the background, as before; late writes go to the sink after the snapshot
was taken and are ignored.

## Review follow-ups (same PR)

An independent honesty review of the first version found two disclosure gaps. Both are fixed:

- **Required symbols.** A salvaged technical batch must contain every benchmark (SPY) and
  every symbol the platform holds:
  - main-account held positions;
  - Agentic-account holdings;
  - open `main_pipeline` paper positions (`UniverseBuild.pipeline_held`, new).

  If one did not finish, the batch is discarded even when the coverage floor is met. A held
  position missing its bars would otherwise drop out of the cycle silently, and a missing
  benchmark would remove every relative-strength input.
- **Partial cycles are marked.** A salvaged cycle sets `context_extras["data_fetch_partial"]`
  and `universe_funnel["partial_fetch"]`, which is persisted in `state_snapshot.json`. It
  also never stamps the data-freshness marker, so the next interval run re-pulls the full
  universe.

**Disclosed, not changed.** In a salvaged cycle, cross-sectional `pre_compute` ranks run over
the symbols that happened to finish. That set is decided by fetch timing, not by a universe
rule, so the ranks are not comparable with a full cycle's. With the flag off,
`AsyncDataFetchStep` keeps its exact two-argument `fetch_all_data_async` call.

Tests: `tests/test_partial_fetch_on_timeout.py`.
