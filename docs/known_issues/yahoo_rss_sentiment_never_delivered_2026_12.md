# Yahoo RSS sentiment source has never delivered a headline (2026-12-10)

**Status: fixed by configuration (2026-12-10, operator OK), live at the next daemon restart.** No code change.
`yahoo_rss` was taken out of `SENTIMENT_SOURCES` with `shared/env_io.write_setting` (the new value is the effective
list minus `yahoo_rss`), the way `gdelt` was taken out on 2026-12-04 (`gdelt_persistent_429_cycle_budget_2026_12.md`).
The runtime-flags store also held a `SENTIMENT_SOURCES` override, which would have silently won over `.env`; it was
removed with `runtime_flags_writer.delete_override`. A fresh `Settings()` re-read confirmed the intended list. The
running daemon keeps its in-memory value until it restarts.

## Symptom

Every hourly cycle logs the same pattern from `data/sentiment_sources.py::YahooRSSSource`:

```
CompositeSentimentSource: yahoo_rss paced to 20 of 266 due symbol(s) this cycle (stalest first); ...
YahooRSSSource.fetch(<SYM>) failed: 429 Client Error: Too Many Requests for url: https://feeds.finance.yahoo.com/rss/2.0/headline?s=<SYM>...
Yahoo RSS returned HTTP 429 3 times in a row; skipping Yahoo RSS for 300s (cooldown #1 in a row; ...)
CompositeSentimentSource cycle summary: ... yahoo_rss=266 symbols attempted/0 docs; ...
```

Found on 2026-12-10 while checking the #1697/#1698 deploy for FMP 429s. Yahoo RSS has its own throttle and cooldown, so it never touches the FMP budget.

## Evidence (all read-only, 2026-12-10)

- **Logs** (`investyo.log` and its five rotations, back to 2026-11-13): every cycle-summary line since
  12-04 reads `yahoo_rss=… /0 docs`. Every Yahoo failure since 11-23 is a 429, about 3 per cycle
  (the cooldown opens after 3), 15–205 per day. 11-23 also had a few DNS failures.
- **Sentiment store** (`quant_platform.db`, `sentiment_ingestion_audit`, opened `mode=ro&immutable=1`):
  documents per source are edgar 4,972, fmp_news 50,910, gdelt 8,321, finnhub 3,673, and **yahoo_rss
  0, ever**. `sentiment_fetch_coverage` has no `yahoo_rss` rows either.
- **One request by hand** to the feed URL with the daemon's parameters:
  - from the Mac with the `python-requests` User-Agent: `429 Too Many Requests` (19 bytes), 40 min
    after the daemon's last Yahoo call, so this is not a burst limit;
  - from the Mac with curl's default User-Agent, and from a cloud container: `404`, Yahoo's HTML
    "sad panda" error page, no RSS.

So the endpoint `feeds.finance.yahoo.com/rss/2.0/headline` serves no feed to these clients: the
`requests` agent is turned away with a 429 before any routing, and other agents get a 404.

## What it costs

- **Data:** nothing is lost. The source has never contributed a document, so the sentiment inputs are
  exactly what EDGAR and FMP news provide.
- **Time:** a few seconds per cycle inside the 60 s sentiment budget (about 3–20 requests at the 0.25 s
  Yahoo spacing, then the cooldown).
- **Noise:** 3–4 WARNING lines per cycle that look like a rate-limit problem, which make real 429s
  harder to spot (this audit had to sort them out from the FMP 429 check).

## Not explained

The cooldown message says "#1 in a row" every cycle. The escalation counter
(`_yahoo_rss_cooldown_trips`) resets only on a 2xx/3xx answer (or `reset_yahoo_rss_limiter`, called only by
the test conftest), and ingestion runs in-process from the `get_sentiment_source()` singleton. So some
requests in each cycle seem to get a 2xx answer with nothing stored. This was not investigated further:
whatever those answers hold, none has reached the audit table.

Also misleading: the summary counts `symbols attempted` as every due symbol (266) although the
per-cycle pacer lets only 20 through.

## Fix (applied 2026-12-10) and follow-ups

1. Done: `yahoo_rss` removed from `SENTIMENT_SOURCES` (`.env` and the runtime-flags store), live at the next restart.
   No signal input changes, because the source contributes nothing. After that restart, verify: no `YahooRSSSource`
   or `Yahoo RSS returned HTTP 429` lines, and the cycle summary no longer lists `yahoo_rss`.
2. Optional: a code follow-up to count only the symbols a paced source actually requested.

Re-enabling later needs a working Yahoo headline endpoint first. Per the data-source policy, any
replacement news feed must come from FMP or Yahoo (yfinance).
