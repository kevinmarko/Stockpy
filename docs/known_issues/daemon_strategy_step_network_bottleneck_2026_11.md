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
- **Forecasting:** ARIMA and Holt-Winters refit every cycle, about 55–60 s even off-hours with no
  new bar. Not profiled here.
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
