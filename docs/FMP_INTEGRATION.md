# FMP Data Integration

**Source:** `data/fmp_client.py`, `data/fmp_fundamentals.py`, `data/fmp_macro.py`, `data/fmp_feeds_company.py`, `data/fmp_feeds_market.py`, `FMPProvider` in `data/market_data.py`. News (§7, 2026-08 addition): `data/fmp_client.py::stock_news`/`parse_news_published_date`, `data/sentiment_sources.py::FMPNewsSource`, `signals/news_catalyst.py::fetch_company_headlines`/`fetch_next_earnings_any`. Symbol search & screener (§9, 2026-08 addition): `data/fmp_client.py::search_name`/`search_symbol`/`company_screener`/`available_sectors`/`available_industries`, `data/fmp_screener.py`.
**Verification gates:** `scripts/verify_fmp_bars.py` (bars adjustment convention), `scripts/verify_fmp_screener.py` (§9 — symbol search & sector/industry screener, against the operator's own key)
**Architecture reference:** `docs/architecture/data-layer.md`'s "FMP data layer" bullet
**Planning source:** this document, `docs/architecture/data-layer.md`, and `CLAUDE.md`'s FMP bullet are all derived from the integration plan (`i-just-signed-up-modular-abelson`); where a claim below could not be independently re-verified against a live response by the agent that wrote it, that is stated explicitly rather than presented as confirmed.

Every setting in this document defaults to today's exact pre-FMP behavior. Nothing here is active until an operator explicitly flips a flag in `.env` — this document exists so that flip is an informed one.

---

## 1. What FMP is used for

The platform's entire fundamentals and price stack ran, until this integration, on unauthenticated Yahoo/yfinance scraping — fragile by construction, and several downstream metrics were already silently broken or fabricated as a result (see `CLAUDE.md`'s FMP bullet for the specific list: `Institutional Velocity` hardcoded to `0.0`, `dividend_growth_rate` falling back to a fabricated 2% constant, `fetch_macro_raw` falling back to hardcoded macro constants, and others). Financial Modeling Prep becomes the **primary, opt-in source** for quotes, bars, and fundamentals, with the existing yfinance/Yahoo providers kept as automatic fallbacks — never removed, never bypassed silently. Alongside that replacement role, four genuinely new feeds land as **diagnostic-only dashboard columns**: analyst consensus/grades, an earnings calendar with surprise history, treasury-rate and economic-indicator macro supplements, and insider-trading + sector-snapshot statistics. None of the four is a scored signal (see §1a below) — they exist to give an operator more to look at, not more for the strategy engine to trade on.

**1a. Why none of the four new feeds is a `SignalModule`.** `signals/` modules are backtested through the purged-CV validation harness before they can earn a `SIGNAL_WEIGHTS` entry — that is the platform's whole quality bar for anything influencing `final_score`. None of the four new feeds has point-in-time history on day one (FMP serves only the *current* analyst consensus, for example — targets get revised, and there is no archived "what did the consensus say on date X" to backtest against). A signal the repo cannot backtest cannot earn a weight. This is also the no-lookahead *guarantee mechanism*, not just a policy: because nothing new ever enters `signals/` or `dto_models.py`, nothing new ever needs to pass through the perturbation/lookahead test harness in the first place.

---

## 2. Account tier and its consequences

The integration was planned and probed against a **Starter** plan.

**2026-12-01 correction and bandwidth note.** The account hit Starter's 20 GB rolling-30-day bandwidth limit on 2026-11-30, and FMP refused every request until the operator added a 20 GB boost (the limit is now 40 GB). Read [`FMP_API_USAGE_GUIDE.md`](FMP_API_USAGE_GUIDE.md) before adding or changing any FMP call. It holds the plan limits, every endpoint we call with FMP's refresh cycle and the recommended cadence, and a review checklist. Two corrections to the list below:
- `batch-quote` is **not** on Starter. FMP's pricing page lists all batch-quote endpoints as excluded, and live calls return HTTP 402 (98% of 109 calls in November).
- Starter's documented historical range is **5 years**. Older EOD rows have been served so far (the 2008 probe below), but that is observed behaviour, not a plan guarantee.

**Confirmed working on Starter:** `/quote` + `batch-quote`; EOD charts (confirmed back to 2008; a per-request observation, not a single-call completeness guarantee for a multi-decade window — see the Known Risks §6 entry on the 5,000-row cap) + intraday; `key-metrics-ttm`, `ratios-ttm`, `financial-scores` (note: `/income-statement-ttm` is Ultimate/Enterprise-only; `trailingEps` falls back to `ratios_ttm.netIncomePerShareTTM`); `/profile`, `/market-cap`, `/shares-float`, `/peers`; analyst `price-target-consensus`, `analyst-estimates`, `grades-summary`, `ratings-snapshot`; calendars (earnings/dividends/splits, including future-dated rows); `treasury-rates` (full curve, daily), `economic-indicators`, `economic-calendar` (the path is `economic-calendar`; `economics-calendar` returns 404, fixed 2026-11); `insider-trading/statistics`; `sector-pe-snapshot` + `sector-performance-snapshot` (date-parameterized); news; technical indicators.

**Confirmed blocked — verified `ACCESS DENIED`, requires Ultimate/Enterprise:** ETF & mutual-fund holdings, and **Form 13F / institutional ownership**.

**TTM payloads carry no date (probed 2026-11-16, AAPL):** `key-metrics-ttm` and `ratios-ttm` return metrics only — no period end, no filing date — so they cannot be matched to a filing period. `data/fundamentals_crosscheck.py` therefore reports them as `not_comparable` against EDGAR and uses the dated `income-statement-ttm` (402 on this plan) or the reported quarterly `income-statement` rows (`fmp_client.income_statement`; whether this plan serves them is unverified — an out-of-plan answer latches only `income-statement?period=quarter`, see below) for like-period TTM checks. A dated `income-statement-ttm` row is used only when its `date` matches the EDGAR TTM period end (±3 days); an undated or lagging TTM row falls back to the quarterly sum first. Quarters of 80–126 days count (52/53-week filers' 16/17-week quarters, e.g. Kroger Q1, Costco Q4), and a 4-quarter chain must span one fiscal year (350–380 days). The CLI exits 3 when nothing could be compared (2026-11-17).

Two honest, permanent consequences follow, stated plainly so nobody re-discovers them later as if they were bugs:

1. **`data/etf_holdings.py`'s SEC N-PORT path cannot be replaced by FMP.** ETF/mutual-fund holdings are Ultimate/Enterprise-only on this account. `data/etf_holdings.py` stays exactly as it is — SEC N-PORT via EDGAR, 1–5 months stale by the nature of that filing cadence. (The module was archived to `legacy/data/etf_holdings.py` in step 4d, 2026-09; this point now only records why FMP could not have replaced it.)
2. **`Institutional Velocity` cannot be fixed by this integration, and stays hardcoded `0.0`.** It is computed from `netPercentInsiderShares` / `sharesShort` / `sharesOutstanding`, but Form 13F (institutional ownership) is Ultimate-only and Starter has no short-interest feed at all — there is no FMP endpoint on this plan that could feed either half of that calculation. This is a **known, permanent limitation of the Starter tier**, not a bug to file against this integration or a gap left for a future PR to close. A future plan upgrade (Ultimate/Enterprise) is the only path that changes this.

**Which endpoints a running process has latched as out of plan** (2026-11): when `data/fmp_client.py` latches an endpoint (HTTP 402 "Restricted Endpoint", 403, or a 200 entitlement body) it also merges an entry into `OUTPUT_DIR/fmp_plan_skips.json` (schema v2: `{endpoint: {"latches": [{pid, reason, first_latched_at, last_latched_at}, ...]}}`, one latch per pid, at most 20 per endpoint; atomic write, never raises; v1 flat entries are still read and converted). The latch itself is still per process and resets on restart; keeping one latch per pid lets a reader tell the running daemon's skips from a script's or an earlier process's, and a script can no longer overwrite the daemon's entry. Limit: cross-process writes are read-merge-replace without a file lock, so two processes latching in the same instant can lose one entry until that process latches again (its next restart). `python -m observability.data_health` reports it (see `docs/architecture/observability-and-apis.md`). Seen live on Starter on 2026-11-16: `income-statement-ttm`, `news/stock` and `batch-quote` (all HTTP 402). **Latch key = path + restricting parameter (2026-11-17):** FMP restricts some endpoints per parameter rather than per path (`income-statement` with `period=quarter` while serving annual statements), so `_fmp_get` latches `path?period=<value>` when the request carries a `period` (`fmp_client._latch_key`; only `period` is in `_PLAN_RESTRICTED_PARAMS` — symbol/limit/date never are) and a refused quarterly call no longer latches the annual one. **A refused parameter VALUE never latches the endpoint (2026-11-20):** FMP refuses one value of a parameter with `Premium Query Parameter: 'Special Endpoint : This value set for 'symbol' is not available under your current subscription` (measured: `^VIX` on `historical-price-eod/dividend-adjusted`, which serves SPY/AAPL with 200 on the same account; and `from=2024-01-01` on `news/stock`, which serves recent news), as opposed to `Restricted Endpoint` for a whole endpoint. `_fmp_get` (`_refused_param_value`) now skips only `path?<param>=<value>` (`_fmp_dead_param_values`, per process, INFO once per key, not written to `fmp_plan_skips.json`); before, that 402 latched the whole bars endpoint and every later stock's bars in the process fell through to yfinance until a restart (`docs/known_issues/fmp_param_value_402_latched_whole_endpoint.md`). **Log level only (2026-11):** the file never skips a request, but a later process that latches an endpoint the file already records logs INFO instead of ERROR (`fmp_client._plan_skip_already_recorded`, read before this process writes), so a daemon restart no longer re-raises the same ERROR for `batch-quote`, `income-statement-ttm` and `news/stock`; the first-ever latch still logs ERROR. **404 log-once (2026-11):** a 404 raises `FMPNotFound(FMPUnavailable)`; from the second 404 on the same path `repeat=True` and the `data/fmp_feeds_market.py` feeds log it at DEBUG instead of WARNING. Nothing is latched or skipped (a 404 is a bad symbol/query, not a host or plan state). The file format is unchanged; such entries simply appear under keys like `income-statement?period=quarter`. A bare-path latch still covers every variant, and `is_endpoint_out_of_plan` accepts either form.

---

## 3. Settings reference

All 32 settings live in `settings.py` under `# --- 25. Financial Modeling Prep (data/fmp_client.py) ---` (the three news settings — §7 — were added 2026-08, next to `FMP_EARNINGS_ENABLED`/`FMP_ECON_INDICATORS`; `FMP_OPTIONS_HEALTH_ENABLED`, `FMP_OPTIONS_CONTEXT_ENABLED`, and `FMP_PEERS_ENABLED` — §3a/§3b below — were added alongside them; `FMP_SCREENER_ENABLED` — §9 below — was added next to `FMP_UNIVERSE_ENABLED`), are mirrored in `.env.example`, and (except the credential) are writable via `shared/env_io.py`'s `ALLOWED_KEYS` (edited from the web app's Settings → FMP screen, `/settings/fmp`; the Streamlit desktop app was deleted in 2026-09). **`FMP_API_KEY` alone never elects FMP as the active provider for anything.** All feed master gates enforce a genuine two-gate convention (the `STOCKTWITS_ENABLED` precedent) where a source is actually being REPLACED: quotes need `MARKET_DATA_PROVIDER=fmp` **and** `FMP_QUOTES_ENABLED`; bars need `MARKET_DATA_PROVIDER=fmp` **and** `FMP_BARS_ENABLED`, independently of the quotes gate; fundamentals need `FUNDAMENTALS_SOURCE=fmp` **and** `FMP_FUNDAMENTALS_ENABLED`; news needs `FMP_NEWS_ENABLED` **and** `FMP_API_KEY` (see §7); the eight diagnostic feeds (`FMP_ANALYST_ENABLED`, `FMP_EARNINGS_ENABLED`, `FMP_MACRO_ENABLED`, `FMP_INSIDER_ENABLED`, `FMP_SECTOR_SNAPSHOT_ENABLED`, `FMP_OPTIONS_HEALTH_ENABLED`, `FMP_OPTIONS_CONTEXT_ENABLED`, `FMP_PEERS_ENABLED`) are each a single, standalone gate — they add new columns/surfaces rather than replacing an existing source, so there is no second selector to require. When `MARKET_DATA_PROVIDER=fmp`/`FUNDAMENTALS_SOURCE=fmp` is set but the matching capability flag is `False`, that capability falls through **unconditionally** to the pre-existing default (yfinance for quotes/bars, Yahoo-derived for fundamentals) — this is deliberately independent of `FMP_FALLBACK_ENABLED`, since FMP is never attempted in the first place and there is nothing to fall back *from*. `CompositeProvider.quote_source`/`.is_realtime`/`.source_name` always report the provider that is genuinely serving, never `"fmp"` while its capability gate is off. `FMP_QUOTES_ENABLED` and `FMP_BARS_ENABLED` are fully independent: an operator can run quotes on FMP while bars stay on yfinance, or vice versa, from the same `MARKET_DATA_PROVIDER=fmp` selection.

### Credential (1) — `SECRET_KEYS` only, never GUI-writable

| Setting | Type | Default | Purpose |
|---|---|---|---|
| `FMP_API_KEY` | `Optional[str]` | `None` | Financial Modeling Prep API key. Absent → every request short-circuits with zero network cost and every FMP-backed feed degrades to its existing source or to `NaN`. |

### Client tuning (7) — throttle / retry / breaker

| Setting | Type | Default | Purpose |
|---|---|---|---|
| `FMP_BASE_URL` | `str` | `"https://financialmodelingprep.com/stable"` | Base URL every request is built from. The `/stable` family is the one the verified endpoint paths belong to. |
| `FMP_TIMEOUT_SECONDS` | `float` | `10.0` | Per-request HTTP timeout. A timeout is a transport error: never retried, but counts toward `FMP_COOLDOWN_THRESHOLD`. |
| `FMP_MIN_REQUEST_INTERVAL_SECONDS` | `float` | `0.25` | Minimum seconds between request issuance, shared machine-wide across every FMP consumer and process (the budget is per-account). `0.25` = 240 req/min by construction. Spacing counts from each request's scheduled slot, crediting up to half an interval of timer lateness, so the interval is the real pace (at most 5 requests in any second, 241 in any minute): `docs/known_issues/fmp_throttle_late_wake_drift_2026_12.md`. |
| `FMP_MAX_RETRIES` | `int` | `2` | Retries after a 429/5xx before giving up, with exponential backoff. Only 429/5xx are retried. |
| `FMP_RETRY_BACKOFF_SECONDS` | `float` | `2.0` | Base seconds for retry backoff; attempt N waits `FMP_RETRY_BACKOFF_SECONDS * 2**N` unless the server sent `Retry-After`. |
| `FMP_COOLDOWN_THRESHOLD` | `int` | `5` | Consecutive failed requests (429, 5xx, or transport error) after which FMP calls are skipped outright for `FMP_COOLDOWN_SECONDS`. |
| `FMP_COOLDOWN_SECONDS` | `float` | `300.0` | How long the cooldown stays open once the threshold is hit. Self-expiring — a recovered account resumes without operator action. |

`FMP_MIN_REQUEST_INTERVAL_SECONDS=0` with `FMP_MAX_RETRIES=0` and `FMP_COOLDOWN_THRESHOLD=0` reproduces un-throttled behavior exactly (the `GDELT_*` comment convention).

### Master feed gates (15) — default `True` by operator decision

