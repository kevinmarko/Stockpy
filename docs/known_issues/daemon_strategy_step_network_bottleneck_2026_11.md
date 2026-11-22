# Daemon StrategyEvalStep spent most of each cycle on capped network fetches (2026-11)

**Status:** Fixed in code 2026-11-22 (branch `daemon-review-round3-bottlenecks`). The live saving
has not been measured yet: read the `Pipeline step 'strategy' finished in …` lines after the
next daemon restart.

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
