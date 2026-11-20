# Data-feed hygiene: log noise, a wrong FMP path, wrong Wikipedia titles, a WATCHLIST parse bug (2026-11)

**Status: fixed in code (2026-11-20, branch `feed-hygiene-fmp-gdelt-wiki`); needs a daemon restart.** No setting changed
behavior and no fetch changed what it asks for, except the one wrong endpoint path below.

| # | Symptom | Root cause | Fix |
|---|---------|-----------|-----|
| 1 | `fetch_economics_calendar failed: FMP returned HTTP 404 for 'economics-calendar'` every cycle; the catalyst-calendar macro leg was always unavailable | FMP's stable path is `economic-calendar`. Probed live 2026-11-20 with the account's key: `economics-calendar` -> HTTP 404, `economic-calendar` -> 200 with 583 rows (`actual, change, changePercentage, country, currency, date, estimate, event, impact, previous, unit`) | Path fixed in `data/fmp_client.py::economics_calendar` and `data/catalyst_calendar.py`. A 404 now raises `FMPNotFound`; repeats on one endpoint log at DEBUG in the `fmp_feeds_market` feeds |
| 2 | ERROR for `batch-quote`, `income-statement-ttm`, `news/stock` on every daemon restart | `fmp_plan_skips.json` was written but never read, so each process re-logged the ERROR for a known plan limit | `_mark_endpoint_dead` logs INFO when the file already records the endpoint. Log level only: the endpoint is still latched per process and the file never skips a request |
| 3 | `FMP_NEWS_ENABLED` description claimed live verification | `news/stock` is out of this account's plan | Description corrected (text only, default unchanged) |
| 4 | WARNING on every `load_env_watchlist` call | The live `.env` has `WATCHLIST=   # Plain text ...`; python-dotenv keeps the comment as the value | A value starting with `#` is blank (no warning); a token's trailing ` # note` is stripped. A genuinely bad token still warns |
| 5 | One WARNING per ticker while the GDELT cooldown is open | The cooldown skip was logged like a real failure | `GDELTCooldownOpen` (a `GDELTUnavailable` subclass); per-ticker skip lines are INFO, the single "cooldown active" line stays WARNING |
| 6 | Wikipedia 404 for "Medallion Financial Corp."; 429s under bursts | Article titles carry no legal suffix; no throttle or 429 handling | Extra last candidate with legal suffixes stripped, only when two or more words remain ("Apple" would hit the fruit: a wrong article is a fabricated signal). Module throttle plus bounded 429 retry honoring `Retry-After` (capped at 30 s, 2 retries, timeout on every request) |

Tests: `tests/test_fmp_client.py`, `test_fmp_feeds_market.py`, `test_portfolio_sync.py`, `test_gdelt_rate_limiter.py`,
`test_attention_sources.py`. `client_settings` in `test_fmp_client.py` now redirects the plan-skip file to a tmp path,
because it feeds a log level and an earlier test's record would otherwise leak across tests.
