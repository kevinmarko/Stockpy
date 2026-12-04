# FMP API usage guide

How this codebase should call Financial Modeling Prep (FMP) so it stays inside the plan's bandwidth, and
which Starter-plan data it could use but does not.

Why this exists: on 2026-11-30 the account hit its 20 GB rolling-30-day bandwidth limit and FMP refused
its requests (`docs/known_issues/fmp_data_usage_limit_2026_11.md:10-16`). Daily-bar history downloads
were about 94% of the bytes. The operator added a 20 GB boost, so the limit is now 40 GB.

## How to read this guide

- **FMP facts** cite a file in the operator's local copy of the FMP docs,
  `~/.stockpy_local/fmp_docs/` (captured 2026-12-01, because the FMP site returns 403 to the cloud
  sandbox), with a line number or heading. Short names used below:
  - `api-docs` = `api-docs.md` (the stable API reference)
  - `pricing` = `page_pricing-plans.txt`
  - `cycles` = `fmp_cycle_times.txt` (each dataset's name line; its refresh time is two lines below)
  - `changelog` = `page_developer_docs_changelog.txt`
  - `usage-tab` and `addons-tab` = `page_developer_docs_dashboard_tab_{usage,addOns}.txt`
  - `quickstart` and `mcp` = `page_developer_docs_{quickstart,mcp-server}.txt`
- Where the docs say nothing, this guide says **"not stated in the docs"**. Nothing here was filled in
  from memory.
- **Code claims** cite `file:line` at commit `1b09446a` (2026-12-01). The live checkout on the Mac
  (`b8b851318`) has byte-identical copies of `data/fmp_client.py`, `data/market_data.py`,
  `data/historical_store.py`, `scripts/lab_backtest.py` and `shared/market_hours.py`. The
  `pipeline/production_steps.py` lines cited here were checked on the Mac too.
- **Measured usage** is the operator's dashboard for 2026-11-02 to 11-30 (table in §3.1).
- **Hygiene:** the captured `page_developer_docs_quickstart.txt` and `fmp_docs.txt` contain the
  account's real API key in plain text, because FMP renders it into the page. Never copy those two
  files into the repo.

---

## 1. Plan and limits

### 1.1 What Starter Annual gives us

| Item | Value | Source |
|---|---|---|
| Request rate | 300 calls/minute | pricing:112; usage-tab:39-41 ("0/300") |
| Bandwidth | 20 GB per trailing 30 days for Starter | pricing:95 |
| Current bandwidth limit | 40 GB, after one 20 GB boost | usage-tab:43-45 ("20.72 GB / 40 GB"); addons-tab:41-44 ("20 GB / month", "1 active") |
| Historical data range | 5 years | pricing:127 |
| Coverage | US exchanges for most per-symbol datasets | pricing:177-190, 441-475, 725-729, 926-936 |
| Batch quote endpoints | **Not included** (`batch-quote`, `batch-quote-short`, `batch-aftermarket-trade`, `batch-aftermarket-quote`) | pricing:731-737 |
| Bulk endpoints (`eod-bulk`, `profile-bulk`, `*-ttm-bulk`, …) | **Not included**; "Bulk (Starter): No Coverage" | pricing:1950-1986 |
| Plan-level summary | "Annual Ratios & Metrics", "Historical Stock Price Data", "Financial Market News" | pricing:44-51 |

The code throttles itself below the rate limit. It waits `FMP_MIN_REQUEST_INTERVAL_SECONDS` (0.25 s,
so 240 requests per minute) between requests, across threads and processes (`settings.py:1676-1690`,
`data/fmp_client.py:437-460`). Its own docstring says FMP's enforcement details "were not verifiable"
(`data/fmp_client.py:82-87`).

### 1.2 What counts toward bandwidth

- The limit is a "trailing 30 days bandwidth limit" (pricing:95). The dashboard words it as "a 30-day
  rolling bandwidth limit" (usage-tab:35) and shows "Bandwidth Used/Last 30 Days" (usage-tab:43).
- The dashboard breaks usage down per base path: API Calls, Req Time, Req/Min, Success, Over Limit,
  Bad Request and **Size (MB)** (usage-tab:59-67). Per-path history is available up to 1 month back
  (changelog:319-321).
- Calls made through FMP's MCP server "count toward your existing API limits" (mcp:74). So any agent
  session with the FMP connector spends the same budget as the daemon.
- **Not stated in the docs:**
  - whether "Size" is measured compressed (gzip) or uncompressed;
  - whether failed, bad-request or over-limit responses count;
  - how fine-grained the rolling window is (per day, per hour or per request).

  Measure these yourself before relying on them (§6, rule 1).

### 1.3 The rolling window

Usage counts over the trailing 30 days (pricing:95). In practice, bytes downloaded on day D stop
counting 30 days later. So a big backfill cannot be "waited out" by the next billing date: it keeps
counting for a full month. **Not stated in the docs:** the exact expiry granularity.

Budget arithmetic: 40 GB / 30 days is about **1.33 GB/day** on average. November's usage (§3.1) was
about 21 GB in 28 days, or 0.75 GB/day. That was enough to exhaust the old 20 GB limit.

### 1.4 What happens over the limit

- "API Keys over the bandwidth limit are now restricted due to high data transfer and downloads"
  (changelog:377-379, entry dated 2025-02-24).
- **Not stated in the docs:** the HTTP status code and response body of a bandwidth refusal, and
  whether the restriction lifts as old usage drops out of the window.
- **Observed by this repo, not documented:** a short body containing "Limit Reach . Please upgrade
  your plan", arriving with HTTP 200, 402, 403 or 429 (`data/fmp_client.py:635-637`, `:949-962`). Since
  2026-12-01 the client treats it as a temporary outage: it counts toward the cooldown and never
  marks the endpoint dead. Before that fix it was misread as "endpoint not on the plan", and the
  endpoint was then skipped for the life of the process (`docs/known_issues/fmp_data_usage_limit_2026_11.md:24-27`).

### 1.5 Boosts

| Add-on | Price | Source |
|---|---|---|
| +20 GB/month bandwidth (1 active) | $19.00/month | addons-tab:41-45 |
| +50 GB/month bandwidth | $39.00/month | addons-tab:46-48 |
| +100 API calls/minute | $19.00/month | addons-tab:51-54 |

Add-ons are prorated and confirmed together in one dialog (changelog:203-205, 2026-05-21). A plan
upgrade is a different thing: Premium is 50 GB, Ultimate 150 GB (pricing:95).

### 1.6 Error and refusal responses

| Condition | Documented response | What this repo observed / does |
|---|---|---|
| Invalid or missing key | 401 (quickstart:145-149) | Error logged once per process; endpoint not marked dead (`data/fmp_client.py:979-992`) |
| Rate limit | 429 (quickstart:151-155) | Retried with backoff, honouring `Retry-After` capped at 30 s; counts toward the cooldown (`data/fmp_client.py:930-947`, `:514-537`) |
| Server error | 500 (quickstart:157-161) | Same as 429 |
| Endpoint not on the plan | Not stated in the docs | 402 "Restricted Endpoint", 403, or 200 with an "Exclusive/Special Endpoint…" body. The endpoint is marked dead **for the process** and recorded in `OUTPUT_DIR/fmp_plan_skips.json` (`data/fmp_client.py:994-1011`, `:1034-1050`, `:801-823`) |
| One parameter value not on the plan | Not stated in the docs | 402/403/200 with "Premium Query Parameter … value set for 'symbol'", e.g. `^VIX` on `historical-price-eod/dividend-adjusted`. Only that value is skipped (`data/fmp_client.py:154-162`, `:590-632`) |
| Bandwidth or usage limit | Not stated in the docs (§1.4) | "Limit Reach" body; treated as a temporary outage (`data/fmp_client.py:949-962`) |
| Non-plan 402 (billing or quota) | Not stated in the docs | Temporary outage, never marked dead (`data/fmp_client.py:964-973`) |
| MCP tool errors | `isError: true`, naming a plan restriction, rate limit, rejected key or timeout (mcp:193) | — |

The repo's status matrix is in `data/fmp_client.py:55-71`.

---

## 2. Endpoint table: every endpoint the code calls

Legend:

- **Plan**: what pricing.txt says for Starter. "US" means "Symbol Limited to US Exchanges".
- **Cycle**: the refresh time from `cycles`.
- **Now**: the cache TTL or call frequency the code uses today.
- **Rec.**: the recommended frequency.
- Per-call sizes in §3.1 are dashboard bytes divided by dashboard calls.
- Documented parameter **defaults** are not stated anywhere in api-docs. Its parameter tables give
  example values only, and api-docs:9 warns: "Do not assume endpoints have parameters other than the
  ones explicitly specified".

### 2.1 Quotes and market state

| Code function → main callers | FMP path, documented params | Plan | Cycle | Now | Rec. | Cheapest form |
|---|---|---|---|---|---|---|
| `quote` (`fmp_client.py:1079-1081`) → `FMPProvider.get_latest_quote` (`market_data.py:1186-1240`); paper broker fills and sizing (`execution/fmp_paper_broker.py:624`, `:1372`); `get_fundamentals` (`market_data.py:1623`) | `quote?symbol=` (api-docs:11076-11082) | US (pricing:725) | Real-Time (cycles:795) | 30 s in-process cache (`settings.py:1429-1432`); every order; every fundamentals cache miss | Keep. About 0.3 KB/call, so bandwidth is irrelevant | As is |
| (none) | `quote-short?symbol=` (api-docs:11118-11124). The example has only `symbol`, `price`, `change`, `volume` and **no timestamp** (api-docs:11126-11138) | US (pricing:726) | Real-Time (cycles:799) | No caller in the repo or its git history | Do not adopt for fills: the staleness checks need `timestamp` (`market_data.py:1222`) | — |
| `batch_quote` (`fmp_client.py:1099-1106`) → `FMPProvider.get_quotes_batch` (`market_data.py:1271-1333`) | `batch-quote?symbols=` (api-docs:11247-11253) | **Not included** (pricing:731) | Real-Time | Tried first by every new process, then marked dead and replaced by per-symbol `/quote` (`market_data.py:1298-1306`, `:1329-1330`) | Never call on Starter (§3.2 M5) | Per-symbol `/quote` |
| `aftermarket_quote` (`fmp_client.py:1084-1090`) → extended-hours quote book (`execution/extended_quotes.py:298-301`) | `aftermarket-quote?symbol=` (api-docs:11176-11182) | US (pricing:728); batch version not included (pricing:737) | Real-Time (cycles:807) | Per symbol per cycle in pre/post sessions, memoised per cycle book | Keep | As is |
| `exchange_market_hours` (`fmp_client.py:1093-1096`) → `shared/market_hours.py:61-71` | `exchange-market-hours?exchange=` plus an optional `timestamp` (api-docs:10284-10291) | Full (pricing:886) | **N/A** (cycles:531) | 60 s cache **per process** (`shared/market_hours.py:57-58`, `:88-97`); about 87 calls/day measured | Once per day, from `holidays-by-exchange` (§3.2 M11) | `holidays-by-exchange?exchange=NASDAQ&from=&to=` (api-docs:10314-10322) |

### 2.2 Daily and intraday bars

| Code function → main callers | FMP path, documented params | Plan | Cycle | Now | Rec. | Cheapest form |
|---|---|---|---|---|---|---|
| `historical_eod(variant=…)` (`fmp_client.py:1109-1139`) → `FMPProvider.get_intraday_bars("1d")` (`market_data.py:1369-1392`), called by `HistoricalStore` top-ups, cold starts and re-backfills; beta legs (`market_data.py:1435-1456`); `ml/forecast_backfill.py:268-273` | `historical-price-eod/{light,full,non-split-adjusted,dividend-adjusted}?symbol=&from=&to=` (api-docs:1175-1183, 1206-1214, 1243-1251, 1277-1285). No `limit` or `page` is documented | US (pricing:926-929) | 5-15 minutes (cycles:100, 104, 108) | Bar counts are turned into calendar windows as `ceil(n × 1.45)` days (`market_data.py:1376-1377`). Every hourly cycle refreshes the in-progress bar before 16:30 ET (`historical_store.py:4721-4744`). A beta fetch covers 806 calendar days (`market_data.py:1424-1433`) | One final fetch per symbol per day after 16:30 ET. Full history only on a cold start or after a corporate action (§4) | Explicit `from`/`to` covering the missing dates plus one overlapping final bar |
| `historical_eod_full_range` (`fmp_client.py:1142-1291`) → nightly lab jobs (`scripts/lab_backtest.py:376-412`); `scripts/refresh_validations.py:2261`; `validation/harness.py:172`; `FMPProvider.get_daily_bars_between` (`market_data.py:1692-1734`) → `execution/paper_liquidity.py` (45-day window, `:54`) | Same paths. It pages past an **undocumented** ~5,000-row cap by moving `to` back (`fmp_client.py:1150-1164`) | US | 5-15 min | Lab: **the whole history from 2004/2005/2009, for both `dividend-adjusted` and `non-split-adjusted`**, every night (§3.2 M1) | Persist per symbol and fetch only new dates (§4.3) | — |
| `intraday` (`fmp_client.py:1294-1323`) → `get_intraday_bars("1h")`, a 30-day window (`market_data.py:1394-1402`); 5-min bars in `scripts/paper_cost_calibration.py:176` | `historical-chart/{1min,5min,15min,30min,1hour,4hour}?symbol=&from=&to=&nonadjusted=&extended=` (api-docs:1313-1323, 1348-1358, 1453-1463) | 1min **not included** (pricing:931); 5min–4hour US (pricing:932-936) | Real-Time (cycles:116) | 15-min bars cache (`settings.py:1433`) | Keep; narrow `from` to what is needed | Smallest `from`/`to` window |

### 2.3 Company and fundamentals

| Code function → main callers | FMP path, documented params | Plan | Cycle | Now | Rec. | Cheapest form |
|---|---|---|---|---|---|---|
| `profile` / `company_profile` (`fmp_client.py:1326-1370`) → `get_fundamentals` static cache (`market_data.py:1626`); `execution/paper_liquidity.py:122-126` (cached per ET day); `api/data_api.py:1046` | `profile?symbol=` (api-docs:1527-1533) | Full global (pricing:178) | **Ad-Hoc** (cycles:137) | 24 h × jitter (0.5–1.0), memory and disk (`market_data.py:1103-1149`, `settings.py:1603-1611`). A cached row's `price` is dropped and `marketCap` comes from the fresh quote (`market_data.py:1162-1184`) | 7 days: the volatile fields already come from the quote | As is |
| `shares_float` (`fmp_client.py:1373-1375`) → static cache (`market_data.py:1633`); `scripts/refresh_validations.py:4787` | `shares-float?symbol=` (api-docs:1901-1907) | US (pricing:189) | Daily (cycles:177) | Static cache, 12–24 h | 24 h without the downward jitter | As is |
| `key_metrics_ttm`, `ratios_ttm` (`fmp_client.py:1378-1385`) → `get_fundamentals` (`market_data.py:1629-1630`) | `key-metrics-ttm?symbol=`, `ratios-ttm?symbol=` (api-docs:3802-3808, 3870-3876) | US (pricing:456-457) | Key Metrics: Filing Date (cycles:294). Financial Ratios TTM: Filing Date (cycles:298). Key Metrics TTM is not listed separately | Composite fundamentals cache: 6 h default (`settings.py:1586-1589`), 18,000 s live (`market_data.py:1771`), jittered | 24 h, or refetch only after a filing (§5.4) | As is (about 2 KB/call) |
| `income_statement_ttm` (`fmp_client.py:1388-1390`) → `get_fundamentals` (`market_data.py:1631`); `data/fundamentals_crosscheck.py:519` | `income-statement-ttm?symbol=&limit=` (api-docs:3417-3424) | **Not included** (pricing:447) | Filing Date (cycles:282) | Called on every miss; costs one refused request per process | Remove on Starter (§3.2 M4) | — |
| `income_statement` (`fmp_client.py:1393-1404`) → `data/fundamentals_crosscheck.py:540` (CLI) | `income-statement?symbol=&limit=&period=` where period is one of `Q1,Q2,Q3,Q4,FY,annual,quarter` (api-docs:3164-3172) | US (pricing:441). Pricing states no period limit for income statements, unlike Key Metrics and Ratios, which are "Period Limited to Annual Reports" (pricing:453, 455) | Filing Date (cycles:266) | `period=quarter&limit=4`; measured 100% bad requests (§3.2 M10) | Probe once (§3.2 M10) | — |
| `financial_scores` (`fmp_client.py:1590-1592`) → `data/fmp_feeds_company.py:255` (no production caller found) | `financial-scores?symbol=` (api-docs:3959-3965) | US (pricing:458) | Filing Date (cycles:302) | — | Refetch on filing only | — |
| `dividends` (`fmp_client.py:1407-1413`) → static cache (`market_data.py:1632`); `get_dividends` (`:1749`); `data/catalyst_calendar.py:209` (no cache); `execution/paper_corporate_actions.py:177` (once per ET session per held symbol, `:14-16`) | `dividends?symbol=&limit=` (api-docs:855-862) | US (pricing:1116) | 1-2 hours (cycles:59) | See callers; the paper-lab ledger (~500 names) is calendar-gated since 2026-12-04 (`PAPER_CA_DIVIDEND_CALENDAR_ENABLED`): estimate 565 to 170-250 calls/day, to be measured | One `dividends-calendar` call per day; per-symbol calls only for listed symbols (§5.1) | `limit` (documented, default not stated) |
| `splits` (`fmp_client.py:1416-1427`) → `execution/paper_corporate_actions.py:183` | `splits?symbol=&limit=` (api-docs:1108-1115) | US (pricing:1125) | 1-2 hours (cycles:87) | Once per ET session per held symbol; 437 calls/month (the paper-lab ledger, ~500 names, skips most of them since 2026-12-03: calendar-gated, `PAPER_CA_SPLIT_CALENDAR_ENABLED`) | One `splits-calendar` call per day (§5.1) | `limit` |
| `peers` (`fmp_client.py:1634-1636`) → `api/data_api.py:384-387` (on demand) | **Path is wrong.** The docs have `stock-peers?symbol=` (api-docs:1678-1684) | Full (pricing:181) | Ad-Hoc (cycles:149) | — | Fix the path (§3.2 M14) | — |

### 2.4 Analyst, earnings and news

| Code function → main callers | FMP path, documented params | Plan | Cycle | Now | Rec. | Cheapest form |
|---|---|---|---|---|---|---|
| `price_target_consensus` (`fmp_client.py:1430-1436`) → `pipeline/production_steps.py:2855` via `data/fmp_feeds_company.py:125`; `data/analyst_revisions.py:310` | `price-target-consensus?symbol=` (api-docs:723-729) | US (pricing:1064) | 25 minutes (cycles:26) | 24 h (`settings.py:1971-1979`, `production_steps.py:2814`) | Keep 24 h | As is |
| `grades_summary` (`fmp_client.py:1439-1447`) → same callers (`fmp_feeds_company.py:138`, `analyst_revisions.py:311`) | `grades-consensus?symbol=`. The docs call it "Stock Grades Summary" (api-docs:813-825) | US (pricing:1067) | 5-6 hours (cycles:46) | 24 h | Keep | As is |
| `earnings` (`fmp_client.py:1450-1462`) → `production_steps.py:3018` (12 h, `settings.py:1981-1988`); `data/catalyst_calendar.py:167` (every run, **no `limit`**, no cache); lab L7 events (`scripts/lab_backtest.py:950-956`) | `earnings?symbol=&limit=&includeReportTimes=` (api-docs:928-936) | US (pricing:1119) | 1-2 hours (cycles:67) | About 820 calls/day, about 13.5 KB/call (§3.1) | One `earnings-calendar` call per day; per-symbol calls only when that symbol's row changed (§5.1) | `limit` (a few rows) |
| `stock_news` (`fmp_client.py:1465-1506`) → `signals/news_catalyst.py:624-630` and `data/sentiment_sources.py:404-414`, **two separate fetchers of the same symbol** | `news/stock?symbols=&from=&to=&page=&limit=` (api-docs:10961-10971) | History up to 1 year (pricing:1006) | 5 minutes (cycles:745) | `limit=100` per page, up to 10 pages (`settings.py:2012-2034`); full refresh 6 h × jitter (`settings.py:2035-2047`) | One shared cache; incremental `from` = newest stored date (§3.2 M13) | Small `limit`, narrow `from` |

### 2.5 Macro, sector and insider data

| Code function → main callers | FMP path, documented params | Plan | Cycle | Now | Rec. | Cheapest form |
|---|---|---|---|---|---|---|
| `economics_calendar` (`fmp_client.py:1605-1612`) → `pipeline/production_steps.py:3373` (60-day window) via `data/fmp_feeds_market.py:494-530` (1 h cache, `:462`); `data/catalyst_calendar.py:262` | `economic-calendar?country=&from=&to=` (api-docs:2662-2670) | Range and history up to 1 year (pricing:1507) | 5 minutes (cycles:227) | **No `country` passed**, so the whole world comes back: about 368 KB/call | Hourly is fine | `country=US` (§3.2 M9) |
| `treasury_rates`, `economic_indicator` (`fmp_client.py:1537-1554`) → `data/fmp_macro.py:69`, `:118` | `treasury-rates?from=&to=`; `economic-indicators?name=&from=&to=` (api-docs:2593-2600, 2632-2640). Without `from`, economic-indicators now returns 3 months (changelog:79-81) | Full (pricing:1503-1504) | 2 h and 4 h (cycles:219) | Per macro refresh | Incremental `from` | — |
| `insider_trade_statistics` (`fmp_client.py:1557-1564`) → `production_steps.py:3196` | `insider-trading/statistics?symbol=` (api-docs:9864-9870) | Full (pricing:1373) | 3 hours (cycles:477) | 7 days (`settings.py:1990-1998`) | Keep | — |
| `sector_pe_snapshot`, `sector_performance_snapshot` (`fmp_client.py:1567-1587`) → `data/fmp_feeds_market.py:307-308` | `sector-pe-snapshot?date=&exchange=&sector=`; `sector-performance-snapshot?date=&exchange=&sector=` (api-docs:10077-10085, 9949-9957) | US, range up to 1 year (pricing:827, 835) | 1 hour (cycles:486, 502) | Once per cycle, dated today | Once a day after the close | `exchange=` |
| `standard_deviation` (`fmp_client.py:1639-1641`) → `data/fmp_feeds_market.py:441` (no production caller found) | **Path and parameters wrong.** The docs have `technical-indicators/standarddeviation?symbol=&periodLength=&timeframe=&from=&to=`, with `periodLength` and `timeframe` required (api-docs:10596-10606) | Timeframes 5min–1day, US (pricing:1595) | Real-Time (cycles:782) | — | Fix or delete (§3.2 M14) | — |
| `batch_index_quotes` (`fmp_client.py:1616-1618`) → `data/fmp_feeds_market.py:418` (no production caller found) | `batch-index-quotes?short=` (api-docs:8106-8112) | **Not included** ("All Index Quotes", pricing:1668) | Real-Time | — | Delete or gate (§3.2 M14) | — |
| `historical_sp500_changes` (`fmp_client.py:1621-1631`) → `data/fmp_universe.py:64-67` | **Path wrong.** The docs have `historical-sp500-constituent` (api-docs:8391) | **Not included** (pricing:1682) | 1-3 days | — | Remove from Starter config (§3.2 M14) | — |

### 2.6 Search and screener

| Code function → main callers | FMP path, documented params | Plan | Cycle | Now | Rec. | Cheapest form |
|---|---|---|---|---|---|---|
| `search_name`, `search_symbol` (`fmp_client.py:1644-1666`) → `data/fmp_screener.py:68` (webapp, on demand) | `search-name?query=&limit=&exchange=`, `search-symbol?…` (api-docs:55-60, 23-30) | Full global (pricing:329-330) | Not listed | 254 calls/month | Keep | `limit`, `exchange` |
| `company_screener`, `available_sectors`, `available_industries` (`fmp_client.py:1669-1697`) → `data/fmp_screener.py:114` | `company-screener` with filters, `page`, `limit`, `includeAllShareClasses` (api-docs:177-204); `available-sectors`, `available-industries` | Screener US only (pricing:334); lists Full (pricing:280-281) | Not listed | On demand | Cache the sector and industry lists for a week | `limit` |

---

## 3. Mistakes found

### 3.1 What the measured numbers say

Dashboard figures for 2026-11-02 to 11-30. "Per call" = bytes / calls.

| Endpoint | Calls | Bytes | Per call | Reading |
|---|---|---|---|---|
| `historical-price-eod` path A | 74.15k | 12.84 GB | ~173 KB | Full-history pulls mixed with many tiny top-ups |
| `historical-price-eod` path B | 34.52k | 6.72 GB | ~195 KB | Same pattern |
| `news/stock` | 31.6k | 1.11 GB | ~35 KB | 100-article pages carrying full article `text` |
| `earnings` | 22.98k | 310 MB | ~13.5 KB | Full earnings history on every call |
| `economic-calendar` | 114 | 42 MB | ~368 KB | Global calendar, no `country` filter |
| `quote` | 19.01k | 6 MB | ~0.3 KB | Fine |
| `ratios-ttm` / `key-metrics-ttm` | 5.1k each | ~10 MB each | ~2 KB | Fine |

The two EOD rows are 19.56 GB of about 21 GB in total (93-94%).

- **Inference, not verified:** the two "paths" are most likely `dividend-adjusted` and
  `non-split-adjusted`. Those are the two variants the lab fetches (`scripts/lab_backtest.py:234-235`),
  and the daemon also uses `dividend-adjusted`.
- **Estimate:** a `dividend-adjusted` row in the docs' example is about 140 bytes of JSON
  (api-docs:1287-1302). So ~173 KB is an average across a very wide range of call sizes.
- **Estimate:** the daemon's hourly in-progress-bar refreshes (M2) produce many 7-bar calls of about
  1 KB. If those dominate the call count, the remaining calls must be full-history pages close to the
  ~5,000-row cap.
- A per-endpoint byte meter would confirm this; it is planned as "PR 2" in
  `docs/known_issues/fmp_data_usage_limit_2026_11.md:3-6`.

### 3.2 The mistakes and their fixes

**M1 — Nightly lab jobs re-download every symbol's whole history, twice. (The biggest byte cost.)**

What it does:
- `lab_scheduler` runs Tuesday to Saturday at 02:30 (`scripts/com.investyo.lab-scheduler.plist:50-56`)
  over a universe of up to 500 names (`scripts/lab_scheduler.py:5-10`).
- Its bars cache file is named after the run's end date, `{family}_bars_{end}.pkl`
  (`scripts/lab_scheduler.py:258-263`; the sleeve stage does the same,
  `scripts/lab_sleeve_build.py:403-404`, `:652-653`).
- `load_bars` reuses a cache only when the symbols, start, end and variants all match
  (`scripts/lab_backtest.py:434-447`).
- So every new end date is a cache miss. Each miss fetches `dividend-adjusted` **and**
  `non-split-adjusted` (`scripts/lab_backtest.py:448-449`) from 2004, 2005 or 2009
  (`scripts/lab_backtest.py:207`, `scripts/lab_scheduler.py:77-78`) through `historical_eod_full_range`.
  That means about two 5,000-row pages per symbol per variant.

Fix:
- Keep one persistent per-symbol, per-variant bar store for the lab, like `HistoricalStore` but
  separate from `price_bars`.
- Fetch only `from = last stored date` to `to = end`.
- Refetch a symbol's whole history only when §4.4 detects a corporate action for it.
- Then build the dated pickle from the store, so the reads stay frozen and reproducible.

**M2 — The daemon refreshes the in-progress daily bar for every symbol every hour.**

What it does:
- When the last stored bar was written before 16:30 ET on its own date, every write-mode cycle asks
  for 7 bars again (`data/historical_store.py:881`, `:900`, `:4721-4744`).
- The daemon runs hourly from 04:00 to 20:00 ET (`.env`: `ORCHESTRATOR_INTERVAL_SECONDS=3600`). So
  that is about one EOD call per symbol per cycle.
- Each call is small, so this costs calls rather than bytes. It is still the likely source of most of
  the 108k EOD calls.

Fix (pick one):
- Refresh the in-progress bar at most every N hours, plus once after the 16:30 ET final cutoff.
- Or build today's partial bar from the `/quote` row the cycle already fetches. That row carries
  `open`, `dayHigh`, `dayLow`, `price` and `volume` (api-docs:11084-11109). This needs a parity check
  against the next EOD fetch first.

**M3 — Beta always downloads 806 days of bars per symbol.**

What it does:
- The beta window is `BETA_LOOKBACK_DAYS × 1.6` = 806 calendar days (`data/market_data.py:1424-1433`).
- The stored-bars path refuses a store that does not reach the start of that window
  (`data/market_data.py:1534-1537`). The code itself says this usually sends beta to the network
  (`data/market_data.py:1503-1507`).
- Live `BARS_BACKFILL_DAYS=400` (from `.env`) gives a store of about 580 calendar days, so the store
  never qualifies.
- So every fundamentals cache miss (every 2.5–5 h per symbol, `data/market_data.py:1766-1777`)
  fetches about 550 rows of `dividend-adjusted` bars for that symbol (`:1444-1451`).

Fix (pick one):
- Cache each symbol's beta for a trading day.
- Or make the stored span cover the beta window: backfill at least `BETA_LOOKBACK_DAYS` trading days
  once, then top up.

**M4 — `income-statement-ttm` is called but not on Starter.**

- Pricing says "Not included" (pricing:447). The repo's own records agree: HTTP 402 latches on
  2026-11-29 and 11-30 in `fmp_plan_skips.json`, and `docs/FMP_INTEGRATION.md:24`.
- `get_fundamentals` still calls it (`data/market_data.py:1631`). So does the crosscheck CLI
  (`data/fundamentals_crosscheck.py:519`).
- Every process pays one refused request before the latch kicks in.

Fix: skip it when a configured plan tier says Starter (see M5). The `ratios_ttm.netIncomePerShareTTM`
fallback already exists (`data/fmp_fundamentals.py:91-99`, `:336-340`).

**M5 — Plan refusals are forgotten by every new process.**

What it does:
- The "not on the plan" latch lives in process memory (`data/fmp_client.py:144-151`).
- The persisted file is for observability only and "never skips a request"
  (`data/fmp_client.py:801-804`).
- Scripts, CLIs (the `rh-*` agents' `data.catalyst_calendar` and `fundamentals_crosscheck` runs) and
  daemon restarts each re-probe every out-of-plan endpoint.
- That is the measured `batch-quote` row: 109 calls, 98% bad. It is also part of the
  `income-statement` row: 405 calls, 100% bad.

Fix:
- Add a static Starter capability table: endpoints pricing.txt lists as "Not included", namely
  `batch-quote`, `batch-quote-short`, `batch-aftermarket-*` (pricing:731-737), `income-statement-ttm`
  (447), `historical-chart/1min` (931), `batch-index-quotes` (1668), `historical-sp500-constituent`
  (1682) and every bulk endpoint (1950-1986).
- Have `_fmp_get` refuse those with zero network cost, behind a `FMP_PLAN_TIER` setting.
- Optionally also honour a "Restricted Endpoint" latch in `fmp_plan_skips.json` for a few days.
  Mind the file's mixed quality: it holds 403 latches clustered within one minute on 2026-11-19 for
  endpoints the dashboard shows succeeding (`dividends`, `earnings`, `ratios-ttm`, `treasury-rates`),
  so don't trust old entries blindly.

**M6 — `batch-quote` and `batch-quote-short`.** Both are "Not included" on Starter (pricing:731,
733). The batch-first design in `market_data.py:1271-1333` only pays off on Premium and above (US, UK
and Canada, pricing:758-759). On Starter, go straight to per-symbol `/quote` (M5's table).

**M7 — `quote-short`.**
- 5 calls, 60% success. No caller exists in this repo or in its git history (checked on the live
  checkout). They most likely came from an FMP MCP connector session, which counts toward the same
  limits (mcp:74). That source is not verifiable from here.
- The endpoint is on Starter (pricing:726), but it returns no `timestamp` (api-docs:11126-11138). Do
  not swap it in for `/quote` anywhere a quote's age is checked.

**M8 — `grades-summary`.** There is no such path. The documented "Stock Grades Summary" is
`grades-consensus` (api-docs:813-819). The code was fixed on 2026-11-23 (`data/fmp_client.py:1439-1447`,
live commit `0b572e936`), so the 702 bad requests (100%) are from before the fix.

**M9 — `economics-calendar` vs `economic-calendar`, and the missing `country`.**
- The documented path is `economic-calendar` (api-docs:2662). The wrong `economics-calendar` (175
  calls, 100% bad) was fixed on 2026-11-20 (live commit `b544651c9`).
- Still open: the correct path is called without `country` (`data/fmp_client.py:1605-1612`), and the
  daemon asks for 60 days (`pipeline/production_steps.py:3372-3373`). Result: about 368 KB per call
  for a feed whose consumers want US events.

Fix: add the documented `country` parameter (api-docs:2668) and pass `country=US`. Starter allows a
range of up to 1 year (pricing:1507), so the 60-day window is allowed.

**M10 — `income-statement`: 405 calls, all bad.**
- Pricing lists it for Starter ("Symbol Limited to US Exchanges", pricing:441) with no period limit
  stated. The plan-skips file shows 403 latches for both `income-statement` and
  `income-statement?period=quarter` on 2026-11-19.
- **Why it fails is not stated in the docs.** The plan summary promises "Annual Ratios & Metrics"
  (pricing:47).
- The only caller is the crosscheck CLI, with `period=quarter&limit=4`
  (`data/fundamentals_crosscheck.py:540`). It runs as a new process each time, so each run pays one
  more refusal (M5).

Fix: probe once by hand with `period=annual` and `period=quarter`, record the answer in
`docs/FMP_INTEGRATION.md` §2, and add the refused form to M5's table.

**M11 — `exchange-market-hours` is polled about 87 times a day for data FMP says has no refresh
cycle.**
- The cycle is "N/A" (cycles:531).
- The code caches it for only 60 s, and per process (`shared/market_hours.py:57-58`). Dashboard:
  2.43k calls, 10% over limit.

Fix:
- Fetch `holidays-by-exchange?exchange=NASDAQ&from=&to=` once a day (or once a week) and keep it on
  disk. It is on Starter (pricing:887; cycle N/A, cycles:535).
- It returns `isClosed`, `adjOpenTime` and `adjCloseTime` (api-docs:10323-10340), so half days are
  covered too.
- Compute open or closed locally from that list.
- Keep `exchange-market-hours` only as a once-per-session cross-check. Note it also accepts a
  `timestamp` (api-docs:10291).

**M12 — `earnings` downloads full history, per symbol, many times a day.**
- `catalyst_calendar.earnings_leg` calls `earnings(symbol)` with no `limit` and no cache
  (`data/catalyst_calendar.py:163-167`), on every agent run.
- The daemon refetches each symbol every 12 h (`pipeline/production_steps.py:2971`, `:3010-3018`).
- Lab L7's events cache is keyed by end date (`scripts/lab_scheduler.py:80-81`, `:263-265`), so it
  refetches nightly.

Fix:
- Fetch `earnings-calendar?from=&to=` once a day (api-docs:962-971). It covers every US symbol, with
  up to 1 year of history (pricing:1121), and refreshes every 1-2 hours (cycles:71).
- Refetch a symbol's `earnings?symbol=&limit=N` only when the calendar shows that symbol has a new or
  changed row (a new `epsActual`, or a moved date).
- Give `catalyst_calendar` a disk cache keyed by ET date.

**M13 — News is fetched twice per symbol, 100 articles at a time.**
- `signals/news_catalyst.py:584-630` and `data/sentiment_sources.py:383-414` each page `news/stock` for
  the same symbols with `limit=100`.
- Even the "incremental" path re-downloads a whole 100-article page, including each article's full
  `text`, to find out that it already has most of them.

Fix:
- One shared per-symbol article store that both consumers read.
- Incremental `from` = the newest stored `publishedDate` (date granularity).
- A small first page (the docs' example is `limit=20`, api-docs:10971), widened only when every row
  on the page is new.
- The parameter is named `symbols`. Whether a comma list works is **not stated in the docs**; the
  wrapper claims it does (`data/fmp_client.py:1475-1477`). Verify with one probe before batching
  symbols into one call.

**M13 resolved (FMP PR 3, 2026-12-01).** `data/fmp_news_store.py` is the shared per-symbol article store
(SQLite under `LOCAL_DATA_ROOT/fmp_news/`, no article `text`). Both the news catalyst and `FMPNewsSource`
read it; once a symbol's window is stored, a cycle sends one `limit=20` (`FMP_NEWS_INCREMENTAL_PAGE_LIMIT`)
newest-gap request with `from` = the date of the stored coverage end minus one day, shared by both
consumers, and none when the other consumer fetched it in the last 5 minutes. A full walk runs only on a
cold store, a coverage gap, or the weekly jittered safety re-walk (`NEWS_HEADLINE_FULL_REFRESH_SECONDS`,
default 604800). A restart is warm. Symbols are still one per request (the comma-list probe was not run).
See `docs/FMP_INTEGRATION.md` §15. The daemon half of M12 changed in the same PR: the news catalyst reads
next earnings dates from `earnings_events` instead of the network, and the earnings feed refetches every
12 h only within 2 days of a stored event, otherwise every 48 h. PR 6 (`docs/FMP_INTEGRATION.md` §19) resolved
the rest for the daemon paths: one memoised download per symbol per cycle, `limit=12` on every daemon caller
(`catalyst_calendar` included). Lab L7 and the research scripts still fetch full history.

**M14 — Wrong paths that are not in the measured table yet.**

| Code | Wrong path | Documented path | On Starter? | Fix |
|---|---|---|---|---|
| `data/fmp_client.py:1636` | `peers` | `stock-peers` (api-docs:1678) | Yes, Full (pricing:181) | Fix the path |
| `data/fmp_client.py:1641` | `standard-deviation` | `technical-indicators/standarddeviation` with required `periodLength` and `timeframe` (api-docs:10596-10604) | Yes | Fix the path, or delete it (no production caller found) |
| `data/fmp_client.py:1631` | `historical-sp-500` | `historical-sp500-constituent` (api-docs:8391) | **No** (pricing:1682) | Fix the path; on Starter it will be refused anyway |
| `data/fmp_client.py:1618` | `batch-index-quotes` | Path correct (api-docs:8106) | **No** (pricing:1668) | Gate or delete |

`docs/FMP_INTEGRATION.md:24` lists `/peers` as "confirmed working on Starter". That conflicts with the
docs' path. Re-probe it before trusting that line.

**M15 — Unrequested history and other responses larger than needed.**
- `get_intraday_bars("1d", lookback_days=252)` asks for 366 calendar days
  (`data/market_data.py:1376-1377`). API callers such as `api/data_api.py:1464` and the advisory
  fallbacks (`engine/advisory.py:1089-1097`) go straight to the provider instead of `HistoricalStore`,
  so they re-download a year each time `_BarsCache` (15 min) expires. Route them through
  `HistoricalStore`.
- `dividends`, `splits` and `earnings` all accept a documented `limit` (api-docs:862, 1115, 935). Resolved
  for `earnings` and `dividends` in PR 6 (`docs/FMP_INTEGRATION.md` §19; probed live 2026-12-01: honoured,
  newest first); `splits` is a handful of rows and unchanged.

---

## 4. Bar history rules

### 4.1 The four EOD variants

| Variant | Fields in the docs' example | What the docs say | Source |
|---|---|---|---|
| `light` | `symbol, date, price, volume` | "simplified stock chart data … date, price, and trading volume" | api-docs:1169-1197 |
| `full` | `open, high, low, close, volume, change, changePercent, vwap` | "full price and volume data" | api-docs:1200-1234 |
| `non-split-adjusted` | `adjOpen, adjHigh, adjLow, adjClose, volume` | "without adjustments for stock splits" | api-docs:1237-1268 |
| `dividend-adjusted` | `adjOpen, adjHigh, adjLow, adjClose, volume` | "adjusted for dividend payouts" | api-docs:1271-1302 |

What the docs leave out:
- **The docs do not state that `light` and `full` are split-only.** Nor do they state that
  `dividend-adjusted` is also split-adjusted.
- The repo's rule (`light`/`full` are split-only; only `dividend-adjusted` matches yfinance's
  split-and-dividend adjustment) comes from its **own live comparison**, not from api-docs
  (`data/fmp_client.py:185-194`, `settings.py:1951-1969`, `scripts/verify_fmp_bars.py`).
- The docs' examples for `non-split-adjusted` and `dividend-adjusted` carry the same `adj*` field names
  and the same numbers (api-docs:1253-1268 vs. 1287-1302). Field names cannot tell you which variant
  you got.

Rules:
1. Keep `FMP_BARS_ADJUSTMENT=dividend-adjusted`. Never change it without `scripts/verify_fmp_bars.py`
   passing (CLAUDE.md rule).
2. `light` is the smallest row. Use it only where its adjustment basis has been verified by the same
   script. Until then it is not a cheaper drop-in for returns.

### 4.2 The row cap and the history range

- **Row cap: not stated in the docs.** The repo observed that one request returns at most about
  5,000 rows (the newest ones), silently, and that `page`/`limit` are ignored
  (`data/fmp_client.py:1150-1164`). api-docs documents only `symbol`, `from` and `to` for these paths
  (api-docs:1181-1183), and warns not to assume other parameters (api-docs:9).
- **History range:** pricing says Starter has **5 years** (pricing:127). The repo observed data back
  to 2008 (`docs/FMP_INTEGRATION.md:24`), and the lab asks for data from 2004/2005
  (`scripts/lab_backtest.py:207`).
- FMP has tightened unenforced plan limits before: "clarifying previously unenforced limitations"
  (changelog:345-349, 2025-04-07). **Ask the operator** whether the lab may keep depending on
  pre-2021 FMP history. If FMP enforces the 5-year range, those studies lose their early data
  without any error.

### 4.3 Fetch incrementally with `from`/`to`

1. Always send both `from` and `to`, as explicit dates computed from the store. Do not send a bar
   count converted with the 1.45 calendar factor (`data/market_data.py:1376-1377`).
2. `from` = the last **final** stored bar (the one-bar overlap feeds the drift check in §4.4).
   `to` = today in ET, or the last completed session.
3. Fetch after the close. FMP processes EOD adjustments "after market close" (changelog:331-333,
   2025-04-10), and the EOD cycle is 5-15 minutes (cycles:108).
4. A cold start fetches only the history the reader needs (`BARS_BACKFILL_DAYS`), once.
5. Never key a bars cache by run date (M1). Key it by symbol and variant, and append.

### 4.4 Detecting re-adjustment after a dividend or split

**Not stated in the docs:** whether or when FMP rewrites earlier `dividend-adjusted` rows after an
ex-date, or whether `non-split-adjusted` changes on a dividend. Two layers:

1. **Reactive (exists today).** `HistoricalStore` compares the stored Close with the top-up's Close on
   overlapping final bars. A gap above 5e-4 triggers a full re-backfill of that symbol
   (`data/historical_store.py:891`, `:4840-4915`). This works only if the top-up overlaps at least one
   final stored bar.
2. **Proactive (recommended).**
   - Once a day, call `dividends-calendar?from=&to=` and `splits-calendar?from=&to=` (api-docs:890-898,
     1139-1147). Both are on Starter (pricing:1118, 1127) and refresh every 1-2 hours
     (cycles:63, 91).
   - A symbol with an ex-date in (last check, today] gets one full-history refetch of the affected
     variants. Every other symbol gets only its top-up.
   - Dividend gate in use (2026-12-04, lab ledger only, `PAPER_CA_DIVIDEND_CALENDAR_ENABLED`): the calendar only ever
     skips a per-symbol call; the window is 8 days and a symbol's last full check must be at most 7 days old.
   - Each calendar row carries `symbol` and `date`, and splits carry `numerator`/`denominator`
     (api-docs examples).
   - Verify once by probe whether `non-split-adjusted` moves on a dividend. Until then, treat it like
     `dividend-adjusted` for splits only.

### 4.5 Why `eod-bulk` does not fit

- **Not on Starter:** "Eod Bulk (Starter): Not included" (pricing:1986).
- Even on Ultimate it is one date per call for every listed symbol worldwide: the docs' example row
  is a `.CA` symbol, and `date` is the only parameter (api-docs:13496-13502).
- It returns `adjClose` but no adjusted OHLC, as strings (api-docs:13506-13517). Its adjustment basis
  is not stated, and its response size is not stated.
- For about 140 symbols it would download the whole market to use well under 1% of it. A backfill
  would take one call per historical day.
- Per-symbol incremental `dividend-adjusted` calls (§4.3) are far cheaper at our universe size.

---

## 5. Starter data we don't use yet

Each item improves an existing feature. The ones marked **ask operator** add data the platform does
not consume today, so they need the operator's OK under CLAUDE.md's "Development focus" rules.

### 5.1 Market-wide calendars, so we refetch only when something changed

| Endpoint | Plan / cycle | Replaces | Saving |
|---|---|---|---|
| `earnings-calendar?from=&to=&page=&includeReportTimes=` (api-docs:962-971) | Starter, 1 year of history (pricing:1121); 1-2 h (cycles:71) | Per-symbol `earnings` polling (M12) | Hundreds of calls/day become a few. `includeReportTimes` adds confirmed/estimated status and expected report time (changelog:191-193), which helps the existing earnings blackout |
| `dividends-calendar?from=&to=&page=` (api-docs:890-898) | Starter, 1 year (pricing:1118); 1-2 h (cycles:63) | Per-symbol `dividends` in `paper_corporate_actions` and `catalyst_calendar`; drives §4.4 | Many calls/day become one. Used since 2026-12-04 by the paper-lab ledger's dividend gate (`data/dividend_calendar.py`: one `[today-8, today]` call per ET day, row shape and ~165 rows / ~37 KB per day measured on 2026-12-03; `fmp_client.dividends_calendar`), as a negative filter only (nothing is booked from a calendar row); main and sleeves still call per-symbol `dividends`; `catalyst_calendar` could read the same day's calendar (follow-up, not done) |
| `splits-calendar?from=&to=&page=` (api-docs:1139-1147) | Starter, 1 year (pricing:1127); 1-2 h (cycles:91) | Per-symbol `splits` (437/month); drives §4.4 | Same. Used since 2026-12-03 by the fundamentals price-basis guard (`data/split_calendar.py`: one 7-day-window call per ET day, ~5 KB; `fmp_client.splits_calendar`); the paper corporate-actions path still calls per-symbol `splits` on main and sleeves; the paper-lab ledger reads this same day's calendar (`split_calendar.day_rows`, no second request) as a negative filter and calls per-symbol `splits` only for first-time names, calendar hits, anchors that moved earlier, stale records and one weekly phase day per symbol |
| `holidays-by-exchange?exchange=&from=&to=` (api-docs:10314-10322) | Starter, Full (pricing:887); N/A (cycles:535) | `exchange-market-hours` polling (M11) | About 87 calls/day become about 1 |

### 5.2 Batch endpoints that are on Starter

| Endpoint | Plan | Use |
|---|---|---|
| `market-capitalization-batch?symbols=A,B,C` (api-docs:1840-1846; the comma list is in the docs' example) | US (pricing:187); Real-Time (cycles:169) | Refresh `marketCap` for the whole universe in one call. The cost-tier lookup and `_refresh_cached_profile` (`data/market_data.py:1162-1184`) could use it when no fresh quote is at hand, e.g. the Yahoo-priced outage fills that fall back to `mid_cap` (`docs/known_issues/fmp_data_usage_limit_2026_11.md:75-78`) |
| `shares-float-all?page=&limit=` (api-docs:1932-1939) | US (pricing:190); Daily (cycles:181) | Paged float for every US symbol. At about 140 symbols this probably costs more bytes than 140 small per-symbol calls. List it, but don't adopt without measuring |
| `company-screener` with `page`/`limit` (api-docs:177-204) | US (pricing:334) | One page returns `sector`, `industry`, `marketCap`, `price`, `volume` and `lastAnnualDividend` per symbol. It could refresh the slow profile fields for a whole universe. It also returns an FMP `beta`, which we compute differently; using that would be new data (**ask operator**) |

There is no batch form of `profile`, `ratios-ttm`, `key-metrics-ttm`, `earnings` or EOD bars on
Starter: the bulk versions are "Not included" (pricing:1952-1986).

### 5.3 Cheaper parameters on endpoints we already call

- `economic-calendar`: `country=US` (M9).
- `dividends`, `splits`, `earnings`: `limit` (M15).
- `news/stock`: a small `limit` plus an incremental `from` (M13).
- `search-name` / `search-symbol`: `exchange=` (api-docs:61-63).
- `historical-chart/*`: the narrowest `from`/`to`. Stay off `1min`: "Not included" (pricing:931),
  and latched with 402 on 2026-11-26 in `fmp_plan_skips.json`.

### 5.4 Refetch fundamentals only after a filing

- The TTM ratios, key metrics, scores and statements all refresh on "Filing Date" (cycles:266-302).
- `sec-filings-financials?from=&to=&page=&limit=` (api-docs:11625) lists financial filings across
  the market. It is on Starter ("Latest SEC Filings: Full Access", pricing:606) and refreshes hourly
  (cycles:864).
- `financial-reports-dates?symbol=` (api-docs:4350; pricing:465) gives per-symbol report dates.
- One call a day to the former would tell `get_fundamentals` which symbols filed. Everything else
  could keep its TTM payloads for days. This changes the cache policy of an existing feature, but it
  calls an endpoint new to this repo: **confirm with the operator**.

### 5.5 Analyst history (ask operator)

- `grades-historical?symbol=&limit=` (api-docs:786-793; US, pricing:1066; 2 h, cycles:42) and
  `price-target-summary?symbol=` (api-docs:688; US, pricing:1063; 25 min, cycles:22) would give
  `data/analyst_revisions.py` history it now builds by taking its own snapshots.
- The repo treats current consensus as "not point-in-time" (`data/fmp_client.py:1430-1447`).
  Whether these histories are point-in-time is **not stated in the docs**.
- New data: **ask operator**.

### 5.6 Not useful at our size, or not on Starter

- **Not on Starter:**
  - Bulk endpoints (pricing:1950-1986).
  - All batch quote endpoints (pricing:731-751).
  - `income-statement-ttm` and the other TTM statements (pricing:445-451).
  - Earnings transcripts (pricing:1168-1176).
  - Form 13F (pricing:1221-1237).
  - ETF holdings (pricing:1422).
- **Not useful even if available:** `ETag`/`Last-Modified` caching headers exist only on bulk CSV
  downloads (changelog:159-161). Whether the JSON endpoints support conditional requests is **not
  stated in the docs**.

---

## 6. Rules for new code (review checklist)

1. **Budget every new FMP caller.** In the PR, state: calls per day, an estimated per-call size (rows ×
   ~140 B for bar rows, api-docs:1287-1302), and the resulting MB/day. The whole platform has about
   1.33 GB/day at the 40 GB limit (§1.3). Until the byte meter ("PR 2") exists, a new caller above
   ~50 MB/day needs the operator's OK.
2. **Go through `data/fmp_client.py` only.** One throttle, one breaker, one set of latches
   (CLAUDE.md "shared rate limiters per host").
3. **Check the path against api-docs and the plan against pricing.txt before writing the wrapper.**
   Cite both in the wrapper's docstring. "Not included" means do not call it (M5).
4. **Send only documented parameters** (api-docs:9). Always send `from`/`to` where they are
   documented, and `limit` where it is documented.
5. **No cache TTL shorter than FMP's cycle time** (`cycles`). For "N/A", "Ad-Hoc" or "Filing Date"
   data, cache for days and invalidate on an event (§5.1, §5.4).
6. **History is incremental.** Persist per symbol and variant. Never key a bars cache by run date.
   Refetch whole history only on a cold start or a detected corporate action (§4).
7. **Cache across processes.** A disk cache under `LOCAL_DATA_ROOT` survives daemon restarts and CLI
   runs. A 60-second in-process cache is not a cache for a CLI.
8. **One consumer per dataset.** If two modules need the same FMP data (news, M13), share one
   fetcher and cache.
9. **Scripts and backfills check the budget first.** A bulk script prints its expected calls and
   bytes, and refuses to run past a configured share of the remaining 30-day budget.
10. **Remember MCP spend.** FMP MCP connector calls in agent sessions count toward the same limits
    (mcp:74). The MCP `limit` defaults to 50 when not passed (mcp:168).
11. **Keep `FMP_BARS_ADJUSTMENT` and the variant rules** (§4.1). A variant change needs
    `scripts/verify_fmp_bars.py` to pass, plus a re-backfill.
12. **Write down what the docs leave out.** If behaviour depends on something not stated in the docs
    (row caps, history depth, refusal bodies), record the probe and its date in
    `docs/FMP_INTEGRATION.md`, and handle the failure without making up values (CONSTRAINT #4/#6).