| Setting | Type | Default | Purpose |
|---|---|---|---|
| `FMP_QUOTES_ENABLED` | `bool` | `True` | Master switch for FMP-sourced quotes. Also requires `MARKET_DATA_PROVIDER=fmp`. |
| `FMP_BARS_ENABLED` | `bool` | `True` | Master switch for FMP-sourced OHLCV bars. Also requires `MARKET_DATA_PROVIDER=fmp`. Read `FMP_BARS_ADJUSTMENT` and run `scripts/verify_fmp_bars.py` before enabling — see §4. |
| `FMP_FUNDAMENTALS_ENABLED` | `bool` | `True` | Master switch for FMP-sourced fundamentals. Also requires `FUNDAMENTALS_SOURCE=fmp`. |
| `FMP_ANALYST_ENABLED` | `bool` | `True` | Master switch for the analyst feed (price-target consensus + grades summary) as diagnostic columns. Single gate. |
| `FMP_EARNINGS_ENABLED` | `bool` | `True` | Master switch for the earnings calendar/surprise feed. Single gate. |
| `FMP_NEWS_ENABLED` | `bool` | `True` | Master switch for FMP as the PRIMARY company-news/earnings-date provider (also requires `FMP_API_KEY`). See §7. |
| `FMP_MACRO_ENABLED` | `bool` | `True` | Master switch for the macro feed (treasury rates + `FMP_ECON_INDICATORS`). Single gate. |
| `FMP_ECON_CALENDAR_ENABLED` | `bool` | `True` | Master switch for economics calendar diagnostic feed (`Next_Macro_Event`, `Next_Macro_Event_Date`). Single gate. |
| `FMP_INSIDER_ENABLED` | `bool` | `True` | Master switch for the insider-trading statistics feed (per-symbol cost). Single gate, separate from sector snapshots on purpose. |
| `FMP_SECTOR_SNAPSHOT_ENABLED` | `bool` | `True` | Master switch for the dated sector P/E + sector performance snapshots (2 requests/cycle total). Single gate. |
| `FMP_OPTIONS_HEALTH_ENABLED` | `bool` | `True` | Master switch for the fundamental-health overlay bundled into the options premium-directive matrix (Altman Z / Piotroski F / Net Debt-EBITDA / FCF Yield / 30-day realized vol). Single gate bundling three endpoints. See §3a below. |
| `FMP_OPTIONS_CONTEXT_ENABLED` | `bool` | `True` | Master switch for the market/qualitative-context overlay on the options premium-directive matrix (news headlines, capped at 3/symbol, + peer-comparison tickers). Single gate bundling two endpoints, deliberately separate from `FMP_OPTIONS_HEALTH_ENABLED`. See §3b below. |
| `FMP_PEERS_ENABLED` | `bool` | `True` | Master switch for the on-demand `GET /data/peers/{symbol}` peer-group lookup (webapp's Symbol Comparison "suggest peers" affordance). Single gate, deliberately separate from `FMP_OPTIONS_CONTEXT_ENABLED` despite both calling the same `fetch_peer_group` — different cadence/rate-limit shape (per-click vs. per-cycle batch). See §3b below. |
| `FMP_UNIVERSE_ENABLED` | `bool` | `True` | Master switch for using FMP's historical S&P 500 constituent-changes feed as the PRIMARY source for `universe_engine.py`'s point-in-time survivorship-bias reconstruction, with the Wikipedia "Selected changes" table scrape (removed from the live page entirely as of 2026-08) demoted to a fallback. Single gate. See §8 below. |
| `FMP_SCREENER_ENABLED` | `bool` | `True` | Master switch for the symbol-search + sector/industry-screener feed (`GET /data/symbol-search`, `GET /data/screener`, `GET /data/screener/filters`) — a universe-BROWSE capability, independent of the platform's own tracked watchlist/pipeline universe. Single gate covering all four wrapped endpoints. See §9 below. |

### Behavior knobs (9)

| Setting | Type | Default | Purpose |
|---|---|---|---|
| `FMP_FALLBACK_ENABLED` | `bool` | `True` | When `True`, an FMP failure falls through to the existing provider chain (quotes/bars: FMP → yfinance; fundamentals: FMP → Yahoo statement-derived → yfinance `.info`), logging a `WARNING`. `False` makes the chain `[primary]` only. |
| `FMP_QUOTES_REALTIME` | `bool` | `True` | Whether FMP quotes may be labelled real-time (`is_stale=False`). Defaults `True` by explicit operator decision. |
| `FMP_BARS_ADJUSTMENT` | `str` | `"dividend-adjusted"` | Which `/historical-price-eod` variant bars are pulled from: `"dividend-adjusted"`, `"light"`, `"full"`, or `"non-split-adjusted"`. **Not cosmetic — see §4, the single highest-risk setting in this integration.** |
| `FMP_ANALYST_REFRESH_HOURS` | `int` | `24` | Hours before a symbol's cached analyst consensus is re-fetched, measured from the newest row's real `fetched_at` (not its `as_of` date, so refreshes spread across the day; `docs/known_issues/fmp_analyst_refresh_midnight_stampede_2026_12.md`). Due symbols go stalest-first; an empty fetch for a symbol with a real row backs off `hours/4` in-process. |
| `FMP_EARNINGS_REFRESH_HOURS` | `int` | `12` | Hours before a symbol's cached earnings rows are re-fetched. |
| `FMP_INSIDER_REFRESH_DAYS` | `int` | `7` | Days before a symbol's cached insider statistics are re-fetched. A symbol is stamped "fetched" only when FMP answered (rows or an empty list); a failed fetch is retried next cycle (`docs/known_issues/insider_feed_stamp_on_failed_fetch_2026_11.md`). |
| `FMP_INSIDER_MIN_LAG_DAYS` | `int` | `45` | Minimum days a quarter must have been closed before its insider aggregate is consumed (Form 4s keep landing after quarter-end). A deliberate conservative judgment call, not a derived constant. |
| `FMP_ECON_INDICATORS` | `str` | `"unemploymentRate"` | Comma-separated `/economic-indicators` series names fetched when `FMP_MACRO_ENABLED=True` (e.g. `"unemploymentRate,GDP,CPI"`). A plain comma-separated string, not JSON — matches the `SENTIMENT_SOURCES` convention. |
| `FMP_NEWS_PAGE_LIMIT` | `int` | `100` | Articles requested per `/news/stock` page. Only consulted when `FMP_NEWS_ENABLED=True`. See §7. |
| `FMP_NEWS_MAX_PAGES` | `int` | `10` | Hard ceiling on pages fetched per symbol per call — bounds a wide backfill window. Older articles past the ceiling are an honest, logged gap, not a fabricated substitute. Only consulted when `FMP_NEWS_ENABLED=True`. See §7. |
| `FMP_MAX_SECONDS_PER_CYCLE` | `float` | `120.0` | Wall-clock budget for all FMP requests in one pipeline cycle. Once spent, remaining symbols degrade to `NaN` for that cycle rather than overrunning it. |

### Primary provider settings

`MARKET_DATA_PROVIDER` defaults to `'fmp'` and `FUNDAMENTALS_SOURCE` defaults to `'fmp'` by explicit operator override. Setting `FMP_API_KEY` remains mandatory for live requests.

---

## 3a. Options Matrix FMP health overlay (`FMP_OPTIONS_HEALTH_ENABLED`)

> **Archived (2026-09, steps 3d/4b/4f).** `reporting/options_snapshot.py` and `technical_options_engine.py` moved to `legacy/`, and `FMP_OPTIONS_HEALTH_ENABLED` / `FMP_OPTIONS_CONTEXT_ENABLED` are no longer `Settings` fields, so nothing in the active tree reads them. This section and the options-matrix half of §3b are kept as a record of the design.

A fifth diagnostic overlay, added on top of the four described in §1 — same "diagnostic-only, never a `SignalModule`" treatment, scoped specifically to the webapp's Options Matrix screen rather than the general dashboard.

**What it gates.** `FMP_OPTIONS_HEALTH_ENABLED` (default `False`) is a single gate bundling three endpoints that are always fetched together for one overlay concept ("is this credit-spread candidate financially healthy"), matching the `FMP_SECTOR_SNAPSHOT_ENABLED`/`FMP_INSIDER_ENABLED` precedent of one flag per logically-bundled feature:

| Endpoint | `data/fmp_client.py` wrapper | `data/fmp_feeds_company.py` / `data/fmp_feeds_market.py` shape function | Fields produced |
|---|---|---|---|
| `/financial-scores` | `financial_scores(symbol)` | `fetch_financial_scores(symbol)` | `altman_z_score`, `piotroski_f_score` |
| `/ratios-ttm` | `ratios_ttm(symbol)` | `fetch_key_ratios_ttm(symbol)` | `net_debt_ebitda`, `fcf_yield` (also `debt_to_equity`, `pe_ratio`, unused by the overlay) |
| `/standard-deviation` | `standard_deviation(symbol)` | `fetch_realized_volatility(symbol)` | `hv_30` (30-day realized volatility) |

`Days_To_Earnings` / `Earnings_Risk` are **not** gated by this flag — they reuse the pre-existing `FMP_EARNINGS_ENABLED` earnings-calendar feed (§3 above) via the durable `earnings_events` store (`HistoricalStore.get_earnings_events(symbol, after=<today>, limit=1)`), the same read pattern `pipeline/production_steps.py::_apply_fmp_earnings` already uses. No second earnings fetch of its own.

**Where the data flows.** `reporting/options_snapshot.py::write_options_matrix` is the ONE production caller that fetches these (per-symbol, each of the three sub-fetches independently try/excepted so one failing never blanks a sibling's data for the same symbol — CONSTRAINT #6) and passes them as plain kwargs into `technical_options_engine.build_premium_directive`, which is otherwise a pure, no-I/O function — it never fetches anything itself, only echoes whatever the caller supplies onto the row (`Altman_Z_Score`, `Piotroski_F_Score`, `Net_Debt_EBITDA`, `FCF_Yield`, `Days_To_Earnings`, `Earnings_Risk`, `Realized_Vol_30D`). The hydrated row is written to `output/options_matrix.json`, read by the Pilots API's pure file-reader (`pilots/options.py` → `GET /options`, deliberately never importing the engine), and rendered as badges on the webapp's Options Matrix screen (`webapp/src/screens/OptionsMatrix.tsx`'s `DirectiveCard`).

**`Integrity_OK`'s dual meaning.** `Earnings_Risk` (an earnings event scheduled inside the directive's `target_dte` window) folds into the same `Integrity_OK` boolean that the strike-grid/delta-target structural check already reports — a structurally clean directive with earnings risk still reports `Integrity_OK=False`. This is intentional: the one production consumer that reads `Integrity_OK` as an execution gate, `execution/options_queue_builder.py::passes_premium_gate`, wants a single "safe to queue" signal and already excludes any `Integrity_OK=False` row regardless of cause, matching this overlay's purpose of keeping credit spreads out of execution right before an earnings print. `Integrity_Issues` still lists the earnings warning as its own entry (`"⚠️ Earnings Announcement scheduled in N days (within target DTE M)"`), distinguishable from a genuine structural violation string. Gravity `step_38_options_matrix_integrity_audit` is unaffected — its fixtures never pass `days_to_earnings`.

