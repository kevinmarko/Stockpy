# Daemon StrategyEvalStep spent most of each cycle on capped network fetches (2026-11)

**Status:** Fixed in #1283 (2026-11-22) and measured on the live daemon the same day (see
[Measured after the fix](#measured-after-the-fix)). On a warm cycle the strategy step dropped from
180–325 s to 42 s. The first cycle after a restart is still slow (208 s).

## Symptom
The live daemon log (36 symbols, hourly) showed cycles of **4.5–9 min**. `StrategyEvalStep`
(`'strategy'`) alone took **180–325 s** of that. Data fetch took 90–130 s (only on a cold daemon
start, since a 6 h fundamentals cache covers later cycles) and forecasting 55–170 s.

## Root cause
Inside the strategy step, almost all the time was serial network work in signal `pre_compute`
and the feeds around it, not computation:

| Work | Measured | Why |
|------|----------|-----|
| Wikipedia attention (`data/attention_sources.py`) | 60–107 s | Daily pageview series were refetched for every symbol every hour. 429 retries slept up to 30 s, twice per title, and the 60 s cap was only checked between symbols, so it overran. |
| Yahoo RSS sentiment (`data/sentiment_sources.py`) | ≈50 s | Every symbol got HTTP 429, and the next symbol still made the request. There was no throttle and no cooldown, unlike GDELT. |
| NewsCatalyst headline pass (`signals/news_catalyst.py`) | ≈44 s | Serial over symbols, a `time.sleep(0.12)` per symbol, and an uncached FMP earnings-calendar call per symbol per cycle. |

Two smaller items:
- `run_pre_compute` ran even for operator-disabled modules, so a disabled `news_catalyst` still
  cost ≈96 s.
- `AdvisoryOverlayStep` re-read every symbol's bars that `ctx.tech_raw` already held. That cost a
  network refetch for any substituted frame, and a refresh of the bar still forming during market
  hours.

## Fix
- **Attention:**
  - Series are cached per UTC day (max age 6 h).
  - The deadline is passed down, and a retry that would pass it is skipped.
  - 3 consecutive 429s open a 300 s cooldown.
- **Yahoo RSS:** one host throttle, plus a 300 s cooldown after 3 consecutive 429s.
- **NewsCatalyst:**
  - Earnings rows are cached for 6 h, and the cache also expires when the ET date changes.
  - The sleep is gone; FMP's shared throttle does the pacing.
  - The fetches run on 4 threads, then scoring runs serially in symbol order, so the scores are
    identical.
- **Registry:** disabled modules skip `pre_compute`. The signal score panel leaves them out
  instead of recording neutral placeholders.
- **Advisory:** it reuses `ctx.tech_raw` bars when the windows match and the cycle is not
  synthetic, and fetches only the symbols that are missing.
- **Also in the same PR:**
  - `FMPPaperBroker.submit_order` blocking I/O now runs through `asyncio.to_thread`.
  - The Kelly "disabled" warnings log once per cycle instead of 72 lines.
  - `lgbm_ranker` is neutral while it is non-deployable.

## Not fixed / still open
- **Forecasting:** the 55–60 s once put down to ARIMA/Holt-Winters refits was wrong: measured on
  2026-11-24 they take about 0.03 s per symbol. Where the forecasting step's time actually goes is
  being measured in [`daemon_cycle_bottleneck_review_2026_11_24.md`](daemon_cycle_bottleneck_review_2026_11_24.md).
- **Attention_Score** is display-only: no signal or model reads it. The remaining fetch time buys a
  dashboard column.
- **Edge Ratio** is NaN at scoring, so `edge_garch`'s ±15 edge half never fires. That needs its
  own plan and PR.

## Measured after the fix
The stack was restarted on #1283 + #1284, then two manual cycles ran 30 s apart on Sunday
2026-11-22, with the market closed and 36 symbols. The numbers come from the
`Pipeline step '…' finished in …` lines in `~/.stockpy_local/logs/investyo.log`.

| Step | Before (11-21 log) | Cold (first cycle after restart) | Warm (second cycle) |
|------|--------------------|----------------------------------|---------------------|
| data | 87–131 s | 104 s | 1.7 s |
| forecasting | 54–168 s | 50 s | 31 s |
| **strategy** | **183–324 s** | **208 s** | **42 s** |
| run_pipeline | 270–556 s | 301 s | 76 s |
| advisory `'execution'` | 15–22 s | 15 s | 1.9 s |

How to read these numbers:
- **The cold cycle is the worst case.** The new caches are in memory, so a restart empties them.
  Its 208 s split into:
  - sentiment ingest: 60 s, its full budget. The Yahoo RSS cooldown opened after 3 HTTP 429s, and
    GDELT spent about 40 s on retries for the first symbol before its cooldown opened;
  - NewsCatalyst: 43 s, of which 13 s was the first-cycle FinBERT model load;
  - FMP `grades-summary`: about 24 s;
  - Wikipedia attention: about 74 s. The retry skip and the cooldown both fired, but the step
    still ran past its 60 s cap.
- **The warm cycle ran while the Yahoo RSS and Wikipedia cooldowns from the cold cycle were still
  open**, so those sources were skipped, not fetched. An hourly cycle normally starts after the
  cooldowns have expired, so expect it to land between the two columns.

Still open from this measurement:
- FMP `grades-summary` returns HTTP 404 for every symbol on this plan, and it is asked once per
  symbol, one after another (about 24 s on a cold cycle). It is a candidate for the same
  skip-after-repeated-failures treatment as the other sources.
- The Wikipedia attention fetch can still overrun its 60 s cap by about 15 s.

## Follow-up fixes (review of the 2026-11-23 05:00 ET cycle)

That cycle took 6 min 21 s for 36 symbols on a cold process (data 124 s, strategy 182 s,
execution 15 s). Fixed on branch `callingallships/eloquent-hypatia-ptmpvh`; live after the next daemon
restart:

- **Analyst grades never arrived.** `fmp_client.grades_summary` called `grades-summary`, which
  does not exist (404 for every symbol). It now calls `grades-consensus`, probed live
  (`symbol=JPM` returned the five counts plus `consensus`). This closes the first "still open"
  item above, and `grade_score` stops being NaN everywhere.
- **Pre-open bar re-downloads.** `HistoricalStore` counted today as an elapsed NYSE session before
  the 09:30 ET open, so every pre-market cycle topped up every symbol twice (data step, then
  execution step) for no new data. Today now counts only once its session has opened.
- **FMP news ingestion returned nothing.** With `SENTIMENT_INGESTION_LOOKBACK_DAYS=400`, FMP
  refused the `from` date for every symbol. `FMPNewsSource` now asks no further back than
  `NEWS_LOOKBACK_DAYS`. GDELT windows start no earlier than 90 days back, since the DOC API
  searches a rolling ~3-month window. The 400-day setting is still worth lowering in `.env`.
- **Fundamentals refetched after every restart.** Positive fundamentals payloads are also kept on
  disk (`LOCAL_DATA_ROOT/cache/fundamentals/<SYMBOL>.json`, JSON, same
  `FUNDAMENTALS_CACHE_TTL_SECONDS`), so a restarted daemon reads them back instead of spending
  ~2 minutes of serialized FMP calls. Empty results are never persisted, and
  `clear_fundamentals_cache()` also clears the disk copy.
- **Serial sentiment ingestion.** `NewsCatalystSignal._run_multi_source_ingestion` fetches symbols
  on up to 4 threads. FinBERT load and inference are now behind one lock, and the composite
  source's per-cycle counters are locked.
- **FinBERT in the first cycle.** The daemon preloads FinBERT on a background thread at start
  (skipped on synthetic data or with `FINBERT_ENABLED` off), and a cached model loads from its
  local snapshot with no Hugging Face network call.
- **Wikimedia 429 sleeps.** A 429 is no longer retried inline (18–30 s sleeps); it opens the
  5-minute cooldown at once. This addresses the cap overrun in the second "still open" item.
- **Schema DDL on every `HistoricalStore()`.** The schema (including a DROP + CREATE of two
  indexes) is now ensured once per process per DB file, and one engine is shared per DB URL.
  `reset_schema_ensure_cache()` resets both, for example after a DB file is replaced on disk.
- **Unknown `reddit` sentiment source.** The warning now appears once per process and names the
  valid sources. The live `.env` should drop `reddit` from `SENTIMENT_SOURCES`.