**`Realized_Vol_30D` is diagnostic-only, never a fallback tier.** `build_premium_directive`'s existing IVR fallback chain (`True_IVR` → `IVR_Proxy` → hardcoded `50.0` neutral default) was NOT extended with `realized_vol_30d` as a third tier ahead of `50.0`: FMP's `/standard-deviation` returns a single current reading with no historical series this function can rank it against locally, so any "percentile" derived from one data point would be fabricated, not measured (CONSTRAINT #4). It is surfaced purely as a passthrough field for the operator to eyeball alongside the proxy/chain IVR.

**Flag-off is byte-identical.** With the default `False`, `write_options_matrix` never imports `data/fmp_feeds_company.py`/`data/fmp_feeds_market.py`, makes zero extra network calls, and every one of the seven fields above stays `None`/`False` — proven by `tests/test_options_snapshot.py::TestWriteOptionsMatrixFmpFlagsOff`.

---

## 3b. Options Matrix context overlay (`FMP_OPTIONS_CONTEXT_ENABLED`) + sector valuation & peer comparison (`FMP_PEERS_ENABLED`)

Closes the two remaining diagnostic-overlay modules from the original integration plan: analyst consensus / news / peer context on the options matrix, and sector P/E / peer-fundamental comparison in the webapp's Sector Selection and Symbol Comparison screens.

**Analyst consensus reuses `FMP_ANALYST_ENABLED` — no new flag, no second fetch.** The main orchestrator already fetches and persists analyst data every cycle (`pipeline/production_steps.py::_apply_fmp_analyst`, gated by the pre-existing `FMP_ANALYST_ENABLED`) into `HistoricalStore.upsert_analyst_snapshot`. `reporting/options_snapshot.py::write_options_matrix` reads it back via `HistoricalStore.get_analyst_snapshot(symbol)` rather than calling `fetch_analyst_snapshot` fresh — the same "reuse the durable store, don't re-fetch" pattern `Days_To_Earnings` already established for `FMP_EARNINGS_ENABLED`. `Analyst_Target_Upside` is computed locally in `options_snapshot.py` from the stored consensus and the current quote, mirroring `_apply_fmp_analyst`'s own upside calculation. Populates `Analyst_Target_Consensus` / `Analyst_Target_Upside` / `Analyst_Grade_Score` on the directive row.

**News + peers on the options matrix — `FMP_OPTIONS_CONTEXT_ENABLED`.** A single gate bundling `/news/stock` (`fetch_stock_news`, capped at 3 headlines/symbol to keep the JSON payload and UI compact) and `/peers` (`fetch_peer_group`), fetched fresh every `write_options_matrix` call (no cadence-gated store, same as the health overlay's endpoints) and passed straight into `build_premium_directive`'s already-existing `news_snippets`/`peers_list` kwargs — those kwargs and their `News_Snippets`/`Peers` row output predate this flag (added, but left unwired, by the health-overlay PR); this is a pure call-site wiring change. Kept as its own flag, separate from `FMP_OPTIONS_HEALTH_ENABLED`, because it's a different overlay concept (market/qualitative context vs. balance-sheet health) even though the call-site pattern (bundled gate, independent per-symbol try/except per sub-fetch) is identical. Rendered in `webapp/src/screens/OptionsMatrix.tsx`'s `DetailSheet` as "Analyst Consensus" and "News & Peers" sections, each field/sub-block independently null-when-absent.

**Sector valuation — reuses `FMP_SECTOR_SNAPSHOT_ENABLED`, no new flag.** `pilots/sector_selection.py::sector_selection_view()` (backing `GET /sector/selection`) now does one bulk `HistoricalStore.get_sector_snapshots(as_of=<today>)` read per request and maps `pe`/`change_pct` onto its existing per-sector similarity rows by sector name. No new persistence, no new fetch to gate — this is a pure DB read of the table `_apply_fmp_sector` already populates; if that flag is off, the table is empty and the new "P/E"/"1D Chg" columns on `webapp/src/screens/SectorSelection.tsx` render `—`. The same bulk read also feeds `pilots/symbols.py::compare_symbols` (backing `GET /symbols/compare`), which now additionally surfaces each compared symbol's `sector`/`sector_pe`/`sector_change_pct`.

**On-demand peer lookup — `FMP_PEERS_ENABLED`.** `GET /data/peers/{symbol}` (`api/data_api.py`) wraps `fetch_peer_group` for the webapp's Symbol Comparison "suggest peers" button — a single per-click, user-triggered fetch. Kept as its own flag, separate from `FMP_OPTIONS_CONTEXT_ENABLED`, despite both calling `fetch_peer_group`: different cadence/rate-limit shape (one per-click call vs. a per-cycle batch across the whole options universe), matching the `FMP_INSIDER_ENABLED`/`FMP_SECTOR_SNAPSHOT_ENABLED` precedent for why call-site cadence differences earn independent gates. Flag-off returns `{"peers": [], "reason": "..."}`, zero network calls, never a 500.

**Individual symbol P/E** (as opposed to the symbol's *sector* P/E above) in the Symbol Comparison table is deliberately NOT added to `compare_symbols` — that reader is documented as strictly persisted-state-only, no live engine imports. `SymbolComparison.tsx` instead makes a separate client-side call to the already-existing `GET /data/fundamentals/{symbol}` per selected symbol.

**Flag-off is byte-identical** for all three surfaces — proven by the flags-off test classes in `tests/test_options_snapshot.py`, `tests/test_pilots_sector_selection.py`, `tests/test_pilots_symbols.py`, and `tests/test_data_api_peers.py`.

---

## 4. The manual eyeball gates before flipping any flag live

These six items are the plan's own verification checklist, reproduced here so an operator does not need the full planning document to follow it. **Do not enable a flag past what these checks have actually confirmed.**

1. **Run `scripts/verify_fmp_bars.py` on KO/JNJ/AAPL over 2y.** Max abs relative close diff `< 1e-4` → conventions match. Otherwise **do not set `FMP_BARS_ENABLED=true`.**
2. **Print `map_fundamentals` output for KO and JNJ beside today's Yahoo output.** `dividendYield` ≈ 0.031 (**not** 3.1); `debtToEquity` ≈ 150-ish (**not** 1.5); `trailingPE` `NaN` for any loss-maker.
3. **Confirm every universe symbol's FMP `sector` is a key in `data/sector_descriptions.yaml`.** A sector FMP returns that this platform doesn't recognize silently downgrades the forecast config to `{"days":60,"model":"MC"}` — check before trusting the fundamentals path for the live universe.
4. **After the first FMP-enabled cycle:** `SELECT source, COUNT(*) FROM fundamentals_history WHERE as_of = DATE('now') GROUP BY 1`. A row of `yahoo_computed` means the chain fell back on you — investigate before assuming FMP is actually serving.
5. **Before `FMP_BARS_ENABLED=true` on an existing DB: delete `price_bars` and re-backfill.** `price_bars` has a `(symbol, date)` primary key, so flipping the bars source on an existing database splices two different adjustment conventions into one series at the cutover date — no test catches this, and nothing will warn you at runtime.
6. **Spot-check one `earnings_events` row against the company's IR page** — `eps_actual` should be `null` for the next scheduled date and populated for the last reported one.

**Why item 1 is the hard gate for `scripts/verify_fmp_bars.py` specifically:** FMP's `/historical-price-eod/full` looks like the obvious bars source, and it is wrong. The incumbent yfinance path (`data/market_data.py::YFinanceProvider`) fetches bars via `Ticker.history(auto_adjust=True)` — split **and** dividend adjusted. FMP's `light` and `full` EOD variants are **split-only**. `dividend-adjusted` is the variant that actually matches today's data. A mismatch here corrupts every return series, every indicator, every GARCH fit, and every backtest — and it does so *plausibly*: nothing fails loudly, the numbers just quietly stop meaning what they did. This is why `scripts/verify_fmp_bars.py` exists as a standalone, hand-run gate rather than a CI test: it is genuinely network-dependent, and the decision it informs (trust this adjustment convention or not) is exactly the kind of judgment call that should not be silently automated past.

---

## 5. Rollout sequencing

The integration shipped in three waves on branch `claude/fmp-data-integration-20aac7`, one PR to `main` per wave:

- **Wave 0 — Scaffold (2 agents, parallel).** Nothing behavioral. Agent S1 built the HTTP seam (`data/fmp_client.py`: throttle/retry/breaker, `reset_fmp_rate_limiter`, `get_fmp_call_stats`) and all 25 settings keys at once. Agent S2 built the schema/provider surface: `SOURCE`/`IS_REALTIME` class attributes on `data/market_data.py`'s provider classes, every new `config.COLUMN_SCHEMA` column, all four new `data/historical_store.py` table DDLs, and the four `_apply_fmp_*` NaN-fill-only stub functions in `pipeline/production_steps.py` that wave-1 agents later filled in. Both had to land and merge green before wave 1 started, specifically so wave-1 agents would have disjoint file ownership.
- **Wave 1 — Five agents, fully parallel.** F1 built `data/fmp_fundamentals.py` (the pure, I/O-free scale-conversion module) and the `FMPProvider` class in `data/market_data.py` — this is the **MVP**: wave 0 plus F1 alone is the shippable milestone if the rest of wave 1 had to be cut short. F2 built `data/fmp_macro.py` (treasury rates + econ indicators into the existing `macro_history` table) and fixed a pre-existing dead code path in `data/historical_store.py::_resolve_data_engine`. F3 built `data/fmp_feeds_company.py` (analyst consensus/grades + earnings calendar/surprises). F4 built `data/fmp_feeds_market.py` (insider statistics + sector snapshots). F5 (this document, `scripts/verify_fmp_bars.py`, and `docs/architecture/data-layer.md`/`CLAUDE.md`'s FMP bullets) had no shared-file touchpoints with the other four.
- **Wave 2 — Quotes + bars (1 agent, serialized).** Deliberately kept out of wave 1 and merged only after it: this is the highest-corruption-risk change in the whole plan (the bars adjustment convention), and it edits the same `FMPProvider` class F1 introduces, so it could not safely merge concurrently with F1's work. Adds `get_latest_quote`, `get_intraday_bars`, the `_select_quote_provider` `'fmp'` branch, the quote/bars fallback chain, and the `FMP_BARS_ADJUSTMENT` wiring — gated on `scripts/verify_fmp_bars.py` having already passed.

**What's shippable at each stage:** wave 0 alone ships nothing behavioral (pure scaffolding). Wave 0 + F1 (fundamentals) is the MVP — a real, usable FMP fundamentals path with automatic fallback, no bars/quotes risk taken on at all. Wave 0 + all of wave 1 adds the four diagnostic feeds and the macro supplement on top of that, still with quotes/bars untouched. Only wave 2, gated by a passing `scripts/verify_fmp_bars.py` run, unlocks FMP-sourced quotes and bars.

---

## 6. Known risks

Reproduced from the integration plan's own "Risks" section, largely verbatim, so a future operator or engineer can understand the honest risk profile here without re-reading the full planning document.

**Could silently corrupt results:**
- Bars adjustment convention (§4 above — the highest-severity risk in this integration; it fails *plausibly*, not loudly).
- Mixed-source `price_bars` splicing at the adjustment-convention cutover date on an existing database — no test catches this (manual gate item 5 is the only defense).
- `dividendYield` percent-vs-fraction: the unit guard catches an obviously-wrong value like `2.57`, but a *fraction-shaped percent* (e.g. `0.8` meant as "0.8%") passes the guard undetected.
- `beta` definition drift if a future change "simplifies" to FMP's `/profile.beta` (a vendor 5-year-monthly number) instead of the platform's own `Cov(stock,SPY)/Var(SPY)` computation — this would move the `Beta` column, the Quality Score's `beta < 1.0` bump, and the low-vol factor well past the platform's 1e-5 drift budget.
- Basic-vs-diluted EPS feeding into the Graham number if a future change reads the wrong EPS field.
- `trailingPE` sign flip for loss-makers if the `NaN`-on-non-positive-EPS clamp is ever removed.
- `previousClose` leakage making every name's `Price` silently become yesterday's close, if those fields are ever mapped (the plan explicitly says not to map them — see the fundamentals field-mapping table in the planning document).
- A silent fallback masquerading as success — this is why the fallback chain's four observability mechanisms (the `_source` key, per-provider serve counters, and a `WARNING` on every fallback) all exist and are load-bearing, not optional.
- The 6-hour positive fundamentals-cache TTL pinning a stale (fallback-served) dict for hours after FMP recovers — **this is not a bug to fix**; shortening it would re-hammer every provider on every cycle. The lever is `clear_fundamentals_cache()`, not a shorter default TTL.
- Throttle serialization turning an 8-way-parallel fundamentals fetch into roughly 25 seconds of serial issuance per cycle at steady state.
- Module-global rate-limiter state leaking between tests as silent skips if `reset_fmp_rate_limiter()` is not called in test fixtures.
- `historical_eod()`'s undocumented ~5,000-row-per-request cap on `/historical-price-eod/{variant}`: a window spanning more than ~19.8 trading years silently returns only the most recent ~5,000 rows and drops the older portion — confirmed live, `from_date='2005-01-01'` returned rows starting `2006-10-05`, dropping ~22 months — with `page`/`limit` silently ignored by this endpoint (unlike `stock_news`, which genuinely paginates via those params). Fixed for the one caller that needs a multi-decade window via `historical_eod_full_range()`, migrated into `scripts/refresh_validations.py` only — `historical_eod()` itself was deliberately left unchanged, so any *future* caller passing a multi-decade window to plain `historical_eod()` instead of `historical_eod_full_range()` will hit this silently again.

**Cannot be verified in this sandbox** (no live-market network access in this codebase's dev/CI environment):
- Every live response *shape and unit* claimed in the fundamentals field-mapping table — the field names and scales came from the FMP MCP connector probes plus FMP's documented conventions, not from responses read by the shipped implementation itself.
- Starter-tier entitlement for the three EOD variants beyond what was directly probed.
- Whether `/quote` is genuinely real-time on Starter (hence `FMP_QUOTES_REALTIME` defaults `False`).
- Actual 300/min rate-limit enforcement semantics (per-key or per-IP, burst-tolerant or strict) — the client's throttle defaults are a conservative ~240/min target, not a documented contract.
- Starter-vs-Premium status of `grades-consensus` (served on Starter, probed 2026-11-23; the old `grades-summary` path does not exist and 404s), `analyst-estimates`, and `economic-calendar` specifically — the 403/entitlement-detection path in `data/fmp_client.py` exists precisely so any of these degrade to `NaN` rather than a fabricated default if the plan boundary turns out to be different from what was probed.

**Not fixable on Starter, stated plainly** (see §2 above for the full explanation):
- `Institutional Velocity` stays hardcoded `0.0` — 13F is Ultimate-only, and Starter has no short-interest feed either.
- `data/etf_holdings.py`'s SEC N-PORT path and its 1–5 month staleness are unchanged by this integration.

---

## 7. Company news feed (2026-08 addition)

Added in response to an operator report of two related failures — a `RH_USERNAME`
resolution bug (fixed separately, see `CLAUDE.md`'s `.env`-resolution notes) and a
`FINNHUB_API_KEY is not set ... (or finnhub-python is not installed)` error from
`scripts/backfill_news_history.py` — that prompted the decision to make FMP the
PRIMARY company-news source. Finnhub was kept as a fallback at first and was
then removed outright in 2026-09 (vendor-removal PR: it was unreached on the live
config), so FMP is now the ONLY company-news / earnings-date provider.

**Endpoint used:** `data/fmp_client.py::stock_news` wraps `GET /news/stock`
(`symbols`, `from`, `to`, `page`, `limit` params). Verified live 2026-08 against a
real FMP key: a single 10-day window returned 99 and 93 articles across two pages,
and a query 6 months in the past still returned genuinely real, dated articles —
well past the ~3 month cap Finnhub's free tier used to impose. **Deliberately does NOT wrap `/news/press-releases`** — that endpoint
returned `"Restricted Endpoint... please visit our subscription page to upgrade
your plan"` (a plan-entitlement rejection, not a bug) against the Starter-tier
account this integration was verified with.

**`publishedDate` timezone — verified, not assumed.** FMP's news payload returns
`publishedDate` as a naive `"YYYY-MM-DD HH:MM:SS"` string with no timezone marker.
This was resolved by cross-referencing a real article rather than guessing: FMP
reported `publishedDate: "2026-08-02 14:51:00"` for a GlobeNewswire press release
whose OWN page states `"August 02, 2026 14:51 ET"` — an exact match. **FMP's news
timestamps are therefore US Eastern Time, not UTC.**
`data/fmp_client.py::parse_news_published_date` localizes via
`ZoneInfo("America/New_York")` (not a fixed UTC-4/UTC-5 offset, so EDT/EST
daylight-saving transitions are handled correctly year-round) before converting to
the UTC-aware `datetime` every other timestamp in this codebase uses. Getting this
wrong would have shifted every `news_history` day-bucket by up to 5 hours,
silently — exactly the class of "fails plausibly, not loudly" risk §6 above warns
about for the bars-adjustment setting; the same discipline (verify against a real,
independently-dated record) was applied here.

**Consumers (FMP-only):**
- `data/sentiment_sources.py::FMPNewsSource` (`name = "fmp_news"`) — a new,
  separately-selectable entry in `_SOURCE_REGISTRY`/`_SOURCE_PRIORITY` (first in
  the priority order). Opt-in: an operator must add `"fmp_news"` to `SENTIMENT_SOURCES`
  *and* set `FMP_NEWS_ENABLED=True` for it to run. Paginates, scores via the
  batched `score_headlines()` path, and is bounded by `deadline_exceeded()` like
  every other multi-request source in this module (the `GDELTSource` pattern).
- `signals/news_catalyst.py::fetch_company_headlines(symbol, lookback_days)` and
  `fetch_next_earnings_any(symbol)` — the top-level dispatcher functions. Each reads
  FMP only (`FMP_NEWS_ENABLED` + `FMP_API_KEY`) and returns the honest empty result
  (`[]` / `None`) when FMP is off, unconfigured, failing or has nothing — never
  raises, never fabricates. `NewsCatalystSignal`'s `pre_compute()` (internal method
  `_score_via_provider`), `llm/research.py`'s Opal grounding packet, and
  `engine/agent_sentiment.py`'s Antigravity agent tool all call these two
  dispatchers. (`build_finnhub_client()`/`fetch_company_news()`/
  `fetch_next_earnings()` and `FinnhubSentimentSource` were deleted.)
- `scripts/backfill_news_history.py` — `_fetch_headlines`/`_fetch_earnings_dates`
  are FMP-only (`_fetch_headlines_fmp`/`_fetch_earnings_dates_fmp`) and use a
  wide-date-range-in-one-call-then-reconstruct-locally approach, so a 6-month
  backfill still costs a small, bounded
  number of provider calls, not thousands. The pagination ceiling
  (`FMP_NEWS_MAX_PAGES`) is logged, not silently absorbed, when it's hit.

**Verified, live, 2026-08** (not merely fixture-driven): `stock_news` pagination
and date-window filtering; `FMPNewsSource.fetch()` end-to-end against real AAPL
headlines; `fetch_company_headlines`/`fetch_next_earnings_any` end-to-end,
including the earnings-date result (`2026-10-29`, matching a direct
`/earnings?symbol=AAPL` probe); the full `NewsCatalystSignal.pre_compute()` path
with FMP as the sole configured provider; the full `backfill_news_history.py`
`_backfill_symbol()` path including the page-ceiling warning path (deliberately
triggered with a low `FMP_NEWS_MAX_PAGES` to confirm the log fires and coverage
degrades honestly rather than silently).

**Removed 2026-09:** `FinnhubSentimentSource`, `FinnhubProvider`, the `FINNHUB_*`
settings and the `finnhub-python` dependency. A leftover `FINNHUB_API_KEY` line in
`.env` is ignored (`Settings` uses `extra="ignore"`).

---

## 8. S&P 500 constituent-changes feed (2026-08 addition)

Added because Wikipedia removed the "Selected changes to the list of S&P 500
components" table from `List_of_S%26P_500_companies` entirely (confirmed live,
2026-08 — not a markup/selector shift, the table content is gone), which broke
`universe_engine.py::fetch_and_cache_universe()` unconditionally on any fresh
clone with no pre-existing local `data/universe_cache.parquet`. FMP's historical
S&P 500 constituent-changes feed carries a similar date/added-ticker/removed-ticker
schema and replaces the Wikipedia changes table as the primary source, with
Wikipedia demoted to a fallback.

**Endpoint used:** `data/fmp_client.py::historical_sp500_changes` wraps
`GET /historical-sp-500` with no parameters (returns the full change history in
one call, unlike the paginated `/news/stock`).

**⚠️ NOT verified against a live FMP account.** Unlike every other feed in this
document, this one's endpoint path and response field names (`date`, and either
`symbol`/`addedTicker` for the added ticker, `removedTicker` for the removed one)
are best-effort from public FMP documentation only — this integration was built in
a sandbox with no live-market network access, and FMP's own docs site returned
HTTP 403 to automated fetches while researching it. The wrapper and dispatcher are
both written defensively specifically because of this: `fetch_sp500_changes_via_fmp`
(`data/fmp_universe.py`) never raises, and an empty result (wrong path, unexpected
field names, entitlement rejection, or any other failure) falls straight through
to the Wikipedia scrape unchanged — so a schema surprise degrades safely into a
no-op rather than corrupting the cached universe. **Before relying on
`FMP_UNIVERSE_ENABLED=True` as the working primary path (not just a safe no-op),
run `python3 universe_engine.py --report` with a real `FMP_API_KEY` and confirm:
the constituent/bias-report counts look sane, and `data/universe_cache.parquet`'s
change rows carry `_provider="fmp"` rather than silently falling back to
`"wikipedia"` the whole time.** Update this section with the result (real
confirmed field names and a "Verified live YYYY-MM-DD" note, matching §7's
convention) once that check has actually been run — do not treat this note as
satisfied by anything less.

**Wikipedia's current-constituents table is untouched by this change.** Only the
*historical changes* half of `fetch_and_cache_universe()` is FMP-eligible —
Wikipedia's first table (current S&P 500 roster) is unaffected by the "Selected
changes" table's removal and stays the unconditional source of truth for the
CURRENT roster regardless of `FMP_UNIVERSE_ENABLED`.

**Consumers, all provider-agnostic (FMP-first, Wikipedia-fallback):**
- `universe_engine.py::fetch_and_cache_universe()` — the sole call site. Tries
  `data.fmp_universe.fetch_sp500_changes_via_fmp()` first; an empty list (flag off,
  no key, `FMPUnavailable`, or nothing usable) falls through to the existing
  `_parse_wikipedia_changes_table()` unchanged. Each change row is tagged
  `_provider: "fmp"` or `"wikipedia"` in the cached parquet for exactly this kind
  of debugging.
- `validation/harness.py::run()` and
  `simulation_engine.py::print_survivorship_warning_for_backtest` — both already
  consumed `universe_engine.get_universe_with_survivorship_warning`; neither needed
  any change, since the FMP/Wikipedia split is entirely internal to
  `fetch_and_cache_universe()`. `validation/harness.py::run()` additionally gained
  its own guard (independent of this feed) so a universe-lookup failure of any
  kind degrades to an honest NaN-flagged `bias_report` sentinel instead of crashing
  the whole validation run — see `CLAUDE.md`'s "Degenerate-std guard convention"-
  adjacent bullet on this fix for detail.

**Flag-off is byte-identical.** With the default `False` (or no `FMP_API_KEY`),
`data.fmp_universe.fetch_sp500_changes_via_fmp()` returns `[]` with zero network
calls — `data/fmp_client.py` is never even imported by `universe_engine.py` in
that case (the import is lazy, inside `fetch_and_cache_universe()`) — reproducing
today's exact Wikipedia-changes-table behavior. Proven by
`tests/test_dead_letter_resilience.py::TestFetchAndCacheUniverseFMPPrimarySource::test_fmp_disabled_by_default_uses_wikipedia_changes_table`.

---

## 9. Symbol search & sector/industry screener (2026-08 addition)

Added because the Pilots PWA's Paper Broker "Quick Trade" panel and
"Automated Strategy Options Execution" auto-scan (see `CLAUDE.md`'s FMP
paper-trading-engine bullet) could already trade or scan any symbol, but had
no way to *discover* one outside the platform's own tracked watchlist — an
operator had to already know a ticker. This closes that gap: a real
symbol-name/ticker search plus a sector/industry/market-cap/price/beta/
dividend/volume screener, independent of the pipeline's tracked universe
(held positions ∪ `WATCHLIST` ∪ `watchlist.txt`).

**Endpoints used:** `data/fmp_client.py::search_name`/`search_symbol` wrap
`GET /search-name`/`GET /search-symbol` (company-name and ticker search,
respectively — `data/fmp_screener.py::search_symbols` tries the name search
first and falls back to the ticker search only if that yields nothing).
`company_screener` wraps `GET /company-screener` (sector, industry,
market-cap/price/beta/dividend/volume range filters, country, exchange,
`isEtf`/`isFund`/`isActivelyTrading`). `available_sectors`/
`available_industries` wrap `GET /available-sectors`/`GET /available-industries`
(static-ish enums for the screener's filter dropdowns).

**Verification status — distinct from both §7 and §8's precedents.** All
four endpoints were live-verified 2026-08, but via an **external FMP MCP
connector** (a separate, real, working FMP account) — not through this
repo's own `_fmp_get` throttle/retry/cooldown path, and not against the
operator's own `FMP_API_KEY`/tier. Confirmed response shapes (field names
below are exact, not best-effort):
- `search-name` / `search-symbol` → `[{"symbol", "name", "currency",
  "exchangeFullName", "exchange"}]`.
- `company-screener` (NOT `search-company-screener`: that path is HTTP 404 on
  FMP stable; it was wrongly used 2026-08-20 to 2026-10-05, see
  `docs/known_issues/fmp_company_screener_path_404.md`; the live response also
  carries `avgVolume`, which `data/fmp_screener.py` does not forward) →
  `[{"symbol", "companyName", "marketCap",
  "sector", "industry", "beta", "price", "lastAnnualDividend", "volume",
  "exchange", "exchangeShortName", "country", "isEtf", "isFund",
  "isActivelyTrading"}]`.
- `available-sectors` / `available-industries` → `[{"sector": "..."}]` /
  `[{"industry": "..."}]`.

**Before relying on `FMP_SCREENER_ENABLED=True` against the operator's own
key**: run `python scripts/verify_fmp_screener.py` — a real, network-dependent
manual gate (mirrors `scripts/verify_fmp_bars.py`'s convention exactly) that
exercises all five wrapped endpoints against the key actually configured in
`.env` and fails loudly (never a silent pass) if a row is missing an expected
field or a filter isn't honored server-side. Correction to an earlier
version of this note: this sandbox genuinely HAS live-market network access
to `financialmodelingprep.com` (confirmed live 2026-08 — a real HTTP 401 came
back for a deliberately invalid key) — the actual blocker to verifying this
feed end-to-end during development was the absence of a configured
`FMP_API_KEY`/`.env` file in the sandbox, not a network restriction. Only the
operator's own key/tier can complete this check; `scripts/verify_fmp_screener.py`
is the repeatable way to do it whenever that key is available.

**Not a `SignalModule`, not written into `SIGNAL_WEIGHTS`.** Like the other
diagnostic feeds in §1, FMP serves only the current search/screener result —
there is no point-in-time history to backtest against, so this is a
read-only, on-demand, request-scoped capability only, with no lookahead-test
obligation.

**Consumers:**
- `api/data_api.py::get_symbol_search` (`GET /data/symbol-search`),
  `get_screener_results` (`GET /data/screener`), and
  `get_screener_filter_options` (`GET /data/screener/filters`) — all three
  gated by `FMP_SCREENER_ENABLED`, all three degrade to an honest empty
  result + `reason` string on any failure, never a 500.
- `webapp/src/screens/SymbolScreener.tsx` — the Pilots PWA screen exposing
  free-text search, the filter form, and a handful of pure client-side
  filter presets (no new backend logic). Selected symbols hand off via URL
  query params (this codebase's one existing cross-screen pattern, see
  `Commands.tsx`'s `?builder=` param) into Paper Broker's existing Quick
  Trade panel (`?quickTradeSymbol=`) or auto-execute scan input
  (`?scanSymbols=`).

**Flag-off is byte-identical.** With `FMP_SCREENER_ENABLED=False`,
`data/fmp_screener.py`'s four functions all return `[]` with zero network
calls and `data/fmp_client.py`'s new wrappers are never even imported (every
import is lazy, inside the function body). Proven by
`tests/test_fmp_screener.py` (module-level gate/degrade coverage) and
`tests/test_data_api_screener.py` (endpoint-level flag-off/honest-reason
coverage for all three routes).

## 10. Company profile feed (2026-09 addition)

Added for the Pilots PWA's "Explain This Ticker" panel (`GET
/data/explain/{symbol}`, `api/data_api.py`), which needed a plain-English
"what does this company do" section — no plain-language company description
existed anywhere in this codebase before this addition; every other FMP feed
in this document is numeric/tabular.

**Endpoint used:** `data/fmp_client.py::company_profile(symbol)` wraps the
bare `profile(symbol)` call to `GET /profile` (single-symbol company profile
— name, description, sector, industry, exchange, website, CEO, market cap).
Unlike this module's other wrappers, `company_profile()` is not a thin
pass-through: it is the gated, never-raising entry point consumers should
call — `profile()` itself stays a bare `_fmp_get` wrapper for anything that
needs the raw call directly (mirroring `stock_news()`/`historical_eod()`'s
existing "gate lives one layer up" precedent, except here both the raw call
and its gated wrapper live in the same module because there is exactly one
consumer and no separate dispatcher file the way `data/fmp_universe.py`/
`data/fmp_screener.py` exist for §8/§9).

**⚠️ NOT verified against a live FMP account — field names are best-effort
guesses, explicitly flagged as such in the implementation plan that
introduced this feed.** Unlike §7's and §9's endpoints (confirmed live
against a real, working FMP account), this integration was built and
audited in a sandbox with no configured `FMP_API_KEY`, so nothing below has
been confirmed against a real `/profile` response. The commonly-documented
`/profile` fields (`companyName`, `description`, `sector`, `industry`,
`exchange`, `website`, `ceo`) are typical across FMP's v3 and `stable` API
families and are a reasonably safe bet. **The market-cap field name is
genuinely ambiguous and unresolved**: FMP's legacy `/api/v3/profile` family
documents `mktCap`, while the `stable` family this codebase's
`FMP_BASE_URL` defaults to (see §2) documents `marketCap` for the sibling
`/company-screener` endpoint (`docs/FMP_INTEGRATION.md` §9's confirmed
schema) — whether `/profile` on the `stable` family uses `mktCap`,
`marketCap`, or both was not checked against a live response as part of
this feature. `api/data_api.py::explain_ticker` is written defensively
because of this: it reads `prof_dict.get("mktCap") or prof_dict.get("marketCap")`
rather than trusting either name alone. `data/fmp_client.py::company_profile`
itself never depends on any specific field — it returns the first raw
profile dict unmodified, so a renamed/missing field degrades to a missing
key in the consumer's own read, never a wrapper-level crash. **Before
relying on this in production, run `python scripts/verify_fmp_profile.py`
against a real, configured `FMP_API_KEY`** (checks `companyName`/`sector`/
`description` are present and `description` is a genuine, non-trivial
string — see the script's own docstring for exit codes) and separately
confirm the real market-cap field name by inspecting one live response
directly. Update this section with a "Verified live YYYY-MM-DD" note (and
the real field name) once that check has actually been run — do not treat
this note as satisfied by anything less.

**Gate:** `settings.FMP_PROFILE_ENABLED` (default `True`, following this
document's established "diagnostic feed defaults on by explicit operator
decision" convention — see §3) plus `settings.FMP_API_KEY` being configured;
both are checked, in that order, before any request is built.
`company_profile()` never raises: an `FMPUnavailable` (429/5xx exhausted
retries, or the circuit breaker open) or any other exception is caught,
logged at WARNING, and degrades to `None` — the same "honest unavailable,
never a fabricated description" contract every consumer of this wrapper
relies on (CONSTRAINT #4).

**Not a `SignalModule`, not written into `SIGNAL_WEIGHTS`.** Like every
other diagnostic feed in this document, `/profile` serves only the CURRENT
company profile — there is no point-in-time history to backtest against, so
this is a read-only, on-demand, request-scoped capability only, with no
lookahead-test obligation.

**Consumers:**
- `api/data_api.py::explain_ticker` (`GET /data/explain/{symbol}`) — one of
  four independently-sourced sections in the aggregated "Explain This
  Ticker" response. Degrades to `{"available": False, "reason": "FMP
  profile unavailable for {symbol}"}` (every field `None`) on any failure —
  never a placeholder company name or fabricated description — so a
  `FMP_PROFILE_ENABLED=False` deployment and a genuine fetch failure render
  identically honest to the caller.

**Flag-off is byte-identical.** With `FMP_PROFILE_ENABLED=False`,
`data/fmp_client.py::company_profile()` returns `None` immediately after
one settings check, before `profile()` — and therefore `_fmp_get` and any
HTTP call — is ever reached; zero network calls. Proven by
`tests/test_fmp_client.py::TestCompanyProfile::test_company_profile_disabled_returns_none`
(asserts the underlying `profile()` mock is never called) and
`tests/test_verify_fmp_profile.py` (the manual verification CLI's own
gate-check coverage).

---

## 11. Every feature-code path is FMP-first (2026-11)

With the defaults (`MARKET_DATA_PROVIDER=fmp`, `FUNDAMENTALS_SOURCE=fmp`,
`FMP_BARS_ENABLED` / `FMP_QUOTES_ENABLED` / `FMP_FUNDAMENTALS_ENABLED=True`,
`FMP_FALLBACK_ENABLED=True`) every quote, bar, fundamentals and dividend read
in feature code now goes through `data.market_data.get_provider()`
(`CompositeProvider`): FMP first, yfinance only as that provider's fallback,
with a WARNING per fallback step. Until this change five call sites called
yfinance directly, so the platform hit Yahoo every cycle even with FMP
primary, and Yahoo rate-limited it:

| Former direct call | Now |
|---|---|
| `DataEngine.fetch_fundamentals_raw`: `yf.Ticker(s).dividends` per ticker per cycle (the main one) | `info["_dividends_series"]` from the FMP fundamentals payload (no extra request); `CompositeProvider.get_dividends` (FMP `/dividends`, then yfinance) only when the fundamentals came from a fallback. Helper: `data_engine.py::_dividends_for` |
| `DataEngine.fetch_technical_raw`: `yf.Ticker(s).history(period="2y")` (fallback of `fetch_technical_raw_cached`, and the SPY bars for the HMM when the store has none) | `get_provider().get_intraday_bars(s, lookback_days=504)`; output is OHLCV with a tz-naive index, the same shape as `HistoricalStore.get_bars()` |
| `allocators/dual_momentum.py`: `yf.Ticker(t).history(start, end)` when no `price_data` is passed | `CompositeProvider.get_daily_bars_between` |
| `research_engine.fetch_returns_for_clustering`: `yf.download` | `get_provider().get_intraday_bars` per symbol (63/126/252 trading days) |
| `validation/harness.py`: `yf.download("SPY", ...)` in the SPY fallback tier and in `run()` when no `X`/`y` is given | `CompositeProvider.get_daily_bars_between` |

`CompositeProvider.get_daily_bars_between(symbol, start, end)` is the
date-ranged bars route: `FMPProvider.get_daily_bars_between`
(`fmp_client.historical_eod_full_range`, paginated past FMP's 5,000-row cap)
then `YFinanceProvider.get_daily_bars_between` (a date-bounded
`Ticker.history`). `CompositeProvider.get_dividends` caches for
`FUNDAMENTALS_CACHE_TTL_SECONDS` (`FUNDAMENTALS_NEG_CACHE_TTL_SECONDS` after
a total failure).

**Dividend values are split-adjusted.** `data/fmp_fundamentals.py::_dividends_to_series`
now reads FMP's `adjDividend` (falling back to `dividend`). The plain
`dividend` field is the declared amount: NVDA's 2024-03 row reads
`dividend=0.04, adjDividend=0.004` across the 10:1 split (checked live
2026-11-18), and the dividend-growth CAGR in
`FundamentalDataDTO._calculate_dividend_growth_rate` would read every split as
a dividend cut. `adjDividend` matches yfinance's split-adjusted
`Ticker.dividends`, the series it replaces.

**What still uses Yahoo, and why:**

- The provider fallbacks themselves (`YFinanceProvider`,
  `YahooFundamentalsProvider` in `data/market_data.py`) when FMP fails or
  `FMP_FALLBACK_ENABLED` is on and FMP returns nothing. Set
  `FMP_FALLBACK_ENABLED=false` to never call Yahoo (a failed FMP read is then
  an honest gap).
- Option chains: `DataEngine.fetch_options_chain` and
  `YFinanceOptionsProvider`. FMP has no options-chain endpoint.
- The paper broker's opt-in stale-quote fill fallback
  (`FMPPaperBroker`, via `YFinanceProvider.get_latest_trade`), and its
  FMP-outage fallback for regular-hours fills and sleeve sizing (default on,
  §12).
- One-off operator scripts under `scripts/` (e.g.
  `scripts/build_ticker_sector_map.py`, `scripts/verify_fmp_bars.py`, which
  compares the two sources on purpose). `scripts/train_meta_labelers.py` reads
  through `CompositeProvider` and is FMP-first like the rest.
- A configuration that is not FMP (`FUNDAMENTALS_SOURCE=yahoo`, or
  `MARKET_DATA_PROVIDER=fmp` without `FMP_API_KEY`, which falls back to
  yfinance for the whole process with a WARNING at startup).

**Seeing how often Yahoo is still used.** Each fallback step logs a WARNING
`CompositeProvider: <quote|bars|fundamentals|dividends> provider <source> raised for <SYMBOL>`
(or `returned nothing for`), and the non-FMP fundamentals path logs
`falling back to raw yfinance .info`. `python -m observability.data_health`
counts these per cycle under the `yfinance_fallback` feed. In-process,
`data.market_data.get_provider_serve_counts()` counts which source served
each `(kind, source)` (it is not exposed over an API).

**Guard:** `tests/test_no_direct_yfinance_in_feature_code.py` fails if
`yf.Ticker`/`yf.download` (any alias) appears in non-test, non-`legacy/`,
non-`scripts/` code outside an allowlist with a reason per entry
(`data/market_data.py`, `DataEngine.fetch_options_chain`). Behavior tests:
`tests/test_fmp_first_feature_paths.py`.

### Intraday chart `extended` parameter (2026-11-26)

`data/fmp_client.py::intraday(..., extended=False)` adds `extended=true` to `/historical-chart/{interval}` when asked, so the response also includes pre-market and after-hours bars. Default callers send no such parameter and are unchanged. Only `scripts/paper_cost_calibration.py --fetch` passes it, for symbol-days holding a fill outside 09:30-16:00 ET. The parameter is documented by FMP but was not live-probed on the Starter plan; if FMP ignores it, those fills stay listed as unmeasured with a reason.

## 12. Outage fallback for paper fills (2026-12-01)

FMP's data-usage limit was reached on 2026-11-30 and every regular-hours paper order was rejected
(`docs/known_issues/fmp_data_usage_limit_2026_11.md`; playbook `docs/RUNBOOK.md` §3.33).

**Outage vs setup problem.** `_fmp_get` now sets `FMPUnavailable.kind`. `fmp_client.is_outage(exc)` is
True for `http_429`, `http_quota`, `http_5xx`, `http_402_quota`, `transport`, `retries_exhausted`
(`OUTAGE_KINDS`) and for a `FMPRequestSkipped` with cause `cooldown` or `byte_budget`
(`OUTAGE_SKIP_CAUSES`). It is False for `auth_401`, `entitlement`, `param_value_refused`, `http_404`
(`FMPNotFound`), `unparseable`, a skip for `no_api_key` / `dead_endpoint` / `dead_param_value`, an
exception with no kind and anything that is not an `FMPUnavailable`. A fallback may paper over an
outage, never a setup problem.

**"Limit reach" is a quota error, never a dead endpoint.** FMP's limit body ("Limit Reach . Please
upgrade your plan …") contains "upgrade your plan", one of `_ACCESS_DENIED_MARKERS`. A short body (≤ 2,000
chars, a bare string or a JSON object of ≤ 4 keys) containing "limit reach" is now caught before the
402/403/200-entitlement paths, with any of those statuses: kind `http_quota`, counted toward the cooldown,
never latched. With a 429 the kind is `http_quota` too. A long or list body (real data) is never read as one.

**Paper fills.** `execution/fmp_paper_broker.py` prices a regular-hours order (and
`get_live_quote_price`) at `YFinanceProvider.get_latest_trade` when the FMP `/quote` call fails with an
outage, under the same freshness rule as an FMP quote (details and conditions in
`docs/architecture/execution.md`). Settings: `PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED` (default on),
`PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE` (default 400), and `FMP_FALLBACK_ENABLED` must be on.
Fills are tagged `quote_source` (`fmp_quote`, `bid_ask_fallback`, `yfinance_stale_fallback`,
`yahoo_fmp_unavailable`). Extended-hours fills, corporate actions, lab bars and every Robinhood / real-money
path stay FMP-only or unchanged. Manual MCP paper orders (`broker_live_execution_mcp.py`) use the same
broker, so they get the fallback too. Symbols with ~15-minute-delayed Yahoo data always fail the 900 s age
limit and are rejected (a fail-closed selection effect, disclosed). A Yahoo fill has no market cap, so the
cost model prices it at the `mid_cap` tier when the FMP profile is also unavailable (cost slightly
overstated for a large cap; a yfinance market-cap fallback was not built).


## 13. Byte ledger, bulk-job admission, runaway cap and the usage anchor (2026-12-01, PR 2a)

FMP bills a rolling 30-day **byte** window (the dashboard's data usage). The account hit Starter's 20 GB on
2026-11-30 and every FMP feed stopped (`docs/known_issues/fmp_data_usage_limit_2026_11.md`). Module:
`data/fmp_usage.py` (stdlib only), called from `data/fmp_client.py::_fmp_get`. Status:
`python -m data.fmp_usage` (`--json`), and the `usage` block of `python -m observability.data_health`.

**The ledger.** One row per FMP response, written after it: time, pid, process label, job id, path,
`len(resp.content)`, the `Content-Length` header, the status and a kind (`transport`, `http_quota`). Error
bodies, retries and quota refusals are recorded; a transport error has unknown bytes (NULL, never 0). SQLite
at `LOCAL_DATA_ROOT/fmp_usage/ledger.db` (never `quant_platform.db`), WAL, a 100 ms busy timeout: a row that
cannot be written is logged (rate-limited) and dropped, so a quote never waits. Rows older than 35 days are
pruned. The label comes from `sys.argv`/`__main__` (`daemon`, `uvicorn:<app>`, `script:<module>`), with no
setter. 1 MB = 1,000,000 bytes (FMP's unit is not stated; decimal is the conservative reading). First week:
compare `bytes` with `content_length` to confirm which one FMP counts.

**Usage is an upper bound of what this machine knows.** Used = the anchor (counted in full for 30 days after
its `as_of`, never split by day: CONSTRAINT #4) + ledger bytes after the anchor within the trailing 31 days
+ the unreleased part of live job reservations. The ledger cannot see the FMP MCP connector, cloud sessions,
other machines or the nightly network tests. With no anchor in force and less than 31 days of ledger, usage is
**unknown and jobs are refused** (unknown is not zero). Record a dashboard reading with
`python -m data.fmp_usage anchor --mb <MB> --as-of <ISO time> --note "FMP dashboard"` (a naive time is US/Eastern);
a new anchor replaces the old one and prints the dashboard delta next to the ledger delta as a calibration
check. An anchor older than 7 days raises a once-per-ET-day alert.

**Outside a job a request is never refused for budget**, with one exception: the EOD runaway cap,
`EOD_RUNAWAY_CAP_MB = 500` bytes of `historical-price-eod/*` per process label per ET day. The daemon's bars
are 3-5 MB a day plus beta; the cap is per day, so an 806-day beta window or a whole-span re-backfill always
passes. A capped request raises `FMPRequestSkipped(cause="local_cap")`, logs ERROR and alerts **once per label
per ET day**. If the ledger cannot be read the cap **fails open** with one ERROR line: the daemon's bars never
stop because the meter broke. News, fundamentals and earnings are never refused; the 50/80/95% alerts report
them.

**Bulk work runs inside an admitted job.** `fmp_usage.admit(name, per_symbol_estimates,
refetch_allowance_mb=300, force=False) -> Job` (estimates in bytes, `{symbol: bytes}` or `[(symbol, bytes)]`
in processing order) runs in one `BEGIN IMMEDIATE` transaction and admits the **largest prefix** whose
estimate plus the allowance fits under every term:
- `0.9 x limit_in_force - used - 30 x (trailing-7-day non-job daily average)`; under one day of ledger the
  rate is measured over the daemon's active hours only (04:00-20:00 ET weekdays, at least 6 of them) and scaled
  to its 16 a day, an estimate (before that the rate is unknown and jobs are refused). An anchor taken before
  the ledger started has its unmetered gap filled at that rate (`pre_ledger_used_estimate_mb`);
- while a boost is active, `0.9 x base - projected_at_until` (below);
- bulk bytes this bulk day (noon ET to noon ET, so one evening + night is one day) + the prefix
  <= `FMP_BULK_DAILY_BUDGET_MB`, and the trailing 7 days <= `FMP_BULK_WEEKLY_BUDGET_MB`.
It also needs no shared quota stop (an `http_quota` row in the last `FMP_COOLDOWN_SECONDS`) and **bulk hours:
20:00-04:00 ET on weekdays, any time on weekends**; `force=True` (CLI `--force`, logged) lifts only the hours
rule. Every admitted job prints its reservation and the remaining budget before it starts (`Job.describe()`).
A job holds an `fcntl` lock on `fmp_usage/jobs/<job_id>.lock` for its whole life: whoever finds a reservation
whose lock is free (a killed job) settles it to the bytes it used, so a dead job never blocks the day.
`Job.close()` releases the unused part and runs a TRUNCATE checkpoint. Inside a job each request carries
`job=` (`historical_eod*`), is tagged with its id, and is refused (`FMPRequestSkipped(cause="not_admitted")`)
once the reservation is used or a quota stop is active. A job refused before any request: exit code **75**
(`fmp_usage.EXIT_NOT_ADMITTED`), nothing written. With `FMP_USAGE_METER_ENABLED=false` nothing is metered and
jobs run unmetered (logged).

`local_cap`, `not_admitted` and `not_in_plan` are **not** outage causes (`OUTAGE_SKIP_CAUSES`), so PR 1's
paper-fill fallback never fires on a local rule.

**The three bulk callers (PR 2a).** `scripts/lab_backtest.py::load_bars` (both variants; also reached by
`scripts/lab_sleeve_build.py`), `scripts/refresh_validations.py::_fetch_fmp_ohlcv_batch` and
`ml/forecast_backfill.py::step_1_fetch_data` estimate `symbols x variants x rows x 140 B` plus a 10%
allowance and need the **whole** list admitted: without the bar store (PR 2b) a prefix could not be kept, so
fetching one would only spend budget. A refusal writes no pickle and builds nothing (`lab_backtest` exits 75;
`refresh_validations` marks the strategy `fmp_not_admitted` and exits 75; the forecast backfill raises
`NotAdmitted` before any request). A ticker refused inside a backfill job is dropped from that run with **no
watchlist strike and no yfinance fallback**. `--force` is on `lab_backtest` and `refresh_validations`;
`AgenticForecastBackfiller(force_fmp_admission=True)` for the backfill. The lab's full reload (~1.7 GB in two
variants) exceeds the 1,500 MB daily budget, so the lab cannot reload until PR 2b's store.

**Plan limit and the temporary boost: December must fit in 20 GB.** `FMP_PLAN_30D_LIMIT_MB` (default 20000)
is the base plan and is never edited for a boost. `FMP_PLAN_BOOST_MB` (default 0) and `FMP_PLAN_BOOST_UNTIL`
(an ISO datetime, naive = US/Eastern, default None) add a boost that ends on its own:
`fmp_usage.limit_mb(at)` = base + boost while `at` < until, else base. Because every byte stays in FMP's
window for 30 days, anything downloaded after `until - 30d` is still counted on the day the limit drops back,
so while a boost is active admission also requires
`projected_at_until = ledger bytes after (until - 30d) + unreleased reservations + non-job rate x days to until
+ non-job rate x the pre-ledger gap (until - 30d, ledger start] [an estimate: no bulk job ran before 2a]
+ the anchor, only if anchor.as_of + 30d > until AND the ledger started after until - 30d (then in full)`
to stay under `0.9 x base`. Once the ledger covers `until - 30d`, every byte still in FMP's window at `until`
is already a ledger row, so a weekly re-anchor in December does not count twice (batch review 2026-12-01). Once `now` >=
until only the base term applies; nothing needs editing. Status shows base, boost, until and days left, and a
once-per-ET-day alert fires when the boost ends within 3 days. A closing job books any bytes whose ledger
row was dropped (busy ledger) as one `reconcile` row; a job's requests stop when the ledger cannot be read to
check the shared quota stop (fail closed), while the daemon's non-job path fails open. Housekeeping (prune,
alerts) runs on a background thread, off the request path. Operator values (2026-12-01): boost bought the
morning of 12-01, `FMP_PLAN_BOOST_MB=20000`, `FMP_PLAN_BOOST_UNTIL=2027-01-01T00:00-05:00` (deliberately a
few hours early); the 20,720 MB anchor of 2026-12-01T10:15-05:00 ages out at 12-31 10:15 ET, before until,
so the projection leaves it out.

**Measured out-of-plan table (`fmp_client.NOT_IN_PLAN_PATHS`).** Skipped with zero network as
`FMPRequestSkipped(cause="not_in_plan")`; `is_endpoint_out_of_plan` is True for them. Each entry is a
refusal measured on this account:

| Endpoint | Measured refusal |
|---|---|
| `batch-quote` | 109 calls, 98% refused (dashboard, November) |
| `income-statement-ttm` | HTTP 402 latched on 11-29 and 11-30 (`fmp_plan_skips.json`) |
| `historical-chart/1min` | HTTP 402 on 11-26 |
| `historical-sp500-constituent` / `historical-sp-500` | refused on the dashboard |

Consequences: `FMPProvider.get_quotes_batch` resolves per symbol through `/quote` (bounded, as before);
`get_fundamentals` no longer calls `income-statement-ttm` (trailing EPS from `ratios-ttm`'s
`netIncomePerShareTTM`); `data/fmp_universe.py` uses its Wikipedia path. Refused on FMP's **pricing page
only**, with no production caller and therefore not enforced: `batch-quote-short`, `batch-index-quotes`
(`fetch_volatility_benchmarks`, unwired), the bulk endpoints.

**Other client fixes.** An **HTTP 400** raises `FMPBadRequest(kind="http_400")`: an error, never data, not an
outage, never latched (the latch key ignores symbol and date). 404 handling and the per-process 402/403
latch are unchanged; a quota body never latches (pinned). `peers()` calls `/stock-peers` (re-probe before
trusting the §2 claim about `/peers`); `historical_sp500_changes()` calls `/historical-sp500-constituent`;
`standard_deviation` and `fmp_feeds_market.fetch_realized_volatility` are deleted (no production caller,
wrong path). `economic-calendar` sends the documented `country=US` from the daemon step and the catalyst
calendar (one wanted country), about 368 KB less per call. `historical_eod_full_range(strict=True)` raises
`FMPIncompletePages` when a follow-up page fails, repeats dates or runs out of `max_requests` (an empty
follow-up is a definite answer and is returned, not raised). `FMPProvider` reads "today" from the ET clock
seam (`historical_store._now_et`), and caches each symbol's beta per ET date (finite values only).

**Agents and the FMP MCP connector.** Connector calls bypass the ledger but count toward the limit. Agents may
use the connector for quotes and small lookups, **never for bar history**; re-anchor after heavy agent use.

## 14. The FMP daily-bar store for studies and bulk jobs (2026-12-01, PR 2b)

Plan: `.claude/fmp_bar_store_implementation_plan.md` (sections 3, 6). Module: `data/eod_bar_store.py`.
Dividend-rescale refetches are shadow-measured for a possible local rescale: §29.

**What reads it.** The paper lab (`scripts/lab_backtest.py`, `lab_sleeve_build.py`, `lab_scheduler.py`),
`scripts/refresh_validations.py`, the harness's SPY overlay (`validation/harness.py`) and the forecast
backfill (`ml/forecast_backfill.py`). The daemon's bars stay in `price_bars` (PR 2c deferred). The paper broker's liquidity lookup (`execution/paper_liquidity.py`, ADV and daily volatility for the participation cap) also reads it, after `price_bars` and before the provider, **offline**: `EodBarStore.read` with `allow_fetch=False` (no request, no job admission, no row written), only for the returns variant while `FMP_BARS_ADJUSTMENT` equals it, only when the store file already exists. It exists because the paper lab trades ~500 names that are mostly not in the daemon's universe, and each fill day re-downloaded their 45-day windows from FMP (2026-12-02: 201 of 975 orders). An AST guard
(`tests/test_fmp_eod_single_store_guard.py`) allows `historical_eod*` / the `historical-price-eod` path only
in `data/fmp_client.py`, `data/eod_bar_store.py`, `scripts/verify_fmp_bars.py` and `data/market_data.py`
(pinned to its three daemon call sites).

**Storage.** `LOCAL_DATA_ROOT/fmp_eod_bars.db` (`db_config.resolve_eod_bar_store_url()`, never the trading
DB; WAL, 5 s busy timeout, 64 MB journal cap, TRUNCATE checkpoint when a job closes) and a lock folder
`fmp_eod_bars.locks/` next to it. `eod_bars (variant, symbol, date, open, high, low, close, volume,
fetched_at)` holds FMP answers only and only final bars (the `historical_store` rule: final once its ET
date has passed, or from 16:30 ET on the day, half days included). A missing volume is NULL, never 0
(`_fmp_bars_payload_to_df(missing_volume=None)`).

**Two dates per (variant, symbol)** (`eod_coverage`): `last_bar`, the newest final bar FMP returned, and
`checked_through`, the latest `end` a complete FMP answer covered. A halted or delisted name is complete
without a bar on `end`; only SPY must end on `end`. Other columns: `covered_from`, `earliest_returned`
(NULL = unknown), `history_exhausted` (the start of a window FMP explicitly answered empty), `ohlc_from`,
`adjustment_epoch` (time of the last full fetch), `last_audit_utc`, `status` (`ok` | `rescale_pending` |
`vendor_truncated`), `source` (`fmp` or `pickle:<file>`).

**Strict pages.** The store's one FMP call is `historical_eod_full_range(..., strict=True, job=<admitted
job>)` (§13): a failed follow-up page, a page with no earlier date or `max_requests` running out raises
`FMPIncompletePages`, and a raised window writes nothing for that symbol (`not_fetched`). An EMPTY follow-up
page is FMP's definite "nothing before this date": the window is returned, and when its earliest bar is later
than the window's start the store sets `history_exhausted` to that start. That is the only thing that sets
it; an import never does. Only a literal `[]` is an empty answer: in strict mode a non-list page (`{}`,
`None`, an error object) or a row with no parseable date raises `FMPUnavailable(kind="unparseable")`, on the
first page and on every follow-up page, a per-symbol failure that leaves the manifest incomplete. An
`FMPIncompletePages` keeps the failed page's own exception (`page_error`): an outage or a local refusal on a
follow-up page stops the job with that cause. `ohlc_from` is recomputed from the stored rows on every write
(the earliest date from which every row through the last bar has full OHLC). A `need_ohlc` window counts OHLC as missing only when a stored row on or after its first day lacks it (`EodBarStore._ohlc_missing`, one probe shared by the fill, the estimator and the manifest), never by comparing `ohlc_from` with a `start` that may be a weekend or holiday (`docs/known_issues/eod_bar_store_ohlc_non_session_start_2026_12.md`). A top-up refreshes the settled
Volume (only) of the overlap dates it repeats, and a manifest records each symbol's last bar on or before
`end`.

**The two overlap rules.** A top-up fetches `[last_bar - 5 sessions, end]` and compares stored bars on
shared dates exactly (`|delta| <= 1e-12 * |x|`, Close and OHLC where stored; a stored date FMP no longer
returns counts as a mismatch). Rule 1: a mismatch on the newest stored bar alone is a late revision and is
upserted (each job logs the count and the largest Close change); with only one stored bar in the overlap
and older bars held it is a full refetch instead, since a rescale would look the same. Rule 2: anything else is a full refetch of that symbol-variant in one transaction (new
`adjustment_epoch`), within the job's 300 MB refetch allowance; past it the symbol goes `rescale_pending`
with nothing appended and goes first next pass. A backward extension checks the seam
`[covered_from, covered_from + 5 sessions]` the same way; `need_ohlc` fills OHLC and Volume on Close-only
rows and requires Close to match. A full refetch whose earliest bar is later than the stored
`covered_from` is `vendor_truncated`: nothing written, an alert (plan D4). Every mismatch is logged with its
pattern (`newest_only`, `scattered`, `every_bar`) in `eod_mismatch_log`; the daily rate is in
`eod_compare_log` (`python -m data.eod_bar_store status`, raw: rule 1 upserts included). A job alerts when
more than 20% (of at least 20 compared) had history revised beyond the newest bar, i.e. a full refetch;
rule 1's newest-bar upserts are expected and left out of that rate (2026-12-13:
`docs/known_issues/eod_mismatch_alert_counts_newest_bar_2026_12.md`).

**Empty answers and today's bar (review fixes).** FMP's definite empty answer for a symbol the store
holds (a delisted name) keeps the stored rows and is a definite "no newer data" answer: the symbol is
complete, never `vendor_truncated`, and an empty audit window is not a mismatch. `vendor_truncated` (FMP now
starts later than the stored history) alerts with its remedy: `python -m data.eod_bar_store
clear-truncated <SYMBOL>` or the lab exclusion list. `checked_through` never claims a bar FMP has not
published: when `end` is today's session and its bar is absent, coverage stops at the previous session
and the next run retries. That wait is skipped for a series that has stopped, meaning more than
`STOPPED_AFTER_SESSIONS` (5) sessions up to `end` have no bar (`stopped_updating`): it is complete, its
stored history is used up to its last bar, and `refresh_validations` names it in a WARNING
(`docs/known_issues/eod_store_stopped_series_fails_todays_runs_2026_12.md`). SPY is still required to end
on `end`. A store error (busy, locked) stops the job with an incomplete manifest.

**The weekly audit.** Once a week per symbol-variant, one random 20-bar window of older history (~2.8 KB)
is compared exactly; a mismatch is a full refetch.

**Jobs and the manifest.** `EodBarStore.run_job()` estimates (rows x 140 B; SPY first, then
`rescale_pending`, then symbols with no work), admits through `data.fmp_usage.admit` (the largest prefix
that fits; no work = no admission), ensures, closes. It stops on the first outage or refusal; the rest is
`not_fetched`. The `Manifest` carries `universe_sha`, each symbol's `last_bar`, `epoch_sha` (a hash of the
adjustment epochs) and `complete`. Studies build nothing from an incomplete manifest; sleeve targets and
universe snapshots record `manifest_sha` and `epoch_sha`, so a later drift push can be traced to a
re-adjustment. Reads (`read`, `read_wide`) are offline and raise only when `checked_through < end` or SPY
has no bar on `end`; a refusal is "unavailable", never a yfinance fallback.

**Seeding.** `python -m data.eod_bar_store import-pickle <path> [--dry-run]` imports the lab's bars
pickles with no network (Close and the as-traded Volume only; `earliest_returned` unknown; a 0 volume
imported as NULL; the end row dropped when the file predates 16:30 ET on it; overlapping pickles compared
exactly, the newer file wins on a mismatch; idempotent; never over FMP rows). It refuses rehearsal and
quarantine caches and `lab_2005_bars.pkl` (its last bar is mid-session).

**Setting.** `EOD_BAR_STORE_ENABLED` (default `true`). `false` is a metered pass-through (each job fetches
its whole window, nothing is stored) and **stops the lab**.

**NYSE sessions only (2026-12-12).** FMP has answered phantom weekend bars (a Sunday 2026-12-06 bar that
copies Monday's, for nine symbols; a Saturday 2025-11-08 bar for BEP). `_parse_payload` drops Saturdays,
Sundays and full-day NYSE closures (`holidays.NYSE`; weekends only if that package is missing) before anything
is stored or compared, and `_stored` / `read_wide` filter the same dates, so rows already in the store are
inert. A union-dated frame (`refresh_validations`) would otherwise get a NaN on those days for every other
symbol. See `docs/known_issues/fmp_eod_phantom_weekend_bars_2026_12.md`.

**The 5-year question (D4).** If FMP serves only five years of EOD history on this plan, full refetches of
older symbols come back short and are marked `vendor_truncated`, and the lab holds. The coordinator's SPY
January 2005 probe decides; the store detects the truncation either way.

## 15. Event data fetched incrementally: news store, stored earnings, dividends TTL (2026-12-01, PR 3)

Once history is stored, only what can change is downloaded. Plan:
`.claude/fmp_pr3_event_data_incremental_implementation_plan.md`; walkthrough:
`.claude/fmp_pr3_event_data_incremental_walkthrough.md`. Measured before (ledger, cold cycle after a restart):
`news/stock` 348 calls / 17.2 MB (~49.5 KB a call), `earnings` 217 / 4.65 MB, `dividends` 121 / 2.84 MB.

**News: one persisted store, shared by both consumers.** `data/fmp_news_store.py` keeps every fetched
`/news/stock` article per symbol (title, url, site, publish time; not the body, which nothing read) in
`LOCAL_DATA_ROOT/fmp_news/news.db` (own SQLite file, WAL, 5 s busy timeout), plus a per-symbol coverage
interval `[covered_from, covered_to]`: every article FMP listed in it at `covered_to` is stored. The news
catalyst signal (`signals/news_catalyst.py::_fetch_company_headlines_window`) and the sentiment ingestion's
`FMPNewsSource.fetch_range` both call `FMPNewsStore.ensure_fresh(symbol, window_start)` and serve from the
store. Per symbol, under an in-process lock:
- coverage reaches the window and ended under 5 minutes ago (the other consumer fetched it this cycle): no
  request. "Complete" then means complete up to `covered_to`, not up to the call's `now`; a caller that needs
  completeness through a later instant (`FMPNewsSource`, `require_through=until`) gets the newest gap instead.
  `NewsCatalystSignal.pre_compute` runs the sentiment ingestion first, so the news catalyst is the one that
  finds the symbol recent;
- coverage reaches the window: the newest gap only, `limit=FMP_NEWS_INCREMENTAL_PAGE_LIMIT` (20) with
  `from` = the US/Eastern date of `covered_to - 1 day`, paging until a short page or a page holding an article
  already stored inside the covered interval while every page so far was newest-first and in order across page
  boundaries. A walk that pages through `FMP_NEWS_MAX_PAGES` without getting there falls through to a full walk;
- otherwise (no coverage, coverage short of the window, or the symbol's safety re-walk is due), a full walk:
  `limit=FMP_NEWS_PAGE_LIMIT` pages from the US/Eastern date (FMP's clock) of the window start until a short page.
`NEWS_HEADLINE_FULL_REFRESH_SECONDS` is now that safety re-walk (default **604800, was 21600**; jittered per
symbol to 0.5-1.0x; 0 = every call is a full walk). The window both consumers share starts at the earlier of
`now - NEWS_LOOKBACK_DAYS` and 00:00 ET of that UTC date, so neither re-walks what the other walked. A call
serves at most `FMP_NEWS_PAGE_LIMIT x FMP_NEWS_MAX_PAGES` articles, the newest (what one full fetch returns).
Articles older than `max(NEWS_LOOKBACK_DAYS, 7)` days plus one day (and never inside the current request's
window) are pruned locally and never re-downloaded; 7 is the fixed window of `engine/agent_sentiment.py` and the
news-catalyst detail endpoint, and `FMPNewsSource` clamps to `NEWS_LOOKBACK_DAYS`, so no caller's window is
pruned. With `NEWS_LOOKBACK_DAYS=0` nothing is pruned. A caller with a deadline waits for another thread's
fetch of the same symbol only until that deadline, then gets the stored rows with no coverage claim.

Honesty: coverage is recorded only for a walk that completed (a short or empty page), or, for a walk that hit
`FMP_NEWS_MAX_PAGES` with every page newest-first and in order, only for the part it walked (`[oldest article
reached, now]`, flagged `capped`, then kept current by the newest gap instead of re-walked every cycle). A walk
cut by an FMP error or the caller's deadline records nothing. `NewsWindow.reached`/`complete_through` say what
is complete in what was served: a stored window that cannot be read is never reported as covered (the call
serves its own walk with a walk-based `reached`, or is unavailable); a write failure still serves the stored
window merged with the walk, but records nothing. A failed fetch with nothing stored is **unavailable** (`available=False`,
`reached=None`): `FMPNewsSource` then reports no coverage, and the news catalyst logs it and reads it as "no
measured headlines" (archive NaN), never as a neutral score. An article whose `publishedDate` does not parse
is not stored. Nothing published after the caller's `now` is served (perturbation test). Known limit: an
article FMP indexes late with a publish time below the newest stored article is not seen by the newest-gap
fetch (it sorts below the stop point); the weekly re-walk picks it up.

**Earnings: read the stored table, refetch only near an event.** The news catalyst's
`fetch_next_earnings_any` reads `earnings_events` first (`HistoricalStore.latest_fetch_earnings_dates`: only
the rows the symbol's latest fetch wrote, so a date FMP moved is not read as still scheduled), while that
fetch is at most `max(FMP_EARNINGS_STALE_HOURS, FMP_EARNINGS_REFRESH_HOURS) + 24` h old; only a symbol the
table does not hold goes to the network (its 6 h in-memory cache kept for that fallback). The pipeline's
earnings feed (`pipeline/production_steps.py::_earnings_refetch_hours`) refetches a symbol every
`FMP_EARNINGS_REFRESH_HOURS` (12 h) while a stored event is within `FMP_EARNINGS_NEAR_EVENT_DAYS` (2) of today
either side, and otherwise every `FMP_EARNINGS_STALE_HOURS` (default **and maximum 48 h**, jittered
0.75-1.0x). The plan proposed 7 days; 48 h is the ceiling because the paper earnings blackout and its
rule-study arm read a row fetched more than 72 h ago as `earnings_date_unavailable`
(`execution/paper_entry_rules.py::EARNINGS_MAX_FETCH_AGE_HOURS`). The interval alone does not cover a weekend
(a Thursday fetch is 80-92 h old by Monday 04:00 ET), so before a closed period longer than 12 h the allowed
age is also bounded by `60 - hours until the next automatic window opens` (72 h minus a 12 h margin), from the
first cycle where a fetch would satisfy it (16:00 ET on a Friday; the daemon must run a cycle between then and
20:00 ET). The next window is the next weekday at 04:00 ET: the daemon's window gate has no holiday calendar,
so it also runs on a holiday Monday. `earnings` was fetched without `limit` here (FMP's row order under
`limit` was unverified); since PR 6 every daemon-side caller sends one (§19).

**Dividends.** `/dividends` in the fundamentals static cache uses `FMP_DIVIDENDS_STATIC_TTL_SECONDS` (default
604800, same -50%..0 jitter); profile and shares-float keep `FUNDAMENTALS_STATIC_TTL_SECONDS`, and 0 there
still turns the whole static cache off (PR 6 removed shares-float from the fundamentals fetch, §19; the
corporate-actions step now asks for only the recent rows it reads, §19). The paper corporate-actions step fetches its own ex-dates once per
ET session and is unchanged.

Expected after deploy (to be measured from the ledger over two warm cycles, not yet measured): news from
~100-160 MB a day to single-digit MB, earnings roughly a tenth, dividends under 1 MB a day.

## 16. Fetch only what changes: no re-downloads of stored bar history (2026-12-01, PR 4)

Plan `.claude/fmp_pr4_bars_no_refetch_implementation_plan.md`, walkthrough
`.claude/fmp_pr4_bars_no_refetch_walkthrough.md`. Operator principle: once history is stored, ask FMP only
for what changed. Measured before this PR, per hourly daemon cycle: `historical-chart/1hour` 30 calls /
0.56 MB and daily EOD 19 calls / 1.28 MB (~68 KB a call: wide windows, not ~1-2 KB top-ups).

| Path | Before | Now |
|------|--------|-----|
| Closed trades' hourly MFE/MAE (`EvaluationEngine._maybe_fetch_intraday_hold_period`, `EXCURSION_INTRADAY_ENABLED`) | trailing 30 days of 1h bars per symbol, every cycle | the hold's bars fetched once (entry..today) and kept per trade (`data/hold_window_bars.py`, `LOCAL_DATA_ROOT/cache/hold_window_bars_1h/`), stored only once the exit's session is final and only from a frame that spans the hold (`frame_covers_hold`: first bar at/before the entry or on an earlier ET date, last bar at/after the exit or on a later one; otherwise daily bars, latched like a failed fetch); an entry older than `FMP_HOURLY_HISTORY_DAYS` (30) with nothing stored uses daily bars and asks nothing; a failed fetch waits for the next ET day |
| Beta (`FMPProvider._compute_beta`) | two ~806-calendar-day EOD windows per fundamentals miss (the stored-bar leg needed history back to the window start, never true at `BARS_BACKFILL_DAYS=400`) | stored dividend-adjusted closes once >= 252 returns are stored (`_BETA_MIN_STORED_OBS`); the network leg only for symbols the store does not hold, still day-cached |
| Readonly `HistoricalStore.get_bars` (API and pilots readers) | the whole lookback on every read once a session elapsed, asked as a BAR count equal to the calendar days (~1.45x too wide) | stored rows + only the top-up window (the write path's request), one per-symbol 55-minute cache (`_READONLY_TAIL_CACHE`) invalidated by a daemon top-up and, when it holds a bar fetched before that day's 16:30 ET final cutoff, at the cutoff; a whole-window fetch (cold symbol, drifted/substituted/non-primary tail) asks `_bar_count_for_calendar_window(lookback)` bars |
| Unstored fallback frames (`_serve_substituted_bars`, `_serve_unstored_fallback`) | the whole window re-requested per affected symbol every 55 minutes | one kept frame per symbol (24 h); a same-vendor top-up that agrees on the common dates is spliced on (the kept frame's bars that were still in progress when it was kept are not compared; the top-up serves them); anything else re-requests the window |
| Forward-test SPY (`execution/forward_test_sleeves.py::_default_fetch`) | ~1,200 bars once per session per process (lost on restart) | `eod_bar_store.daemon_read`: offline read of the bar store, else one forced single-symbol top-up job; the provider only when the store cannot serve 760 bars |
| Dual-momentum VEU/BIL (`allocators/dual_momentum.py::_provider_daily_bars`) | ~432 days per proxy every cycle, uncached | `daemon_read` first; the provider fallback memoised per ET day |
| `scripts/train_meta_labelers.py`, `scripts/train_lgbm.py` | 10 years (meta-labelers) / 504 bars (LGBM) per symbol per run, no admission | one admitted bar store job (`load_frames`), `--force` outside bulk hours, exit 75 on refusal; `train_lgbm` exits 1 when the job stopped part-way (`eod_bar_store.JobStopped`, `job_stop_cause`: an outage, refusal or store error, not an isolated per-symbol failure, which is dropped); `scripts/retrain_models.py` (monthly, 04:00) forces |
| `key-metrics-ttm`, `ratios-ttm` | every fundamentals miss (2.5-5 h) | the static cache (`FUNDAMENTALS_STATIC_TTL_SECONDS`, 3 days since 2026-12-03; was 24 h); a cached `ratios-ttm` carries the quote price it was fetched with (only a finite, positive price is stamped) and its P/E, P/B and dividend yield are rescaled to the fresh quote; it is refetched instead (`data/split_basis.py::check_price_basis`: a move over 25%, a split or stock dividend on the `splits-calendar` between the stamp and today, or, calendar unknown, a fall over 5%: per-share figures may be on the old basis), and if that fails the three and the per-share TTM fields are dropped (never day-old or off by a split factor); the calendar is one `splits-calendar` request (~5 KB) per ET day (also read by the paper-lab ledger's split gate: live per-symbol `/splits` calls were 39 on 2026-12-01, 625 on 12-02, 564 on 12-03, about 230-260 KB/day; expected roughly 150-250 calls/day with the gate, measure with the fmp-usage-measure skill the next day), cached in memory and at `LOCAL_DATA_ROOT/cache/fmp_splits_calendar.json` (`data/split_calendar.py`); an unstamped payload is not cached |
| `dividends` (paper corporate actions) and `dividends-calendar` | the lab ledger's once-per-ET-session per-symbol `/dividends` (live 04:09 ET 2026-12-04 cycle: 565 `dividends` calls / 801 KB for 563 symbols and 563 `splits` calls / 223 KB; the step took 485.58 s of a 1122 s cycle; the split gate's records were first seeded that day, so it had not started to skip) | since 2026-12-04, **lab ledger only**: one `dividends-calendar` request per ET day for `[today-8, today]` (`data/dividend_calendar.py`, `fmp_client.dividends_calendar`; row shape measured through the connector on 2026-12-03: symbol, date, recordDate, paymentDate, declarationDate, adjDividend, dividend, yield, frequency; ~165 rows, ~37 KB for one day, foreign OTC symbols and income ETFs included, so about 1,320 rows / 300 KB for 8 days; row cap 2,500, above it every symbol is checked as before) read only as a negative filter (never booked from a calendar row); per-symbol calls only for first-time names, anchors that moved earlier, full checks older than 7 days, calendar hits, one weekly phase day per symbol and names no other ledger's memo covers. **ESTIMATE, to be measured** (`cycle-profile` and `fmp-usage-measure` skills, first session after deploy is a seeding day with no saving, the second can skip): `dividends` roughly 565 to 170-250 calls/day plus one `dividends-calendar` call (about 37 KB/day of calendar bytes, 8 days of rows once a day); main and sleeves unchanged; `PAPER_CA_DIVIDEND_CALENDAR_ENABLED`, `docs/known_issues/paper_corporate_actions_dividend_calls_2026_12.md`; disk copy `LOCAL_DATA_ROOT/cache/fmp_dividends_calendar.json` |

`daemon_read(name, symbol, start, end)` forces only the bulk-hours rule: the ledger still admits the job
against the budget, and a refusal (for example usage unknown before the first anchor) is latched per
`(name, symbol)` for the ET day, the caller then using its old provider path.

**Ledger attribution.** Each `requests` row now carries nullable `symbol`, `from_date`, `to_date` (the
request's own parameters) and `caller` (`module:function` of the first non-plumbing frame,
`fmp_usage.caller_label`). The columns are added in place on the first connection per process
(`ALTER TABLE ... ADD COLUMN`, safe on the live ledger); older rows read NULL. A ledger error still never
fails a request. Example: `SELECT caller, symbol, from_date, to_date, bytes FROM requests WHERE path LIKE
'historical-price-eod/%' ORDER BY ts DESC LIMIT 50` tells a top-up from a wide pull.

**Round trip (`elapsed_ms`, 2026-12-07).** Each row also carries the request's HTTP round trip in
milliseconds (`REAL`, nullable): `_fmp_get` reads a stopwatch (`fmp_client._perf_counter`, bound at
import) right before `_http_get` and right after it returns or raises, so the figure is send to body
received and excludes the wait at the throttle. Transport errors carry how long they took to fail; each
retry attempt is its own row. When `_http_get` replays a request once because a pooled keep-alive
connection had been closed by the server, the row times the replay only (`_http_local.replay_sent`),
not the dead connection's failure and new handshake, whether the replay returns a response or fails
with a transport error (`fmp_client._request_started`; batch review 26 br003, batch review 27 br002). Anything not finite and non-negative is stored NULL, never 0; rows from
before the column read NULL. Why: two `/quote` requests in flight (#1665) saved ~9 s per pricing pass
instead of ~16 s, and the response timestamps alone could not tell FMP latency from local queueing
(`.claude/fmp_ledger_elapsed_ms_walkthrough.md`). `cycle_usage.py` (the `fmp-usage-measure` skill) prints
p50/p90/max per endpoint.

Findings that were checked and needed no change: `evaluate_portfolio` gets the cycle's store-backed bars
dict in the daemon (and one stored frame in the retrospective composer), so its `fetch_technical_raw`
branch is not taken. `scripts/backfill_edgar_fundamentals.py` read a write-mode store here until 2026-12-28; it now
reads as-traded closes from the bar store (§14) through one admitted job, so a daytime run serves what is stored.
It does not exit 75 on a refusal: EPS, ROE and margins need no price and are still written, and the blank price
ratios are filled by the next run (weekly, Sundays 02:00, inside bulk hours).

## 17. News: one merged stream per batch (2026-12-01, PR 5)

Plan `.claude/fmp_pr5_news_batched_stream_implementation_plan.md`, walkthrough
`.claude/fmp_pr5_news_batched_stream_walkthrough.md`. Operator: "We don't need to look at the same articles
twice." After PR 3 a warm hourly cycle still sent one `/news/stock` call per symbol (about 215), each
re-downloading that symbol's newest articles since the previous ET day (about 520 articles in total for about
10-55 genuinely new ones an hour).

**Verified live 2026-12-01:** `/news/stock?symbols=A,B,C&from=&to=&page=N&limit=L` returns one newest-first
stream across the listed symbols, consistent across pages, each row carrying its `symbol`.

`FMPNewsStore.refresh_batch(symbols, window_start, now=, deadline_exceeded=)` (never raises) is called once per
cycle by the news catalyst (`signals/news_catalyst.py::_prefetch_company_headlines`, same `FMP_NEWS_ENABLED` +
`FMP_API_KEY` gate) before its per-symbol reads, which then find each refreshed symbol recent and send nothing.

- **Eligible (warm):** usable coverage, `covered_to` not within `RECENT_FETCH_SECONDS` and not older than
  `BATCH_MAX_LAG_SECONDS` (6 h, an algorithm constant: a laggard would drag the batch's cursor back). Cold, gap,
  full-walk-due and lagging symbols are skipped and handled by `ensure_fresh` exactly as before.
- **Batches:** sorted by `covered_to` descending, `FMP_NEWS_BATCH_SYMBOLS` (default 20, at most 25; 1 or 0
  disables) per stream. **FMP answers only for the first 25 symbols of `symbols=`** (probed live on the real key
  2026-12-01: 24 or 25 symbols return the last-listed symbol's articles, 26 or 50 silently drop every symbol past
  position 25, no error, fewer rows), so `FMP_NEWS_SYMBOLS_PER_REQUEST_MAX = 25` caps the chunk in code whatever
  the setting says; a larger batch would advance coverage for members FMP never answered for. Each symbol's lock is taken non-blocking (a held one is dropped from the batch) and released in a
  `finally`.
- **Walk:** `symbols=A,B,...`, `from` = the ET date of `min(covered_to) - 1 day`, `limit =
  FMP_NEWS_BATCH_PAGE_LIMIT` (default 20), at most `FMP_NEWS_MAX_PAGES` pages. Complete only when every page is
  newest-first and in order across pages AND a page holds an article already stored for its own symbol with a
  publish time at or before the cursor, or a page is short or empty.
- **Honesty:** coverage advances (to `now`) only for the symbols of a complete, ordered walk, in one transaction
  for the batch; an FMP error, deadline cut, out-of-order stream, non-list body or the page ceiling changes no
  coverage (the downloaded articles are kept) and those symbols take the unchanged per-symbol path, as does a
  stream containing a row for a symbol outside the batch (or with no symbol). Rows published after `now` plus 5
  minutes of clock skew are dropped; the read
  rule still never serves anything after `now`.
- **Page-capped batches:** a symbol whose batch walk hit `FMP_NEWS_MAX_PAGES` is kept out of batching for the
  rest of that ET day (`_BATCH_CAPPED_DAY`, in-process, skip reason `capped_today`) and uses the per-symbol path:
  the capped walk stores rows but no coverage, so batching it again every busy cycle would re-download them.
  Chosen over shrinking the batch because it needs no extra tuning and costs nothing on quiet days.
- **Mislabelled stream rows:** a row labelled with a non-member symbol (or none) makes the walk incomplete; if FMP
  labels a member that way persistently (BRK.B vs BRK-B, an empty symbol) the batch would fail every cycle, so
  all members of that batch go per-symbol for the rest of the ET day (`_BATCH_FOREIGN_DAY`, skip reason
  `foreign_label`, one WARNING naming the label and the batch's first member).
- **Batch errors:** each batch runs in its own try/except (skip reason `batch_error`); a failing batch never stops
  the batches after it.
- **Locks:** a batch holds its members' per-symbol locks across its pages (up to `FMP_NEWS_MAX_PAGES` requests).
  A concurrent `ensure_fresh` on one of them waits for the lock: with a deadline until the deadline, then it serves
  the stored rows with no coverage claim (`lock_timeout`); without a deadline until the batch finishes (it then
  finds the symbol recent). Batches run from the catalyst's `pre_compute`, before its own fan-out.
- **Shared rules:** retention, prune, usable and the transactional write are single helpers
  (`_rules_for`, `_coverage_state`, `_write_many`) used by both paths.
- **Ledger:** a merged request is recorded with `symbol` = first symbol plus the count of the others
  (`AAPL+49`), via `fmp_client._attribution_symbols`; a single `symbols=AAPL` request now records `AAPL` (news
  rows had no symbol before, the `symbols` parameter was not read).
- **Not changed:** `FMPNewsSource` passes `require_through`, so it still asks per symbol when it runs later (it
  is not in the default `SENTIMENT_SOURCES`); the on-demand pilots and agent-sentiment reads are unchanged.

Settings (ship on): `FMP_NEWS_BATCH_SYMBOLS=20` (max 25), `FMP_NEWS_BATCH_PAGE_LIMIT=20`; both GUI-writable. The four PR 3
settings missing from the settings-domain overrides were added with them.

Expected effect: about 215 calls and about 520 re-downloaded articles per warm cycle become about 11 calls (215 symbols / 20)
carrying roughly the new articles plus one page of overlap per batch. Before/after numbers from the ledger:
to be filled in after deploy.

## 18. Insider statistics: what the quarterly aggregate means, and the honesty fixes (2026-12-01)

Plan `.claude/fmp_insider_stats_honesty_implementation_plan.md`, walkthrough
`.claude/fmp_insider_stats_honesty_walkthrough.md`. Source of the findings: the 2026-12-01 insider study
design review (live DB read-only). The feed is `/insider-trading/statistics`, one quarterly row per
`(symbol, year, quarter)` in `insider_stats`, diagnostic-only (never a scored signal).

**What the columns mean.**

| Dashboard column | Meaning | NaN when |
|---|---|---|
| `Insider_Purchases_Q` / `Insider_Sales_Q` | open-market `total_purchases` / `total_sales` **transaction counts** of the latest quarter usable under the lag rule | no usable stored quarter, or the vendor left the count out |
| `Insider_Buy_Sell_Ratio` | FMP's `acquiredDisposedRatio`, a **transaction-count** ratio. Mostly awards, option exercises and tax withholding: it measures the vesting calendar, not buying versus selling. Kept for continuity (header now "Insider Acq/Disp Txn Ratio") | no usable quarter, or `disposed_transactions` is not > 0 |

All three come from the same stored quarter. `COLUMN_SCHEMA` gained the two count columns (108 -> 110);
`database_setup.migrate_daily_signals_schema` adds them to an existing `DailySignals` in place (additive;
the old column and its history are untouched).

**The undefined ratio.** FMP writes `acquiredDisposedRatio = 0.0` when there are no dispositions (5,870 live
rows). That means "undefined"; stored as 0.0 the most bullish quarter read as the most bearish. The ratio is
now NaN/NULL unless `disposed_transactions > 0`, at parse, at write and at read (so already-stored 0.0 rows
read back as NaN without a rewrite). The old fallback divided share totals, a different unit from the
vendor's transaction ratio; it is gone (an absent vendor ratio is recomputed from the transaction counts).

**`HistoricalStore.get_insider_stats(symbol, *, limit, real_only=True, min_lag_days=None, as_of=None)`.**
Default `real_only` returns real rows only: `source = 'fmp'`, quarter 1-4, year >= 1990, quarter end not after
today. The year-0 `fmp-no-data` sentinels, year-0/year-24 junk and the 2027-2031 rows are excluded, so
`limit=1` is the newest real quarter. `min_lag_days` is the optional lag filter (the pipeline passes
`FMP_INSIDER_MIN_LAG_DAYS`); `limit` applies after it. `real_only=False` is the raw archive read. Behavior
change for any caller: sentinel/junk/future rows no longer come back by default, and a quarter that has not
ended yet is not returned (the old reader returned the still-accruing quarter). "Future" therefore has two
meanings: the READ returns completed quarters only, while the junk rule (upsert and prune) rejects only
quarters that START after today, so a real in-progress quarter is stored and kept, just not read until it ends.

**Budget.** `FMP_MAX_SECONDS_PER_CYCLE` bounds the network fetch loop only. Every symbol is then read from
the store, so a symbol the budget did not reach keeps its stored value instead of NaN.

**Settings of 0.** `FMP_INSIDER_MIN_LAG_DAYS = 0` (the settings editor allows 0) was silently turned into 45
by `int(x or 45)`; only None or an invalid value falls back now. `FMP_INSIDER_REFRESH_DAYS` is floored
at 1 day instead (0 would refetch every tracked symbol, about 555 requests, every cycle); None or an invalid
value gives the 7-day default.

**`cik`.** Stored in a nullable `insider_stats.cik` (added in place on first connect), so a reused ticker's
history can be told apart. A refetch that omits it keeps the stored one.

**Version history.** `insider_stats_versions` (not in `COLUMN_SCHEMA`) is append-only: a row, with our UTC
`observed_at`, whenever a fetched row is new (`new`) or differs from the stored one (`restated`); a stored
row that predates the table is captured once as `baseline` (observed at its original `fetched_at`) the first
time it is restated. The ratio is derived from the counts and is not compared (legacy rows hold
a vendor 0.0 or a share-based ratio), and a `cik` filling in from NULL is not a restatement. Restatement rate:

```sql
SELECT COUNT(DISTINCT symbol || year || quarter) FILTER (WHERE change_kind = 'restated') * 1.0
     / COUNT(DISTINCT symbol || year || quarter) FROM insider_stats_versions;
```

**One-time cleanup (operator-run; the PR never writes to the live DB).**

```bash
python -m data.historical_store prune-insider-junk            # dry run (default): report only
python -m data.historical_store prune-insider-junk --apply    # delete; idempotent
```

It removes non-sentinel rows with year < 1990, quarter outside 1-4 or a quarter that starts after today (an in-progress quarter is kept), and NULLs
the stored ratio where `disposed_transactions = 0`. It never deletes the `(symbol, 0, 0, 'fmp-no-data')`
sentinels `mark_insider_fetched` writes: the cadence gate reads them (a fresh sentinel stops a symbol with no
insider data being re-fetched every cycle). If a deleted junk row held a symbol's freshest `fetched_at`, the
symbol's sentinel is re-stamped with it so the cadence is unchanged. `insider_stats_versions` is never
touched. `upsert_insider_stats` refuses the same junk (debug-logged count, no version rows), so the cleanup is
durable. The dry run opens the DB normally, so it also creates the version table and the `cik` column if
missing (the daemon does the same on its next start). If the `cik` migration fails (for example a busy
database on first connect) the schema is not memoised and the next construction retries.

Known limits left as they were: quarters are keyed by transaction date, not filing date; the table holds
today's tracked universe (survivorship); no lag below 45 days is calibrated. Not changed: fetch cadence,
scoring, sizing, exits.

## 19. Analyst grade counts kept, one earnings download per symbol, dividends trimmed (2026-12-01, PR 6)

Plan `.claude/fmp_pr6_analyst_counts_and_trim_implementation_plan.md`, walkthrough
`.claude/fmp_pr6_analyst_counts_and_trim_walkthrough.md`. Operator principle: once history is stored,
download only what changed; never download the same data twice; remove downloads nothing uses. This PR is
about call counts and honesty more than bytes (estimates below are labelled; none is a measured saving).

**Verified live 2026-12-01 (AAPL):** `earnings?symbol=AAPL&limit=12` returns exactly 12 rows, newest first (the
first row is the next scheduled date, 2027-02-04, then reported quarters); `dividends?symbol=AAPL&limit=8`
returns exactly 8 rows, newest first. So FMP honours `limit` on both and the order is descending.

**Ledger correction to the planning numbers.** The usage ledger held about 4 hours (2026-12-01 12:38 to 16:33
UTC, five daemon restarts), not a week: earnings 484 calls / 9.63 MB and dividends 265 / 5.67 MB are that
window. After the 16:08 restart the earnings feed made 40 calls for 20 symbols, exactly 2 each, seconds apart.

| Part | Before | Now |
|------|--------|-----|
| A. Analyst grade counts | `fetch_analyst_snapshot` read the five `/grades-consensus` counts, derived `grade_score` and discarded them; the `analyst_revisions` CLI downloaded the same two payloads again | `analyst_history` keeps `grade_strong_buy/buy/hold/sell/strong_sell` and `grade_consensus` (nullable columns, additive in-place migration, no extra request, same 24 h gate). `analyst_revisions snapshot` skips a symbol the daemon stored today (`skipped_daemon_recent`; `--force` is the explicit override) and `report` merges the daemon's rows with its own store |
| B. Earnings | news-catalyst network fallback and `_apply_fmp_earnings` each fetched a symbol with no stored rows, same cycle; every call returned the full history (about 21 KB, 89% older than anything read) | one memoised payload per `(symbol, limit)` for 600 s with a per-key lock (failures never memoised); every daemon caller sends `limit=FMP_EARNINGS_FETCH_LIMIT` (default 12); `catalyst_calendar` uses the same memoised read |
| C. Dividends | corporate actions fetched the full ~95-row history per held symbol per ET session to read 1 to 3 rows; `catalyst_calendar` likewise | corporate actions request `max(6, ceil(days_held/25) + 4)` rows, accept the page only when it covers the window, widen once, then ask for the full history; `FetchMemo` keeps the widest payload; `catalyst_calendar` asks for 8 (widened by one row per 25 days of window). The fundamentals static cache keeps the FULL history (dividend growth needs about 6.5 years) |
| D. Inventory | economic calendar cached 1 h (one ~95 KB request per hourly cycle); `shares-float` fetched per fundamentals miss | economic calendar cached 12 h (the key carries today's date); `shares-float` no longer fetched by `get_fundamentals` |

**Analyst counts follow the forward-archive rule.** Counts are stamped with OUR observation date and wall
clock (`fetched_at`), never backdated, never inferred from `grade_score`; a row written before the columns
existed keeps NULL counts. `get_analyst_snapshot` is unchanged (the dashboard read never depends on the
migration); `get_analyst_grade_history` returns `[]` when the columns are absent. Nothing in `signals/` or
`dto_models.py` may read the archive; `tests/test_fmp_pr6_analyst_grade_counts.py` pins it by source scan.
Report adapter: a daemon row is an observation at its `fetched_at`; its grades leg is `ok` only with all five
counts, else `unavailable` (`daemon_row_predates_grade_columns` or `daemon_row_leg_missing`); a
`fmp-no-data` row is `empty`; on the same UTC date the revision store's row wins. `analyst_history` has no
per-leg status and no sub-day history; the revision store stays the richer record.

**Earnings details.** `FMP_EARNINGS_FETCH_LIMIT` (0 to 500, 0 = full history) is 12 = the next two scheduled
dates plus about ten reported quarters. The archive is not trimmed (`INSERT OR REPLACE` touches only returned
rows). The research scripts (`lab_backtest`, `backfill_news_history`) fetch the full history. Everything the
paper earnings blackout, `Days_To_Earnings`, the trailing surprise and the news catalyst read sits in the
newest 12 rows (`tests/test_fmp_pr6_earnings_dedupe_limit.py::TestConsumerEquivalence`).

**Order guard (safety net).** With `limit` sent and a full page back, an oldest-first payload would drop the
"next date" the blackout reads as "checked, none listed". `data/fmp_recent_rows.py::newest_first` checks it;
an ascending page logs a WARNING and is refetched once without `limit` (earnings, dividends, catalyst
calendar). Not a latch: if FMP ever served ascending pages the cost would be one extra call per fetch, loudly;
set `FMP_EARNINGS_FETCH_LIMIT=0` / `FMP_DIVIDENDS_RECENT_LIMIT_ENABLED=false` to stop sending `limit`.

**Dividends details.** `FMP_DIVIDENDS_RECENT_LIMIT_ENABLED` (default on) gates the trim for corporate
actions and the catalyst calendar. A page "covers the window" when it is short (FMP returned all it has) or
newest-first with its oldest ex-date at or before the position's anchor (older rows are ignored by the loop).
Exactly-once booking is untouched: the applied markers, the anchor filter and the per-session check markers
run on whatever rows arrive. Plain one-argument test fetchers keep working (`supports_limit` marks the
limit-aware ones).

**Failure handling.** A daemon analyst row skips the CLI only when it carries its grades leg (all five counts, or
`grade_score`); a row whose `/grades-consensus` leg failed is refetched. If the grade columns are missing when
`upsert_analyst_snapshot` runs (a locked migration at start-up), the migration is retried at most every 300 s and the
drop of the counts is logged once. If a `limit=` dividends request fails, corporate actions fall back to one
full-history request before reporting the failure; only a failed full-history fetch is memoised.

**`shares-float` removal evidence.** Its only product was `sharesOutstanding` (`data/fmp_fundamentals.py`).
Readers on the FMP path: none. `processing_engine.py` reads `info['sharesOutstanding']` only inside the
`inst_change is None` short-interest proxy, which also needs `sharesShort` and `sharesShortPriorMonth`; no
provider maps either (`data/fmp_fundamentals.py` and `data/yahoo_fundamentals.py` do not), so that proxy never
computes. `data/market_data.py:731/735` read yfinance's own value. No webapp, report, or `config.COLUMN_SCHEMA`
reader. The key stays in the fundamentals dict as NaN (and `/fundamentals` passes the dict through).
`fmp_client.shares_float` stays for `data/fundamentals_crosscheck.py` and `scripts/refresh_validations.py`.
Left in place: the dead proxy branch in `processing_engine.py` (pinned by `tests/test_processing_engine.py` and
`tests/test_fundamentals_display_honesty.py`); a candidate for a later cleanup.

**Defaults changed.** `FMP_EARNINGS_FETCH_LIMIT` new, 12 (was: full history on every call);
`FMP_DIVIDENDS_RECENT_LIMIT_ENABLED` new, True (corporate actions and catalyst calendar send `limit`, the static
cache does not); earnings fetch memo 600 s (constant); economic-calendar cache 3600 s to 43200 s;
`analyst_revisions snapshot` skips symbols the daemon stored today; `shares-float` no longer fetched by
`get_fundamentals`.

**Expected effect (estimates, not measurements):** earnings about 3.3 MB/day to about 0.4 MB/day and no
duplicate first-cycle pulls (measured: 40 calls for 20 new symbols today, now 20); corporate-action dividends
about 0.55 MB per trading day; economic calendar about 1.3 MB/day (16 calls to 2); shares-float about 121
calls and 30 KB/day; analyst: no new downloads, the CLI stops adding 2 per symbol. Total about 4.8 MB/day, about
0.4% of the 40 GB window. Verify after two warm days of ledger: `SELECT caller, symbol, count(*) FROM requests
WHERE path='earnings' GROUP BY 1,2`.

**Flagged, not changed.** `profile` is fetched by both `fmp_client.profile` (static cache, 24 h) and
`company_profile` (`execution/paper_liquidity.py`, per ET day, own cache): possible double pull of about 2.4 KB
a call, not confirmed by the ledger (callers are NULL on most rows). `exchange-market-hours` (about 200 bytes)
is polled by several processes with separate 60 s caches; the documented replacement is `holidays-by-exchange`.
Largest remaining byte sinks: `news/stock` and `historical-price-eod/dividend-adjusted`.

## 20. News: the batch refresh runs before the first per-symbol reader (2026-12-01, PR 7)

Plan `.claude/fmp_pr7_news_batch_first_implementation_plan.md`, walkthrough
`.claude/fmp_pr7_news_batch_first_walkthrough.md`.

**Evidence (live 13:08 ET cycle, byte ledger + `investyo.log`):** `news/stock` made 108 requests (330 KB): 7 batched
(`ET+19`-style ledger symbols) and 101 single-symbol, the singles between 13:14:43 and 13:15:4x, the batch at
13:15:46 with `skipped {'recent': 101}`.

**Cause.** `NewsCatalystSignal.pre_compute` (`signals/news_catalyst.py`) called `_run_multi_source_ingestion`
first. With `fmp_news` in `SENTIMENT_SOURCES`, that runs `CompositeSentimentSource.fetch_and_archive` per symbol ->
`FMPNewsSource.fetch_range` (`data/sentiment_sources.py`, `ensure_fresh`), one `/news/stock` request per warm symbol
that moved its coverage to "now". The batch prefetch inside `_score_via_provider` ran afterwards and found those
symbols "recent" (`RECENT_FETCH_SECONDS` = 300) and skipped them.

**Fix.** `pre_compute` now calls `_prefetch_company_headlines` once (via `NewsCatalystSignal._prefetch_for_cycle`)
before the ingestion, with the same window the headline reader uses (`NEWS_LOOKBACK_DAYS`). `_score_via_provider` still
runs its own prefetch afterwards: it sends no request while every symbol is recent, and re-batches them when a slow
ingestion outlasted `RECENT_FETCH_SECONDS` (batch review 14, br001/br002: an earlier `_headlines_prefetched` flag
suppressed that pass, and was set even when the early prefetch had failed and been swallowed; it was removed).
Live 2026-12-01 14:15 ET (br010): the sentiment ingestion's `FMPNewsSource` still fetched 77 symbols one by one a minute after
the batch, because it required coverage through `until`; it now accepts coverage within `RECENT_FETCH_SECONDS` of `until`
and the composite persists the time actually covered (`SentimentSource.covered_through`), so the next ingestion re-asks from there.
Gates are unchanged (`FMP_NEWS_ENABLED`, `FMP_API_KEY`, `FMP_NEWS_BATCH_SYMBOLS <= 1` no-op); the prefetch never
raises, and a failed batch changes no coverage, so the per-symbol path still runs. Which articles are scored and
the sentiment logic are untouched; only when the shared store is refreshed changed. No cycle deadline is passed
(neither did the PR 5 call); the batch is bounded by `FMP_NEWS_MAX_PAGES`.

**Expected requests per warm cycle.** About `ceil(warm symbols / 25)` batched requests (4 for about 100
symbols; FMP answers only the first 25 listed), plus per-symbol requests only for cold, gap, lagging or
full-walk-due symbols. Not yet measured live: re-run `fmp-usage-measure` on the first warm cycle after deploy and
compare with the 108 requests above.

## 21. Quote: one request seam per symbol, and the TTM store across a restart (2026-12-01, PR 8)

Plan `.claude/fmp_pr8_quote_once_ttm_cache_implementation_plan.md`, walkthrough
`.claude/fmp_pr8_quote_once_ttm_cache_walkthrough.md`.

**Evidence (byte ledger, 2026-12-01, hourly cycles over ~240 symbols):** `quote` made about 280-350 calls an hour
(`engine.advisory:evaluate` ~143, `pilots.price_provider:_fetch_latest_prices` ~97, `data_engine:_fetch_one` ~44), and
about 45 symbols were quoted 2-5 times in the same hour. `ratios-ttm` and `key-metrics-ttm` went from 31 calls (warm) to
96 each in the first cycle after a daemon restart.

**Callers of `/quote` and which ones duplicate.**

| Caller | Where | Why it asks | Duplicate of |
|---|---|---|---|
| Advisory overlay (`~143`/h) | `engine/advisory.py:1050` `market.get_latest_quote` -> `CompositeProvider` (30 s cache) -> `FMPProvider.get_latest_quote` | the live price the queue is sized on, once per symbol per cycle | none by design; its price must be fresh |
| Position marks and Pilots API (`~97`/h) | `pilots/price_provider.py:168` `get_provider().get_quotes_batch` -> composite cache -> `FMPProvider._quotes_one_by_one` (`/batch-quote` is in `fmp_client.NOT_IN_PLAN_PATHS`, measured 98% refused) | marks open paper positions for the account, the webapp and the sleeves, several times an hour | the advisory quote of the same held symbol, minutes apart (different time, legitimate); and the retry below |
| Fundamentals refresh (`~44`/h) | `data_engine.py:1029` `provider.get_fundamentals` -> `FMPProvider.get_fundamentals`, which called `fmp_client.quote` itself | stamps `ratios-ttm` with the price it was paired with and refreshes a cached profile's marketCap; runs when the composite's 3-6 h fundamentals cache expires | **yes**: it neither read nor filled the composite's 30 s quote cache, so a symbol marked or quoted seconds earlier was asked again |
| Batch fallback retry | `CompositeProvider.get_quotes_batch` `still_missing` loop | a symbol FMP's one-by-one pass did not return | **yes**: for a symbol FMP had just *answered* with no usable price, the loop asked FMP `/quote` a second time and got the same answer |
| Concurrent callers | advisory worker threads + Pilots API thread + data workers | the composite cache has no in-flight sharing | **yes**: two threads missing the cache for one symbol each sent a request |
| Paper fills | `execution/fmp_paper_broker.py:651` and `:1417` | the price an order fills at, under `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` | not changed, see "Not changed" |

**Fix (`data/market_data.py`).**
- `FMPProvider._quote_payload(symbol, reuse_seconds)` is now the only `/quote` call in the provider. Concurrent callers for
  one symbol share one request (a failure is shared too, a joiner waits at most 30 s), and a *usable* answer (finite price
  > 0 in the first row) is kept for a short window.
- `get_fundamentals` reads that window with `reuse_seconds = MARKET_DATA_QUOTE_TTL_SECONDS` (30 s, the age the composite
  cache already tolerates), so a quote fetched by anyone in the last 30 s is not fetched again. `get_latest_quote` passes 0:
  the composite caches its result for 30 s, and reading an older row under that would age a quote past the limit; it only
  joins a request already in flight.
- `FMPQuoteUnusable` (a `MarketDataError`) marks "FMP answered, no usable price"; `FMPProvider.take_unusable_quotes()`
  hands those symbols to `CompositeProvider.get_quotes_batch`, whose fallback skips FMP for them and goes to yfinance
  directly. A failed request (timeout, HTTP error) keeps the old retry.
- A missing, empty or failed answer is never stored or served in place of a quote (CONSTRAINT #4); consumer freshness
  rules are unchanged (paper marks keep the frozen-quote cutoff, advisory sees a quote at most as old as before).

**Not changed, and why.**
- `/batch-quote` and a comma-separated `/quote`: `batch-quote` is refused on this plan (measured), so the per-symbol loop
  stays; whether `/quote?symbol=A,B` is served was not tested (no network from this change).
- Paper fills (`fmp_paper_broker.py:651`, `:1417`) fetch a fresh quote per order on purpose; reusing a cached one would
  change fill prices. Position marks (`price_provider`) and the advisory quote of the same symbol are minutes apart in a
  cycle; serving the earlier one to the later consumer would make its price older, which is not "same or fresher".
  Extending the 30 s window for marks only (the frozen-quote cutoff is `PAPER_FILL_MAX_QUOTE_AGE_SECONDS`, 900 s) would
  cut the repeated marks of held symbols but changes paper equity marks to older prices: an operator decision.
- The Pilots API price provider serves the webapp between cycles; its cadence is the webapp's polling plus the 30 s cache,
  and needs a fresh mark for open positions. It was not changed.

**TTM across a restart.** The cache is not in-process only. `FMPProvider._static_payload` reads memory, then the on-disk
static store (`LOCAL_DATA_ROOT/cache/fundamentals/static/<SYM>__<endpoint>.json`, written atomically on every cacheable
fetch, `saved_at` kept), and applies the same jittered TTL (`FUNDAMENTALS_STATIC_TTL_SECONDS`, 3 days since 2026-12-03 (was 24 h), x 0.5-1.0) to both. Nothing
in the daemon clears it (`clear_fundamentals_cache` has no production caller). `tests/test_fmp_pr4_ttm_static_cache.py`
already proved a new provider reads one symbol from disk; PR 8 adds the many-symbol restart simulation (zero TTM
requests inside the TTL, and only entries past their own jittered TTL refetched). So no code change was needed or made:
the extra 65 calls of the 96 are not explained by a lost cache. Candidate causes, to confirm with `fmp-usage-measure` on
the next restart (ledger not available to this change): (1) the restart followed a long enough downtime that 12-24 h
jittered TTLs had expired for ~40% of symbols (entries expire during downtime whether or not the process is up);
(2) the restart was the deploy of PR 4 itself, whose store was empty; (3) symbols whose TTM payload is empty are never
cached (`_static_payload_is_cacheable` -> `bool(payload)`), so each composite miss refetches them: constant, not
restart-specific. Disk entries from before PR 4 do not exist, so a first restart after deploy is cold by construction.

**Expected requests per warm cycle.** `quote`: removed are the fundamentals quotes that fall inside another fetch's 30 s
window, joiners of an in-flight request, and the second FMP `/quote` for a symbol that answered unusably; the advisory
and mark quotes of different times remain (about 143 + the marks). A measured figure needs the ledger: not yet measured
live. TTM after a restart: 0 inside the TTL, then only the entries past their own jittered TTL (the warm rate, 31 an hour
in the 12-01 ledger), not a function of the restart.

## 22. Daily bars: today's in-progress bar is refetched at most every 3 hours (2026-12-01)

Plan `.claude/fmp_spread_refresh_implementation_plan.md`, walkthrough `.claude/fmp_spread_refresh_walkthrough.md`.

**Evidence (Mac daemon log, 2026-12-01, hourly cycles over ~235 symbols):** about 239 `historical-price-eod` calls
(~486 KB) per cycle, nearly all of them `HistoricalStore` "refreshing in-progress bar <today> for <SYM> (stored before the
16:30 ET final cutoff)": `_PARTIAL_BAR_REFRESH_BARS` bars refetched for every symbol every cycle. FMP has no
multi-symbol bar endpoint on this plan (a comma `/quote` returned `[]`, `batch-quote` 402), so the lever is asking less often.

**Rule (`data/historical_store.py::_last_bar_needs_refresh`, `settings.BARS_INTRADAY_REFRESH_MINUTES`, default 180).** The
last stored bar is still refreshed when it was stored in progress (`_bar_was_final` false), unless it was stored less than
the window ago AND the ET clock is still before that bar date's final cutoff, in which case the DB is served exactly as the
no-session-elapsed branch already does. The stored time is the `price_bars.fetched_at` of that row (rewritten by every
refresh), so the window restarts from each refresh and survives a restart.

| Case | Behaviour |
|---|---|
| First bar of the day / any session elapsed since the last bar | incremental top-up, unchanged |
| In-progress bar stored < 180 min ago, before 16:30 ET | served from the DB, no request |
| In-progress bar stored >= 180 min ago | refreshed (one 7-bar request), window restarts |
| 16:30 ET or later (or a later date) and the bar was stored before the cutoff | refreshed once whatever its age, then final |
| Drift checks, deep scale check, partial-bar marker (`_mark_if_partial`) | unchanged |
| Readonly store | unchanged (never refreshes) |
| `BARS_INTRADAY_REFRESH_MINUTES=0` | refresh on every call (the old behaviour) |
| `fetched_at` unreadable or in the future | refresh (doubt means refresh) |

**Cost.** A symbol's intraday refreshes drop from one per hourly cycle (about 7 between the 09:30 open and 16:30) to about 3, plus the post-close one.
Consumers of today's bar see a close up to 3 hours old intraday (it was up to 1 hour); the final bar after 16:30 ET is
unchanged. Tests: `tests/test_spread_refresh_intraday_bar_refresh.py`.

## 23. Advisory live quotes only for symbols we might trade (2026-12-01)

The advisory step called `/quote` for every universe symbol each cycle (about 146 of ~300 `/quote` calls per hourly
cycle on a ~235-symbol universe; FMP has no multi-symbol quote on this plan). With
`ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY` (default on) it quotes only held symbols, symbols the pipeline marks
buy-side this cycle, symbols the advisory rated buy-side last cycle and symbols in `execution_queue.json`.
(Sell-side labels such as RISK REDUCE count only through "held": on the first warm cycle, 2026-12-01 19:08 ET,
109 of the 129 RISK REDUCE names were unheld and still got a live quote, so the set covered 213 of 235 symbols.) Every
other symbol is priced from the newest stored bar close and labelled `price_source="bar_close"` with the bar's date.

| Case | Behaviour |
|---|---|
| Symbol in the live set | live quote, `price_source="live_quote"` (unchanged) |
| Symbol outside the set, stored close usable | no `/quote`, `price_source="bar_close"` |
| Outside the set, no usable close (missing, NaN, <= 0) | live quote after all |
| Any set input unreadable (no snapshot, bad Agentic file, missing/stale/corrupt last-cycle or queue file) | one WARNING, live quote for everyone |
| Live quote fails, bar close used | `price_source="bar_close"`, PARTIAL (`quote_unavailable`) as before |
| `ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY=false` | every symbol quoted, as before |

**Staleness.** Intraday the stored close can be up to `BARS_INTRADAY_REFRESH_MINUTES` old (section 16), so a
`bar_close` price is the last stored bar, not the market now. Scores do not depend on the label; an advisory-only
candidate (a BUY/SELL from a bar-priced symbol) enters the last-cycle set and is quoted live from the next cycle.
The Robinhood trader prices from a live Robinhood quote, so the queue carries `context.price_source` only as
information. Not changed: `data_engine:_fetch_one` fundamentals quotes, `pilots.price_provider` position marks.
Tests: `tests/test_advisory_quotes_candidates_only.py`.


## 24. Connection reuse: one keep-alive Session per thread (2026-12-04)

`_fmp_get` used a bare `requests.get`, which builds a throwaway Session, so every FMP request opened a new TCP + TLS
connection. Live profile of one `PaperAccountStore(readonly=True).get_account()` (2026-12-04): 92 serial `/quote`
calls took 25.6 s, about 0.10 s of each in `_fmp_throttle` sleep, about 0.10 s in connect/TLS (`_validate_conn` 9.2 s
total, `ssl_wrap_socket` 6.3 s) and the rest the request. A cycle makes about 520 FMP calls.

`data/fmp_client.py::_http_get(url, params, timeout)` now sends them over a `requests.Session` kept in a
`threading.local` (created lazily per thread, never shared: `data_engine` calls `_fmp_get` from an 8-thread pool and a
Session is not guaranteed thread-safe). Its `HTTPAdapter` has `pool_connections=1, pool_maxsize=2, max_retries=0`, so
`_fmp_get`'s own loop stays the one retry policy. Throttle, byte-ledger metering, plan latch, key redaction, `Retry-After`
cap and status handling are unchanged, and the result is the same `requests.Response`.

- **Stale keep-alive.** `_fmp_get` does not retry transport errors (a retried timeout just times out again). A pooled
  connection the server closed while idle fails on first reuse, so `_http_get` alone drops the Session and replays the
  request once on a fresh one, only when that Session had already served a request and the error is a
  `ConnectionError` that is not a connect/read timeout. One ledger row per replay-free call: the replay is invisible to
  `_fmp_get`, so metering and the breaker see one request.
- **Test compatibility.** About 260 tests patch `fmp_client.requests.get`. `_http_get` takes the session path only while
  `requests.get` is still `_ORIGINAL_REQUESTS_GET` (captured at import); a patched `requests.get` is called exactly as before.
- **Offline guard.** The root guard patches `HTTPAdapter.send`, so a Session to a non-loopback host is refused in tests.
- **ESTIMATE, to be measured** (`cycle-profile` skill after deploy): about 0.1 s saved per FMP call, up to ~50 s of a
  ~520-call cycle (less where calls run in parallel threads, which each pay one handshake). No call count or byte change.

Tests: `tests/test_fmp_client_keepalive_session.py`.

**Measured (2026-12-04, 11:09 ET cycle vs 09:09).** The post phase made the same 92 serial `/quote` calls (one per open
paper position, `pilots.price_provider` -> `FMPProvider._quotes_one_by_one`) in 38.9 s against 40.1 s: about 13 ms saved
per call, not 0.1 s. The handshake was not the cost; each call is ~0.42 s of request time plus the shared
`FMP_MIN_REQUEST_INTERVAL_SECONDS` (0.25 s) spacing. The estimate above stands corrected.

## 25. Position marks: a joiner waits for a serial quote batch instead of re-quoting it (2026-12-04)

**Evidence (byte ledger, 2026-12-04).** At 11:03-11:04 ET, outside any cycle, the daemon's Pilots API priced the same 92
open paper positions twice: 184 `/quote` calls from `pilots.price_provider:_fetch_latest_prices`, each symbol fetched
twice ~31 s apart (AAPL 11:03:12 and 11:03:43). Two requests (the pilots retrospective) asked for the same symbol set at
once. `_InFlightPrices` made the second one join the first, but a joiner waited at most a flat 30 s, and a 92-symbol batch
takes ~39 s on this plan (`/batch-quote` is refused, so it is one serial `/quote` per symbol). At 30 s the joiner gave
up and fetched every symbol again; the composite quote cache could not help because the batch fills it only when the
whole batch returns.

**Fix (`pilots/price_provider.py::_in_flight_wait_seconds`).** A joiner waits 30 s plus 0.5 s per symbol (the measured
~0.42 s per serial quote with headroom), capped at 180 s: 76 s for 92 positions. Past that it still fetches on its own,
as before, so a stuck leader cannot hold a caller longer than the cap. Prices are unchanged: a joiner gets the leader's
just-fetched marks, under the same frozen-quote cutoff. Defaults changed: none (no setting).

Tests: `tests/test_price_provider.py::test_a_joiner_waits_long_enough_for_a_serial_quote_batch`,
`::test_in_flight_wait_has_a_floor_and_a_cap` (both fail on the old flat wait).

## 26. Per-symbol quote pass: two requests in flight through the shared throttle (2026-12-04)

**Why.** This plan refuses `/batch-quote`, so `FMPProvider._quotes_one_by_one` asks for each symbol's `/quote` in turn.
Each request takes ~0.42 s round trip while the shared throttle (`FMP_MIN_REQUEST_INTERVAL_SECONDS`, 0.25 s) only
spaces *issuance*, so with one request at a time the throttle sat idle ~40% of the pass: 92 open paper positions took
~39 s of the cycle's post phase (§24 measurement).

**Change (`data/market_data.py`, operator-approved 2026-12-04).** The pass keeps `_QUOTE_PASS_WORKERS` = 2 requests in
flight. Every request still goes through the one shared throttle (process-wide and cross-process), so the request
*rate* is unchanged and FMP sees the same requests, symbols and bytes: nothing is fetched twice and nothing extra is
fetched. Only the wait between round trips shrinks (expected ~0.25 s per symbol, ~23 s for 92). A pass of one symbol
runs on the calling thread. Per-symbol dead-lettering, the unusable-answer set the composite reads
(`take_unusable_quotes`, set on the calling thread) and the per-symbol request sharing (`_quote_flights`) are unchanged.

**Ledger attribution (`data/fmp_usage.py::attributed_to`).** A request made on a pool thread has only plumbing on its
stack, so the byte ledger used to label it `concurrent.futures.thread:run`. The pass now records the caller once on the
calling thread and its workers' requests carry that label (e.g. `pilots.price_provider:_fetch_latest_prices`). The
override applies only when the stack names no real caller; an honest label found on the stack always wins.

Defaults changed: none (a module constant, no setting). Tests:
`tests/test_fmp_pr8_quote_once_ttm_cache.py::test_quote_pass_keeps_two_requests_in_flight_and_every_answer` (peak 1 on
the old serial pass), `::test_quote_pass_of_one_symbol_runs_on_the_calling_thread`,
`tests/test_fmp_pr4_ledger_attribution.py::TestAttributedTo` (4 tests, all fail without the override).

**Batch review 23 (2026-12-04).** Two follow-ups to this section
(`docs/known_issues/batch_review_23_fixes_2026_12.md`):
- **br007:** a pool that cannot start a thread now prices the pass serially instead of losing it.
- **br008:** inside a `CompositeProvider` batch, the pass looks each symbol up in the composite quote cache just before
  its request and stores each quote as it arrives. So a second batch over an overlapping symbol set (two screens
  pricing positions at once) reuses what the first already fetched instead of asking FMP again. Freshness is unchanged,
  since it is the same cache with the same TTL, and a served quote is never re-stored (that would restart its TTL).

## 27. Quote reuse inside a cycle, and for the fundamentals refresh (2026-12-04)

**Why.** The live FMP ledger for the 13:09 ET cycle on 2026-12-04 showed 217 `/quote` calls in the hour (~97 KB): the
data engine's fundamentals refresh (52, at :09), paper position marking through `pilots.price_provider` (92, at :14),
the advisory step's live quotes (56, at :16) and an unlabeled pool (17, at :17). 39 symbols were fetched twice, almost
all **5–7 minutes apart**. The composite quote cache holds a quote for only `MARKET_DATA_QUOTE_TTL_SECONDS` (30 s), so
filling it from the data engine (the first idea) would have saved nothing.

**Change (`data/market_data.py`, `pipeline/runner.py`, `pipeline/production_steps.py`; operator-approved 2026-12-04).**
- **Fundamentals reuse window** `FUNDAMENTALS_QUOTE_REUSE_SECONDS` (default 3900 s, never below the cache TTL): the
  fundamentals refresh may reuse any caller's usable `/quote` answer from `FMPProvider._quote_memo` up to 65 minutes
  old, in practice last cycle's marking or advisory quote. That quote only stamps price ratios (P/E, P/B, dividend
  yield) and refreshes a cached market cap. Measured: 45 of the 13:09 refresh's 52 symbols had another caller's answer
  inside that window.
- **Cycle reuse window** `CYCLE_QUOTE_REUSE_SECONDS` (default 480 s): `AsyncPipelineRunner.run` sets a context variable
  (`data.market_data.cycle_quote_reuse`) for the whole cycle, so a quote fetch inside a step (paper marking, the
  advisory step's live quote) may reuse an FMP answer up to 8 minutes old instead of a new request. `asyncio.to_thread`
  copies the context; the advisory step's per-symbol pool submits each job with `contextvars.copy_context().run`; the
  FMP per-symbol quote pass captures the window on the calling thread and hands it to its workers. A pool that does
  neither simply fetches fresh (fail-safe direction).
- **Scope, chosen by the operator ("cycle steps only").** Outside a cycle nothing changes: the Pilots screens, the
  `/ws/ticks` stream, Quick Trade, the MCP tools and `broker_live_execution_mcp.py`'s pre-trade risk check keep the 30 s
  cache and ask FMP for a fresh quote. Paper fills never read either cache (`FMPPaperBroker` calls `fmp_client.quote`
  itself), so fill prices are as fresh as before.
- **Honest ageing.** A re-served quote carries `Quote.fetched_at` (its real fetch time, not part of equality), and
  `_QuoteCache.put` ages it from that time, so a reused 7-minute-old quote is already expired in the 30 s cache and a
  reader outside the cycle never gets it. An unreadable or future fetch time is not cached. Unusable answers are never
  kept or reused (CONSTRAINT #4).

**What it does to paper.** Inside a cycle, position marks and the advisory step's `current_price` (which also becomes
the Robinhood queue intent's decision price; the `rh-*` agents still re-quote live before anything is placed) can be up
to 8 minutes old. `price_provider`'s frozen-quote check (a quote from before the last completed session) is unaffected.
Fundamentals price ratios can use a price up to 65 minutes old.

Defaults changed: `CYCLE_QUOTE_REUSE_SECONDS` = 480 (new; 0 = off) and `FUNDAMENTALS_QUOTE_REUSE_SECONDS` = 3900 (new;
before, the fundamentals reuse window was the 30 s cache TTL). Tests: `tests/test_market_data_cycle_quote_reuse.py`,
`tests/test_fmp_pr8_quote_once_ttm_cache.py` (window edges). Measure after deploy with the `fmp-usage-measure` skill:
the data engine's and `pilots.price_provider`'s repeat `/quote` calls inside one cycle should fall.

**Batch review 24 (2026-12-04).** The first warm cycle on this change (14:09 ET) showed no reuse: 262 `/quote` calls against 217 at 13:09. `CompositeProvider` built one `FMPProvider` for quotes and another for fundamentals, and the quote memo is per instance. One instance now serves both (br001). Every FMP quote also carries its arrival time, so the 30 s cache ages it from there however often a long pass re-stores it (br003). A reused quote is flagged (`Quote.reused`) and is not a latency sample (br005), and the ratios stamp records the quote's real time (br006). Details: `docs/known_issues/batch_review_24_fixes_2026_12.md`.

**Fill quotes labelled (2026-12-04).** The last unlabelled `/quote` calls (~17 an hour, `concurrent.futures.thread:run`,
at the end of each cycle) were the paper broker's own fill quotes: `FMPPaperBroker` ran `asyncio.to_thread(fmp_client.quote,
...)`, so the worker's stack held only FMP plumbing. Both calls now go through `execution/fmp_paper_broker.py::_fetch_fill_quote`,
and the ledger labels them `execution.fmp_paper_broker:_fetch_fill_quote`. Same requests and freshness: fills never reuse
a cached quote, so their repeats of symbols the advisory step quoted a minute earlier are by design. Tests:
`tests/test_fmp_paper_broker_fill_quote_attribution.py` (the control reproduces the old label).
## 28. The paper lab's nightly L7 `/earnings` fetch reuses rows (2026-12-03)

`scripts/lab_sleeve_build.py` fetched FMP `/earnings` (full history, `limit=None`, measured 21.4 KB a call on
2026-12-01) for every lab candidate (about 1,170 names, so about 25 MB and 5 minutes of throttle) on every
nightly pass, because its dated cache was refetched whole whenever the pinned date moved. It now keeps
`l7_events_store.json` under `LOCAL_DATA_ROOT/lab_caches/scheduler/` (name not matched by the dated-pickle
pruner) and fetches only names whose rows may have changed (`validation/lab_events.py::l7_refetch_reason`:
a report within 14 days ahead, 3 days behind, an unfilled actual within 14 days, a next report that could be
due, or a per-name 7-13 day age cap, or no dated row stored). A replay on the real cached rows gives a mean 32.7% of names a night.
A failed refetch is never replaced by stored rows. `/earnings` is metered by the byte ledger like every
`_fmp_get`, but it is not an admitted `fmp_usage.admit` job (only the bar store's job is); this change adds no
FMP call and does not alter that. Detail: `docs/experiments/l7_earnings_drift.md` (note of 2026-12-03). Tests:
`tests/test_lab_l7_fetch_reuse.py`.

## 29. Dividend rescales: shadow measurement before any local rescale (2026-12-18)

Plan: `.claude/eod_bar_store_dividend_rescale_implementation_plan.md` (phase 1; the operator approved phases 1
and 2 on 2026-12-18). Module: `data/eod_rescale_shadow.py`, called from `EodBarStore._top_up`.

**Why.** About 85–90% of the nightly lab pass's bar bytes (~22 MB of ~25 MB a night, measured 12-08..12-18)
are full-history refetches (2004→, ~290 KB each). Almost all are `every_bar` top-up mismatches on
`dividend-adjusted`: an ex-dividend date passed and FMP rescaled the symbol's whole adjusted history. Rule 2
refetches it (correctly). Measured on the live store, read-only: FMP's adjusted prices are rounded to the cent, and
`adjusted / as-traded` stays constant between corporate actions.

**What it does.** Before each top-up full refetch of a `dividend-adjusted` history, it predicts the refetched
history from rows already on disk. After the real refetch, it writes one `eod_rescale_shadow` row per estimator
to the store's database: bars compared, exact to the cent (Close, and all four prices), missing, largest
difference in cents, the estimated factor, the first differing date, and whether the overlap matched. The
estimators:
- `E1`: rescale the stored adjusted prices;
- `E2`: rebuild from the stored `non-split-adjusted` bars, segment by segment;
- `E2_oracle_r`: a diagnostic only. It is E2 with the factor fitted on the real refetch, which a live run would
  not have.

**What it does not do.** It changes no stored row and no coverage record. It makes no FMP request: the refetch
runs exactly as before, pinned by `tests/test_eod_rescale_shadow.py`. Any failure is logged and skipped
(CONSTRAINT #6). `RESCALE_SHADOW_ENABLED` (module constant, on) turns it off.

**Reading it.** `python -m data.eod_bar_store rescale-shadow-report [--since ISO] [--json]` opens the database
read-only (`mode=ro`). It never creates it. Per estimator it reports:
- exact events;
- misses its own overlap check caught;
- misses the overlap would NOT have caught (the ones that make a local rescale unsafe);
- not-measurable reasons;
- a split by pattern.

**Decision rule (phase 2, written before the data).** A local rescale (phase 3, which needs a second operator OK)
is built only if one live estimator reproduces at least 99.5% of events exactly, over at least 150 events
including a quarterly ex-date cluster, with no miss its overlap check would have passed. Otherwise full refetch
stays, and the finding is recorded here.

**First evidence, synthetic, model-exact data (`round(raw × F, 2)`), before any live event.** E1 and E2 do not
reproduce exactly. Even `E2_oracle_r` misses some bars by a cent: cent rounding leaves each old segment's factor
uncertain, and a factor known only to about 1e-5 slips a cent on some bars. If the live numbers agree, an exact
local rescale needs the exact factors, which means each event's dividend amounts (FMP `/dividends`, about 20 KB
for a full history against about 290 KB for the bars). That is a new FMP call in an admitted job. It would be a
separate plan and is not built.

## 30. `/grades` coverage check for the paper lab (2026-12-21)

`scripts/lab_grades_coverage.py` is a research-only check run before anyone registers wave-3 idea #1 (analyst
rating-change drift, `.claude/lab_wave3_strategy_shortlist.md`). It calls FMP stable `/grades?symbol=X` (per-event
rows: `symbol`, `date`, `gradingCompany`, `previousGrade`, `newGrade`, `action`) through `data.fmp_client.grades`
(`_fmp_get`, the one throttle and ledger). **Call budget: one call per universe name per run** (the lab candidate
list, about 1,170 names), inside one admitted `fmp_usage.admit` job for the whole list (exit 75 on refusal, nothing
fetched or written; bulk hours or `--force`). The admission estimate is 120 KB a name, a guess: replace it with the
measured mean from the first real run. A same-day snapshot of the same universe is reused with no admission and no
call. Snapshots are gzip JSON under `LOCAL_DATA_ROOT/lab_caches/grades/grades_<date>.json.gz` (`--limit N` writes
its own `_limitN` file). The report gives events, upgrades, downgrades and names covered per year, per-name status
(`ok`, `empty`, `fetch_failed`, `not_fetched`: a failed or unfetched name is unavailable, never zero events) and the
earliest event. One snapshot cannot show point-in-time status; `--diff OLD_SNAPSHOT` counts events dated before the
old snapshot's date that only the newer snapshot holds (back-filled history). Nothing in the pipeline reads
`/grades`, no study or lab registry entry exists, and no setting was added. Tests: `tests/test_lab_grades_coverage.py`.

## 31. Paper lab wave 3: `/dividends` for L16, `/earnings` reuse for L15 (2026-12-21)

**L16 `/dividends`** (`scripts/lab_backtest.py::load_l16_dividends`, job `lab_backtest:l16_dividends`): one
`fmp_client.dividends` call a universe member, full history, in ONE admitted job for the whole missing list. Refused:
exit 75, nothing fetched or written. The estimate is **60 KB a call, an estimate and not a measurement of this job**:
the ledger's full-history calls averaged 21 to 24 KB (§15, §19) and a row is about 224 bytes, so 60 KB covers about 265
rows. About 1,170 names reserve about 70 MB, plus a 10% refetch allowance; at the measured mean the job would use
about 25 to 28 MB. Replace the estimate with the measured mean after the first real run. Rows go to L16's own dated cache
`l16_dividends_<end>.pkl` (kind `fmp_dividend_rows`, atomic): a second run for the same end refetches only failures.
An empty list is a real answer and is cached; a failed call is not.

**L15 `/earnings`**: the same rows as L13, through the same loader (`load_l13_events`, job `lab_backtest:l15_events`,
estimate 40 KB a call as for L13). It reads, in order, its own dated cache `l15_events_<end>.pkl`, L13's dated cache
`l13_events_<end>.pkl` (read only, and only when it was fetched for the same end) and the sleeve builder's reuse store
(read only). Only what is left is fetched. When L13's read and L15's run on different nights, the peer cache does not
apply and only the store saves calls; with neither, about 1,170 names reserve about 47 MB. Its own cache then holds every
row it used, whatever the source, so its read uses the rows of its coverage pass (L13's cache still holds only what L13
fetched). Both loaders also save what they fetched when an exception escapes the loop.

**A refused coverage pass** keeps its end while a fetch is missing, so the next night asks only for the failures. A complete
download that is unusable is not pinned: the next night downloads again (`docs/RUNBOOK.md` §3.25).

No real run of either job has been made. No new bar history is downloaded: all three groups read the from2004 bars.

## 32. Position marks are fetched beside the analysis steps (2026-12-23)

**Why.** In the 11:03 ET cycle on 2026-12-23, `StrategyEvalStep` stood still for 29 s of a 222 s cycle: it marks the
main paper account for portfolio heat (`_paper_account_equity`), and that is one `/quote` per open symbol through the
shared throttle (107 requests, about 3.7 a second). The 10:03 cycle spent 24 s on 87. In the 100 s before the feeds,
while the forecasts and news scores were computed, the throttle was almost idle.

**Change (`pipeline/production_steps.py::_start_paper_mark_prewarm`).** `RunPipelineStep` starts one background thread
that asks for the same quotes. Marking then finds them inside the cycle reuse window (§27), or joins the fetch if it is
still running. Same requests, same count, earlier. Nothing reads the thread's result, so a failed prewarm only costs
time. It does not start when `CYCLE_QUOTE_REUSE_SECONDS` is 0 (each quote would be asked twice) or on a synthetic
cycle. No new setting.

**Why that early.** The first version (#1781) started with `ForecastingStep`. `post` fell from 29.5 s to 0.3 s at 12:03 and
13:03 ET, but forecasting takes 16 s and the quotes 30 to 38 s, so 14 to 22 s of them ran on into Strategy, whose news
refresh shares the throttle. `pre_compute` took 64 s in both cycles, against 43 to 56 s in the six profiled before. The
macro, trend and processing steps add 12 to 25 s of near-idle throttle, enough for the quotes to finish first.

**Measured after the move (14:03 and 15:03 ET, 2026-12-23).** `pre_compute` plus `post` took 53.3 and 51.4 s, against
62.5 to 85.5 s in the six cycles profiled before #1781 and 64.5 s with #1781 alone. The quotes ended 13 s before Strategy
started at 14:03 and 6 s after it at 15:03. No symbol was asked twice.

**What it does to paper.** Marks, and the advisory step's `current_price` for held names, are typically two to
three minutes older than before, still inside the 480 s window. Paper fills ask for their own fresh quote, as before. A cycle
so slow that a later step runs more than 480 s after the prewarm asks for those quotes again.

**Not extended to the advisory step (2026-12-24).** The operator OK'd fetching its quotes the same way, but measuring
first showed no need. The 96 to 152 advisory `/quote`s per cycle on 12-23 (10:03 to 15:03 ET, step 28 to 42 s) came from
`pipeline/advisory_quote_set.py` failing open: `agentic_holdings.json` had been stale since the agents' login lapsed, so
every symbol got a live quote. With a fresh file (from 16:03 ET) it is 25 to 43 requests and the step takes 6 to 16 s.
A prewarm would save at most about 10 s and make the queue's `decision_price` older. If the step is slow again, look for
the "could not build the candidate set" warning first: it means the rh-* agents have stopped refreshing that file.

Tests: `tests/test_paper_mark_prewarm.py`. Measure with the `cycle-profile` skill: the Strategy phases line's `post`
should fall from 16-30 s to a few seconds, with the cycle's `/quote` count unchanged.

## 33. Bar store: a warning when adjusted and as-traded prices disagree (2026-12-26)

**Why.** FMP's `dividend-adjusted` history has false one-day jumps around some spin-offs, mergers and special payouts:
FIS on 2008-07-03 is +421% adjusted, while the as-traded price went from $20.36 to $20.14. The lab computes every return
from the adjusted series. **Warn only**: no price, manifest, target or order changes, and it makes no FMP request.

**The rule (`data/eod_jump_check.py`, constants, not settings).** For consecutive stored bars, `la` and `lw` are the log
returns of the adjusted and as-traded closes. A day is flagged when `|la| > ln 1.10`, **and** `|la - lw| > ln 1.05` plus the
most that cent rounding of the two adjusted closes can add, **and** `exp(la - lw)` is not within 2% of a common split ratio
(1.5 to 50, or the inverse). It is *liquid* when the previous as-traded close is at least $5 and the median dollar volume of
the 60 sessions before the day is at least $20M. At least 50 of those 60 must be measured. Fewer is "liquidity not
measured", which never alerts. A missing, zero or non-finite price is "not measured": not flagged, and not counted as clean.

**When it runs.** At the end of each bar job, for the symbols that job updated and that hold both variants. A top-up checks
the last 30 sessions (further back when the symbol was last checked earlier); a cold fetch, a history extension, an OHLC
fill or a full refetch checks the whole history, because FMP can apply a wrong factor to older bars days later.

**A missed check is made up.** When a job adds a symbol, extends its history, fills its OHLC or refetches it in full,
`eod_jump_checked` gets a `pending` mark (`new` for a newly added symbol, `whole` otherwise) in the same transaction as the bars. If
the check then fails or the job is killed, the symbol's next update does it. The check stops at the first database error,
so a held write lock costs one wait, not one per symbol; it is retried at the next update.

**Cost** on synthetic bars (2005 to 2026): about 22 ms per symbol for the whole history, once, and 4 ms for a top-up.

**What is recorded.** `eod_jump_log` holds one row per (symbol, day): both returns, liquidity, first seen, job, `alerted` and
`resolved_utc` (set when a later check measures the day and no longer flags it; an unmeasurable day stays open). Rows are
never deleted. `eod_jump_checked` holds the last date each symbol was checked through, and the `pending` mark.

**What alerts.** One push per job for new liquid cases, at most 10 names. A case stays `alert_due` until the push. A crash
between the push and the commit that records it can repeat an alert, but never loses one. A push that
fails quietly (no network) is not sent again: the ERROR log line and `jump-report` still show the case. A symbol's first check of history
it already held is a silent baseline. A newly added symbol alerts only on a case in the last 30 sessions. Later, a new case
alerts whatever its date. A failure is one logged warning; the job carries on.

**Replay on the stored history (2004 to 2026-12-21, on 2026-12-22, before the rounding term was added):** 325 days in 120
symbols, of which 35 liquid days in 30 symbols, about 1.5 a year. That replay also required all 60 sessions for liquidity.
The final code has not been replayed on the live store.

| Known miss | Why |
|---|---|
| WBD 2008-09-18, AMC 2022-08-22 | the disagreement is almost exactly 2:1, so it reads as a split |
| IVZ, IDXX 2007 | the bad print is in both series, so they agree |
| SPGI 2026-07-01, CTVA 2026-10-01 | the move is under 10% |

**Reading it.** `python -m data.eod_bar_store jump-report [--since D] [--all] [--json]` opens the database read-only. It
says how many symbols were checked and when, how many wait for a check, and how many open cases have unmeasured
liquidity. Cases are listed newest first. `--json` gives `{"coverage", "cases"}`. The lab
sleeves' "targets written" event adds "check prices: SYM (date)" for a new target's names with an open liquid case in the
last 275 sessions (wording only). What to do about an alert: `docs/RUNBOOK.md` §3.35. Tests:
`tests/test_eod_jump_check.py`, `tests/test_eod_bar_store_jump_log.py`.
