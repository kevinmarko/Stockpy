# InvestYo Quant Platform — How-To Guide

A practical reference for running, configuring, and interpreting every part of the platform.

---

## Table of Contents

1. [What This Platform Does](#1-what-this-platform-does)
2. [First-Time Setup](#2-first-time-setup)
3. [Configuring Your Environment](#3-configuring-your-environment)
4. [Choosing Your Ticker Universe](#4-choosing-your-ticker-universe)
5. [Running the Pipeline](#5-running-the-pipeline)
6. [Understanding the Output](#6-understanding-the-output)
7. [Reading the Action Signals](#7-reading-the-action-signals)
8. [Understanding Position Sizing (Kelly Target)](#8-understanding-position-sizing-kelly-target)
9. [The Macro Regime System](#9-the-macro-regime-system)
10. [Validating a Strategy Before Going Live](#10-validating-a-strategy-before-going-live)
11. [Paper Trading Workflow](#11-paper-trading-workflow)
12. [The Observability Dashboard](#12-the-observability-dashboard)
13. [Preflight Check — Are You Ready to Go Live?](#13-preflight-check--are-you-ready-to-go-live)
14. [Setting Up Alerts](#14-setting-up-alerts)
15. [The Kill Switch](#15-the-kill-switch)
16. [Adding Tickers or Changing the Universe](#16-adding-tickers-or-changing-the-universe)
17. [Adjusting Signal Weights](#17-adjusting-signal-weights)
18. [Google Sheets Integration (Legacy)](#18-google-sheets-integration-legacy)
19. [Running Tests](#19-running-tests)
20. [Troubleshooting Common Problems](#20-troubleshooting-common-problems)
21. [Running the Read-Only State API Securely](#21-running-the-read-only-state-api-securely)
22. [Using the Retrospective Learning Loop](#22-using-the-retrospective-learning-loop)
23. [Paper outcome attribution](#23-paper-outcome-attribution-scriptspaper_outcome_reportpy)
24. [Rule testing](#24-rule-testing)

---

## 1. What This Platform Does

InvestYo is an **automated quantitative analysis pipeline**. Every time you run it, it:

1. **Fetches live data** — price history *and* company fundamentals (using Financial Modeling Prep as the primary provider, with Yahoo's free financial statements as fallback), macroeconomic indicators from FRED (Federal Reserve Economic Data)
2. **Computes indicators** — RSI, MACD, Aroon, ATR, GARCH volatility, Graham Number, and more
3. **Runs forecasts** — ARIMA, Monte Carlo simulation, Holt-Winters exponential smoothing, and Prophet, all multi-horizon (the CNN-LSTM deep learning model was archived in 2026-12: it did not beat a "price stays flat" forecast)
4. **Detects the macro regime** — classifies the current environment as RISK ON / NEUTRAL / RECESSION / CREDIT EVENT using yield curve, credit spreads, VIX, and a Hidden Markov Model (HMM) second opinion
5. **Generates signals** — for each ticker: STRONG BUY / BUY / HOLD / RISK REDUCE, with a conviction score and buy / sell price ranges
6. **Sizes positions** — calculates a Kelly Target (% of capital to allocate) based on your actual trade history
7. **Submits paper orders** — when `ADVISORY_ONLY=false`, sends buy/sell orders to the local FMP paper ledger (never when going live; real orders go only through the Robinhood queue)
8. **Produces reports** — an HTML dashboard, an interactive Plotly volatility chart, and a JSON payload

You can use the output purely as research (read the HTML report, decide manually), or lift `ADVISORY_ONLY` to let the pipeline paper-trade on the FMP paper ledger.

---

## 2. First-Time Setup

### Step 1 — Install dependencies

```bash
cd /Users/kevinlee/Desktop/Stockpy
./setup.sh
```

This creates a Python 3.12 virtual environment at `.venv/` and installs everything in `requirements.txt`. You only need to do this once (or after pulling a new version that changes `requirements.txt`).

### Step 2 — Create your `.env` file

```bash
cp .env.example .env
```

Then open `.env` in any editor and fill in your API keys. The absolute minimum to get started:

```
FRED_API_KEY=your_key_here
```

Everything else has a working default. See [Section 3](#3-configuring-your-environment) for the full breakdown.

### Step 3 — Initialize the database

```bash
python3 database_setup.py
```

This creates `quant_platform.db` (SQLite) with the correct schema for storing daily signals and execution logs. As of `settings.LOCAL_DATA_ROOT` (2026-08), the file lives under `$LOCAL_DATA_ROOT` (default `~/.stockpy_local/`) — a machine-global folder OUTSIDE every git checkout/worktree, shared across all of them — not at the repo root. Every fresh clone still needs this step once (an empty `LOCAL_DATA_ROOT` has no DB file yet), but a second worktree on the same machine will typically find the DB already initialized. See `docs/architecture/data-layer.md`'s `settings.LOCAL_DATA_ROOT` subsection for the full directory layout. The `trades` table starts empty; the closed-trade population that powers Kelly sizing and the calibration tracker is reconstructed on demand from your Robinhood filled-order history by `data/robinhood_orders.py` (Tier 7) and accumulates live as advisory runs record trades.

### Step 4 — Verify your setup

```bash
python scripts/preflight_check.py
```

This runs 17 automated readiness checks. On a fresh setup you will see some failures (especially `heartbeat_fresh` and `paper_trading_duration`) — that is normal. See [Section 13](#13-preflight-check--are-you-ready-to-go-live) for what each check means.

---

## 3. Configuring Your Environment

All settings live in `.env`. The platform reads it automatically on startup via `settings.py`.

### Required settings

| Setting | How to get it |
|---------|--------------|
| `FRED_API_KEY` | Free at [fred.stlouisfed.org/docs/api/api_key.html](https://fred.stlouisfed.org/docs/api/api_key.html) — create an account, request a key |

### Broker settings (needed only for automated paper order submission)

| Setting | Notes |
|---------|-------|
| `PAPER_TRADING` | `true` (default) = paper trading on the local FMP paper ledger (no broker keys needed; an old `ALPACA_PAPER` in `.env` still works as an alias). With `false` and `ADVISORY_ONLY=false` the automated pipeline places **no orders** (CRITICAL log + alert) — real orders go only through the Robinhood queue |

There are no broker API keys to configure: Alpaca was removed 2026-09-30 and the paper ledger fills at live FMP quotes.

### Settings with safe defaults (you can ignore these initially)

| Setting | Default | What it controls |
|---------|---------|-----------------|
| `DRY_RUN` | `false` | When `true`, orders are logged but never placed on the paper ledger |
| `PAPER_TRADING` | `true` | Paper vs live posture (live = the automated pipeline places no orders) |
| `MAX_CORRELATION` | `0.85` | Blocks a new position if it's too correlated with an existing one |
| `DAILY_LOSS_LIMIT_PCT` | `0.02` | Halts new buys if you're down 2% on the day |
| `MAX_ORDER_RATE_PER_MIN` | `10` | Rate limiter on order submissions |
| `PAPER_SLEEVES_MAX_ORDER_RATE_PER_MIN` | `60` | Order-rate limit (orders per minute) for the forward-test, module and rule-arm paper sleeves only |
| `VOL_TARGET` | `0.10` | Target annualized volatility for position sizing (10%) |
| `KELLY_FRACTION` | `0.5` | Half-Kelly (conservative) — reduces the raw Kelly bet by 50% |
| `KELLY_CAP` | `0.20` | Maximum allocation from Kelly formula alone (20%) |
| `MAX_POSITION_WEIGHT` | `1.0` | Hard ceiling on any single position (100% of capital — effective limit is much lower due to Kelly) |
| `OUTPUT_DIR` | `./output` | Where HTML reports, heartbeat, and state snapshots are written |
| `LOG_LEVEL` | `INFO` | Python logging level |
| `PAPER_TRADING_START_DATE` | _(none)_ | Set this to today's date (YYYY-MM-DD format) when you start paper trading — the preflight check uses it to verify 90 days of history |
| `FMP_NEWS_ENABLED` | `true` | When `true` (and `FMP_API_KEY` is set), Financial Modeling Prep becomes the PRIMARY company-news/earnings-date provider for the `news_catalyst` signal, Opal research briefs, and the Antigravity sentiment agent — recommended, since FMP covers ≥6 months of real news history. Finnhub was removed 2026-09, so FMP is the only news provider; with it off the news-catalyst headline source is empty |
| `FUNDAMENTALS_SOURCE` | `fmp` | Fundamentals backend: `fmp` (default), `yahoo` (statement-derived), or `yfinance_info` (raw `.info` fallback) |
| `FORECAST_USE_GARCH_SIGMA` | `true` | Use the GJR-GARCH(1,1) volatility (annualized, converted to daily via ÷√252) as the Monte Carlo sigma, so the MC confidence band widens in turbulent regimes and tightens in calm ones. `false` restores the naive historical-stdev sigma |
| `FORECAST_PROPHET_WEIGHT` | `0.0` (was `0.25` before 2026-11-25) | Weight `w` given to the Prophet 30-day forecast when blending it into the 30-day ensemble: `final = base*(1-w) + prophet*w`. `0.0` disables Prophet's influence on the blend (Prophet must also be installed to have any effect) |

### Exploring Platform Settings (Settings Reference & Dictionary)

In the Pilots PWA under **Settings → Modules & Integrations → Settings Reference** (`/settings/reference`), you can inspect the complete dictionary of all 464 platform configuration fields organized across 14 functional domains:
- **Search and Filter**: Filter settings by keyword or functional domain (e.g., Risk & Circuit Breakers, Options Desk & Volatility, LLM & AI Services).
- **Turn any on/off flag on or off right here**: every non-secret boolean field — not just ones already covered by a specialized editor — shows a real toggle switch you can flip directly on this screen. A safety-critical field (marked "Dangerous") asks you to type its exact name to confirm before it saves, the same protection every other settings editor already enforces. A field marked with a "not read anywhere" warning is genuinely dead code — toggling it is accepted but has no effect, so no switch is shown for it.
- **Liveness Indicators**: Each setting displays whether updates apply immediately or require an engine/daemon restart, plus any active capture sites.
- **Direct Navigation**: If a setting is also grouped with related fields in one of the webapp's specialized settings editors (e.g., General Tunables, Feature Flags, Sentiment, Sector Selection, Paper Broker, FMP), an **Edit here →** button navigates directly to that editor.
- **Secret Protection**: API keys and passwords are masked (`•••• (set)` or `(not set)`) everywhere — including their platform default — and can never be leaked or edited through the browser.

---

## 4. Choosing Your Ticker Universe

The default tickers are `AAPL`, `MSFT`, `JNJ`, `AGNC`.

### To change the tickers

Edit `.env`:

```
DEFAULT_TICKERS=["AAPL","GOOGL","MSFT","JPM","XOM","BRK-B"]
```

Or override programmatically in `settings.py` by changing the `DEFAULT_TICKERS` field default.

### Guidelines for picking tickers

- Use standard Yahoo Finance ticker symbols (e.g., `BRK-B`, not `BRK.B`)
- The pipeline fetches ~2 years of daily OHLCV history per ticker for indicators and the forecasting models
- Cross-sectional momentum (`cross_sectional_momentum` signal) ranks tickers relative to each other — you need at least 3–5 tickers for this to be meaningful
- The multifactor signal (`multifactor`) excludes tickers with market cap below $300M (`MULTIFACTOR_MICROCAP_THRESHOLD`) from cross-sectional z-scoring — microcaps still get analyzed but receive a neutral 0.0 multifactor score
- SPY is always fetched automatically (it's needed for the HMM regime detector), even if it's not in your ticker list

### How the daemon builds its universe (held ∪ watchlist ∪ discovered ∪ DEFAULT_TICKERS fallback)

The orchestrator daemon assembles its universe from held positions, the
watchlist, and discovered scan candidates, falling back to `DEFAULT_TICKERS` only when
that whole union is empty. There is one builder,
`pipeline/advisory_inputs.py::build_universe_detailed()` (delegating most of the logic to
`data.portfolio_sync.compute_tracked_universe()`), so nothing can
silently diverge on what counts as "the tracked universe" (the retired `main.py` used the same builder):

1. **Robinhood held positions** — every symbol in your account snapshot is always included when the snapshot is available.
2. **`WATCHLIST` env var or `watchlist.txt`** — merged in whenever present. The env var (comma-separated) takes precedence over the file; the file is one ticker per line with `#` for comments.
3. **Discovered scan candidates** (`output/scan_candidates.json`, from the agentic-discovery skill) — merged in whenever present.
4. **`settings.DEFAULT_TICKERS`** — used **only as a fallback** when sources 1-3 are all empty (or rating-exclusion emptied them).
5. **Recently-closed positions** (`settings.CLOSED_POSITION_RETENTION_DAYS`) — a symbol you recently sold stays in the universe for a bounded window; unioned in last.

If the whole union (including the `DEFAULT_TICKERS` fallback) is still empty, the daemon
logs a warning naming the remediation paths (RH_* env vars, `WATCHLIST`, `watchlist.txt`)
and exits the cycle cleanly. SPY is still fetched automatically by the macro/HMM layer
regardless.

**Retired (2026-09, step 4e):** a Google Sheet "Sheet2" column-A last-resort fallback
used to run after `DEFAULT_TICKERS`. It was removed along with the rest of the Google
Sheet output sink — see [Section 18](#18-google-sheets-integration-legacy).

### Universe Coverage

The Pilots PWA's Settings → Tracked Universe screen includes a coverage
panel with three honest counts. Note this reads a narrower universe than
the daemon's own assembly described above — held positions plus
Robinhood/file-backed watchlists only, not the Sheet2 fallback or
scan-discovered candidates:

1. **Tracked**: every symbol in this report.
2. **Forecast-covered**: the subset with a price forecast recorded recently
   by the pipeline (the platform's forecast-tracking database) — this
   reflects whether the pipeline actually forecast that symbol lately, not a
   fixed sector or model list.
3. **Full data coverage**: the subset where a live check, performed when you
   load the screen (not read from a cached pipeline artifact), confirmed
   price quotes, historical bars, and fundamental data are all available
   right now.

Each count is clickable to filter the symbol list below it. These numbers
often genuinely diverge — a symbol can be tracked without a recent forecast
(e.g. it was only just added), or forecast-covered without full data
coverage (e.g. fundamentals are temporarily unavailable from the data
provider).

### Symbol rating and automatic exclusion

Every tracked symbol gets a GOOD/BAD rating from the platform's scoring engine each cycle, persisted to a durable history (`rating/symbol_rating_store.py`). When `SYMBOL_RATING_AUTO_DROP_ENABLED` is on (the default since 2026-11-21), a symbol with enough consecutive BAD-rated cycles in a row (`SYMBOL_RATING_DROP_THRESHOLD_CYCLES`, 5 by default) can be automatically excluded from tracking and buying — but a symbol you currently hold is **never** auto-excluded, regardless of its rating streak. If the Robinhood account could not be read when a symbol was last rated, its holding is recorded as unknown and it is not auto-excluded either: "don't know" means keep tracking. The Pilots PWA's Tracked Universe screen (`GET /data/sync-report`) shows each symbol's consecutive-BAD-cycle count and an "Excluded" badge for anything currently dropped; a "Re-include" button (`POST /universe/{symbol}/reinclude`) lets you manually undo an exclusion at any time without waiting for a GOOD-rated cycle.

---

## 5. Running the Pipeline

### The recommended way — the web app

The platform's UI is the **Pilots PWA** (`webapp/`). Double-click `launch_webapp.command`
at the project root from **Finder** or the **Dock**. It asks whether to use offline mock
data (the default) or live data. In live mode it starts the backend APIs it needs (and the
orchestrator daemon) if they aren't already running, then opens the web app. It does not run the pipeline for you — use the Pipeline
screen (below), or trigger a daemon cycle (`POST /run`).

For a backend that keeps running with no Terminal window open, install the always-on stack
service — see `docs/RUNBOOK.md` §0.1.

The old Streamlit desktop app (`launch_app.command`, `launch_gui.command`,
`legacy/streamlit_command_center/`) was deleted in 2026-09; git history has it.

**To add to the Dock**: drag `launch_webapp.command` to your Dock → right-click → Options → Keep in Dock.

---

### The headless way — no web app

The orchestrator daemon is the one runtime (`launch.command` and its `main.py` loop were removed in
step 5.4b-ii, and `main.py` was archived to `legacy/main.py` in step 5.5). For a backend with no Terminal window, install the always-on stack service
(`docs/RUNBOOK.md` §0.1). To run it in a Terminal instead:

```bash
.venv/bin/python3 -m desktop.orchestrator_daemon      # cycles on ORCHESTRATOR_INTERVAL_SECONDS (0 = on demand)
.venv/bin/python3 -c "from shared import daemon_client as d; print(d.trigger_run())"   # one cycle now
```

`trigger_run()` returns a run id; poll it with `d.get_run_status(run_id)`. A 409 means a cycle is
already running (attach to it), a 423 means the kill switch is on.

---

### The web app — visual control panel

The web app is a graphical front-end over the same pipeline. Its screens are grouped into five
sections: **Today** (`/`, plus the Activity feed), **Trade** (`/trade`: Agent, Live Trade Approvals,
Paper Broker, Portfolio, Trade History, Retrospective Journal, Attribution, Commands), **Strategies**
(`/strategies`, one screen with five tabs: Health, Report Card, Insights, Matrix, Calibration),
**Research** (`/research`: Pilots, Compare, Models, Forecasts, Signal Breakdown, Sentiment Dynamics,
Sector Selection, Search Attention, Data Explorer, Symbol Screener) and **System** (`/system`: Mission Control, Pipeline, Console, Universe Transparency,
Report Library, Create Data App, your saved Data Apps, Help & Glossary), plus **Settings**. Each
section heading in the desktop sidebar opens that section's hub, a page of cards for every screen in
it (Strategies opens straight onto its Health tab instead). Three screens have tabs, each with its own
address you can bookmark: Strategies (`/strategies/health`, `/strategies/report-card`,
`/strategies/insights`, `/strategies/matrix`, `/strategies/calibration`), Pilots (**Browse** at
`/marketplace`, **Manage** at `/marketplace/manage` for scanner profiles, realized performance and the
execution queue) and Forecasts (**Forecasts** at `/forecast`, **Backfill** at `/forecast/backfill`).
Use the arrow keys to move between tabs. On a phone the bottom bar has Today, Trade, Strategies,
Research and **More**; More lists every screen by section, System and Settings first. Old addresses
still work and redirect, keeping anything after `?`: `/trading` and `/operations` go to `/trade` and
`/system`, `/strategy-health`, `/strategy-report-card`, `/strategy-insights` and `/calibration` go to
their Strategies tabs, and `/pilots-manager` goes to `/marketplace/manage`. The AI chat toggle is at the foot of the desktop sidebar (a round button
above the tab bar on a phone). A dot on the Settings entry (and on More, on a phone) means an app
update is waiting or an AI capability needs attention. The Settings rail lists every settings page,
grouped as General, Data, Trading and Models & AI. Its main screens:

- **Today** (`/`) is the home screen and the first place to look each morning. It has four cards:
  - **Needs attention** lists each open item with a link to fix it: phone approvals waiting, a stale queue, the daemon down, the kill switch on, alerts and burn-in safety failures.
  - **System health** says "Systems healthy" only when every input was read live and is fine. Anything it could not read shows as *unknown*, never green. It covers the machinery only; open work is in Needs attention.
  - **Today's decisions** shows what you recorded today (UTC day): acted, modified or passed.
  - **Paper track record** (it was "Feature-freeze progress" until the freeze ended on 2026-11-24) shows N of the target 50 closed pipeline paper trades, with excluded trades and their reasons, the burn-in days and the 90-day track-record gate. It shows "unavailable — reason" rather than a guess when the paper database can't be read. `python scripts/feature_freeze_status.py` stays the canonical count.

  Any saved Data App can replace Today as home with its **Set as home** button, and Today stays reachable at `/today`.
- **Pipeline** (`/pipeline`) — daemon status, run triggers ("Run full advisory pipeline"
  plus stage-scoped ones), run history, and the dead-letter queue. Its Retry button is not a
  per-symbol retry: it triggers one full daemon cycle over the whole universe (it needs
  `DEAD_LETTER_RETRY_ENABLED`).
- **Console** (`/console`) and **Commands** (`/commands`) — launch jobs and CLI targets
  (including strategy validation) and follow their output.
- **Mission Control** (`/observability`) — regime, portfolio risk, equity/drawdown,
  forecast skill, circuit breakers, risk-gate blocks, heartbeat, and logs; see
  [§12](#12-the-observability-dashboard).
- **Portfolio** (`/portfolio`) — holdings, P&L, and held-vs-signal reconciliation.
- **Signal Breakdown** (`/signals`),
  **Symbol Screener**, **Forecasts** (`/forecast`; see [The Forecasts screen](#the-forecasts-screen-web-app)), and other research screens.
- **Calibration** (`/strategies/calibration`) and **Attribution** (`/attribution`) — decision journal,
  conviction calibration, and Brinson-Fachler attribution. Calibration opens with the **Advice
  scorecard**: see [Was the advice right?](#was-the-advice-right-the-advice-scorecard).
- **Search Attention** (`/research/trends`) — Google Trends search interest per ticker, with the stitching work shown; see [Reading the Search Attention screen](#reading-the-search-attention-screen).
- **Report Library** (`/operations/reports`) — generated reports.
- **Universe Transparency** (`/universe`) — tracked universe and coverage status.
- **Settings** (`/settings`) — execution mode and kill switch (General), tunables, strategy
  weights/enabled modules (Strategy), brokers, AI capabilities (AI), prompt registry
  (Prompts), feature flags, and a full settings reference.
- **Help & Glossary** (`/help`) — searchable glossary; each screen also has a "How this
  works" panel.

The old desktop app's live 0–100% pipeline-progress bar (`output/progress.json`) has no
web app equivalent yet.

---

### From Terminal — primary async orchestrator

```bash
python3 main_orchestrator.py
```

This runs the full async pipeline: data fetch → macro regime → processing → forecasting → strategy signals → HTML report → paper broker orders (if `ADVISORY_ONLY=false`).

It auto-activates the `.venv` virtual environment if you haven't done so manually.

### Dry-run mode (safe to test — no orders sent)

```bash
python3 main_orchestrator.py --dry-run
```

The pipeline runs identically but any generated orders are logged rather than placed on the paper ledger. Use this to verify the setup before enabling live order flow.

> **`--dry-run` stops broker orders only.** It does not switch off the agentic-queue step: with `DAEMON_AGENTIC_QUEUE_MODE=primary` a standalone `--dry-run` cycle still writes the real `execution_queue.json`, runs the watch engine and sends pushes, and it still rewrites the state snapshot and dashboards (on real data; a synthetic-data cycle writes none of these, see below). To confirm the pipeline runs without the queue and push side effects, use `make verify` (or `python scripts/step5_4_verify_cycle.py`): it forces the queue mode `off` in-process and suppresses alerts (on real data it still rewrites the state snapshot and dashboards; it exits non-zero if the cycle ran on synthetic data).

### Offline / mock mode

If a `FRED_API_KEY` is not configured, the orchestrator automatically falls back to `MockDataEngine`, which generates deterministic synthetic data (`data_engine.live_data_configured()` — a FRED key check, not a `credentials.json` presence check; see the note below). Useful for testing code changes without network access.

This is expected in development. **A synthetic-data cycle computes but writes nothing durable or outward** (since 2026-11, `pipeline/synthetic_gate.py`): no execution queue, advisory source, watch state, pushes, paper orders, `state_snapshot.json`, dashboards or freshness marker, so mock mode never overwrites real local outputs. The run is still recorded `succeeded`, with a progress message starting `SYNTHETIC DATA` and one CRITICAL log line per cycle. To see Mock-cycle outputs in a test, opt in explicitly (`tests/_synthetic_outputs.py`).

**Note (2026-09):** this gate used to key off `os.path.exists("credentials.json")` (the Google Sheets service-account file). It was switched to a FRED-key check in step 4 prep, ahead of the Google Sheet publisher's retirement in step 4e (see [Section 18](#18-google-sheets-integration-legacy)) — deleting `credentials.json` no longer silently switches the daemon to fabricated data.

### The advisory orchestrator (archived)

`main.py`, the original synchronous advisory pipeline (with its `--interval` loop, `--agent` loop and
`--refresh-account`), was archived to `legacy/main.py` in step 5.5 (2026-10). The orchestrator daemon
replaced it and has been the execution-queue writer since the 2026-10-12 cutover. Run one cycle with
`POST /run` (Pipeline screen) or:

```bash
python -c "from shared import daemon_client as d; print(d.trigger_run())"
```

To force a Robinhood login, use Settings → Brokers → Refresh or the daemon's 08:40 ET scheduled login
(`docs/RUNBOOK.md` §5.1a). `python3 main_orchestrator.py` still runs one pipeline pass without the daemon.
The Google Sheets sink was retired in step 4e (2026-09); see [Section 18](#18-google-sheets-integration-legacy).

---

## 6. Understanding the Output

After a successful run you will have:

### Terminal output

The pipeline prints a JSON payload at the end:

```json
=== FINAL ACTIONABLE PAYLOAD REPRESENTATION ===
[
    {
        "Symbol": "AAPL",
        "Price": 195.42,
        "Action Signal": "BUY",
        "buyRange": "Buy Zone: $191.20 - $194.80",
        "sellRange": "Sell Zone: $201.30 - $208.10 | Stop @ $186.40",
        "Kelly Target": 0.142,
        "GARCH_Vol": 0.183
    },
    ...
]
```

### HTML report

The daemon (and `python3 main_orchestrator.py`) writes the daily report via
`diagnostics_and_visuals.generate_html_report` to `output/daily_report_dashboard.html` (wide pipeline
schema). A value that was not measured prints as `—`, not 0.0%. The older holdings-aware `output/daily_report.html` was written only by the archived
`main.py` and is retired (step 5.5); the web app shows the same holdings, rationale and signal data.
The holdings-aware layout, which the dashboard report approximates, **leads with Holdings & P&L and Action & Rationale**:

- **Portfolio summary band** (top): total equity, buying power, aggregate
  unrealized P&L (green/red), dividends received, position count, and a
  BUY/HOLD/SELL tally. Sourced from your Robinhood account snapshot
  (`cache/account_snapshot.json`); shows an "ACCOUNT DATA STALE" pill when the
  snapshot is older than 24 h. Hidden when no account data is available.
- **Δ Since Last Run band**: at the very top of the report, immediately under
  the portfolio summary band, the report now shows what changed compared to
  the previous run — **new BUYs**, **action flips** (e.g. `JNJ: BUY → HOLD`),
  **conviction moves** with `|Δ| ≥ 0.20` (tunable via
  `SNAPSHOT_CONVICTION_DELTA_THRESHOLD` in `.env`), **holdings added/dropped**,
  and **regime changes** (e.g. `RISK ON → RECESSION`). On the very first run
  every BUY is treated as "new" and every held symbol as "added"; on subsequent
  runs only material changes appear. The band is hidden entirely when no prior
  snapshot exists or rotation failed (it never blocks the report). Powered by
  rotated state snapshots in `output/history/state_snapshot_<UTC>.json`
  (pruned after `SNAPSHOT_HISTORY_DAYS=30` days). Inspect any run manually:
  `python -m scripts.snapshot_diff` (markdown) or
  `python -m scripts.snapshot_diff --format json output/history/old.json output/history/new.json`.
- **Macro regime + portfolio-heat cards** and a BUY/HOLD/SELL doughnut.
- **Holdings, Action Signals & Rationale table**: per symbol — shares, average
  cost, current price, market value, signed unrealized P&L ($ and %), suggested
  position size, and the 30-day forecast. The action signal is colour-coded
  with a conviction meter. **Click any row** to expand the plain-English
  rationale plus strategy, RSI, GARCH vol, drawdown and data-quality detail.
- **Search box + sortable columns**: type to filter by symbol/action/rationale;
  click a column header to sort. (No page reload, no external JS libraries.)
- **Gravity AI Audit Log tab**: raw JSON findings from the verification suite.
- **Decision Journal** (web app Calibration screen): log whether you acted on, passed, or modified each advisory signal (see [Manual Execution Journal](#manual-execution-journal-reports-tab) below).
- **Conviction Calibration** (web app Calibration screen): reliability diagram showing whether the conviction scores match actual win rates (see [Conviction Calibration](#conviction-calibration-reports-tab) below).

Non-held watchlist symbols render "—" in the holdings columns (positions are
never fabricated). The report contains no credentials.

### Interactive volatility chart

`output/volatility_bands_dashboard.html` — Plotly chart of the first ticker's price history with volatility bands overlaid. Open in a browser.

### State snapshot (for the dashboard)

`output/state_snapshot.json` — machine-readable summary read by the web app's backend (Mission Control, symbol pages, and more). Updated every pipeline run. A timestamped copy is ALSO written to `output/history/state_snapshot_<UTC>.json` and pruned after `SNAPSHOT_HISTORY_DAYS` (default 30); the daily HTML report's "Δ Since Last Run" band reads the two most recent rotated copies via `scripts/snapshot_diff.py`.

### The Forecasts screen (web app)

**Forecasts** (`/forecast`; Research hub, Marketplace "Explore", the desktop sidebar, the command palette, and
"Forecasts" links on Symbol Detail's *Forecast skill* card and the Agentic Trading *Model Health* panel) shows the
pipeline's own forecasts as they were **published** in the last run, read from `output/state_snapshot.json` and the
forecast ledger. Nothing is refit when you open it, so it shows exactly what the pipeline used.

- **Published forecasts** (top table): one row per symbol in the latest snapshot, with the 10/30/60/90-day forecast,
  its change from the price, and its Monte Carlo band (hover a cell). A **naive** badge means the naive gate admitted
  no model for that horizon, so the published forecast is the naive one (price stays flat). A **fallback** badge means
  the models did not converge. "Forecast pts" is the forecast's contribution to the composite score
  (`forecast_alignment`); the tier column shows the action tier with, and in brackets without, those points.
- **Naive gate line**: whether the gate is on (the gated blend is published) or in shadow (the plain blend is
  published and the gate's decisions are only recorded), and the live minimum improvement, minimum scored pairs,
  window and the significance test (a model must also pass a test that its edge over naive is not luck). The numbers come from the backend's settings, never from the page.
- **Symbol panel** (click a row, type a symbol, or arrive with `?symbol=`): the four horizons with their badges; a
  price chart with the forecast cone; **What the forecast changed this cycle** (score points, the tier without them,
  the advisory rules it fired such as Case A or Case C, and whether the sell-zone top came from the 30-day forecast);
  and the **Forecast ledger** per horizon: the published model, the gate's last recorded decision and what it would
  decide now (admitted models, and each rejected model with its reason), skill against naive per model (median
  absolute log error, naive's, share of days closer than naive, sign-test p, direction hit rate), and Monte Carlo
  band coverage against its nominal level.
- **Honest gaps**: a symbol not in the snapshot says so (the screen never refits to fill it); a horizon that was not
  recorded shows "—"; a ledger with no matured outcomes, a ledger that predates the gate, or a read error shows the
  backend's reason. The "tier without the forecast" is approximate (the snapshot has the rounded score but not the
  choppy-market downgrade or the kill-switch overlay). Forecast z, E and n show "unavailable" until forecasting
  rebuild F5 lands.

### Manual Execution Journal (Reports tab)

The **Decision journal** section on the web app's **Calibration** tab (`/strategies/calibration`) lets you log what you did with each advisory signal — useful for post-hoc analysis and for teaching the calibration tracker which signals you actually endorsed.

**How it works:**

1. Open the Calibration screen and scroll to the decision journal.
2. Pick a current signal to log a decision against.
3. Add optional notes, then click one of:
   - **✅ Acted** — you executed (or are executing) the suggested action.
   - **⏭ Passed** — you saw the signal but chose not to act.
   - **🔁 Modified** — you acted differently from the system (enter notes explaining the change).
4. The entry is appended to `output/decision_log.jsonl` (JSON-Lines, one entry per line).

For **"Acted"** entries only, the journal automatically looks up the nearest matching trade in `quant_platform.db` within ±24 h and records the `trade_id`. This allows the conviction calibration chart to filter to "decisions the operator actually endorsed."

**Log file location:** `output/decision_log.jsonl` — append-only, never read by the signal pipeline. The Calibration screen lists recent entries.

### Was the advice right? The advice scorecard

**"Watch only: not proven"** replaces BUY when Stockpy can't back the call up: its own finished paper trades
don't show an edge once luck is allowed for, or there are too few to tell. It is still the engine's BUY, just
not one to act on. SELL and HOLD keep their words.

The scorecard (Calibration screen) saves every call the day it is made and checks it 5, 20 and 60 trading days
later. An example: Stockpy says BUY on Monday, and from Monday's close the stock gains 3% in 20 trading days while
SPY gains 4%. That call counts as **wrong**, because buying SPY would have done better, but right against
**doing nothing**.

| Column | Meaning |
|---|---|
| Right | How often the call was right, with "13 of 24" underneath so you see the sample |
| Any stock | How often every stock rated those days passed the same test. Your hit rate has to beat this |
| Vs SPY | The average gap to SPY. A good SELL shows a minus here |
| Verdict | "Not enough data yet" until there are 30 separate calls over 10 separate periods |

A stock rated BUY every day for a month is about one 20-day result, not twenty, because the windows overlap. That is
why the verdicts take a while: about 11 weeks for 5 days and 10 months for 20.

### Conviction Calibration (Reports tab)

The **Conviction Calibration** section on the web app's **Calibration** screen renders a reliability diagram — comparing the system's stated conviction score against the actual empirical win rate per conviction bin.

- X-axis: conviction bin (0–1, split into 10 equal bins by default).
- Y-axis: actual win rate for closed trades in that bin.
- Diagonal line: "perfect calibration" (conviction 0.8 → 80% actual win rate).

Bars above the diagonal → conviction underestimates actual skill in that range.
Bars below the diagonal → conviction is overconfident in that range.

**Important:** win rates are only shown for bins with ≥ 5 trades (configurable). Closed trades reconstructed from your Robinhood order history (via `data/robinhood_orders.py`) have no conviction scores, so the chart starts empty and fills in as `record_trade(conviction=...)` calls accumulate from live advisory runs.

### Database

`quant_platform.db` — SQLite database storing signal history and trade records. As of `settings.LOCAL_DATA_ROOT` (2026-08) it lives under `$LOCAL_DATA_ROOT` (default `~/.stockpy_local/`), not the repo root — see `docs/architecture/data-layer.md`. Query it with any SQLite client:

```bash
sqlite3 ~/.stockpy_local/quant_platform.db "SELECT * FROM DailySignals ORDER BY date DESC LIMIT 10;"
```

---

## 7. Reading the Action Signals

Each ticker gets one of five signals:

| Signal | Meaning | What to do |
|--------|---------|-----------|
| **STRONG BUY** | High-conviction long — strong macro, strong technicals, strong fundamentals | Consider a full Kelly-sized position |
| **BUY** | Long signal — conditions are favorable but not at maximum conviction | Consider a Kelly-sized position |
| **HOLD** | Already positioned — stay in, don't add | No new buys; maintain existing position |
| **RISK REDUCE** | Conditions deteriorating — tighten stops | Consider trimming; tighten stop to the level shown in `buyRange` |
| **AVOID** | Do not initiate or add | Stay out or exit |

### Price ranges

The `buyRange` / `Actionable Advice Signal` field gives specific price levels:

- **Buy Zone: $X - $Y** — best entry window (ATR-based pullback from current price)
- **Hold Range: $X - $Y** — Chandelier Exit trailing stop as the lower bound, 2×ATR above current price as the upper
- **Trim @ $X | Stop @ $Y** — for RISK REDUCE: trim target above current price, hard stop below

### Kill switch override

If the macro kill switch fires (VIX > 30 AND the Sahm Rule >= 0.5, or RECESSION regime with HMM agreement), all BUY and STRONG BUY signals are forced to HOLD automatically. The signal will show `HOLD` even if the underlying score is strong.

---

## 8. Understanding Position Sizing (Kelly Target)

The `Kelly Target` is a number between 0.0 and 1.0 representing the **fraction of your capital** to allocate to that position.

### How it's calculated

**If you have enough trade history (≥ 30 closed trades):**
The platform uses the fractional Kelly formula:
```
f* = (p × b − (1−p)) / b × KELLY_FRACTION
```
Where:
- `p` = estimated win rate from your actual trade history
- `b` = average payoff ratio (avg win / avg loss) from your history
- `KELLY_FRACTION` = 0.5 (half-Kelly — halves the bet for safety)
- Result is capped at `KELLY_CAP` = 0.20 (max 20% from this formula)

The database ships with an empty `trades` table, so sizing starts on the vol-target fallback path. Once at least 30 closed trades accumulate — reconstructed from your Robinhood filled-order history via `data/robinhood_orders.py`, or recorded live by advisory runs — `_calculate_kelly_sizing()` switches to the real fractional-Kelly path automatically.

**If you have fewer than 30 trades for a strategy:**
Falls back to volatility targeting:
```
weight = VOL_TARGET / realized_vol
```
Where `VOL_TARGET` = 0.10 (10%). A stock with 20% annualized vol gets a 50% weight; a stock with 40% vol gets a 25% weight.

**Both paths are clamped** to `MAX_POSITION_WEIGHT` = 1.0 (100% max single name). In practice the Kelly cap (20%) and the HMM regime multiplier keep actual targets much lower.

**On a database-backend outage** (e.g. an unreachable Postgres host), sizing does **not** fail. The platform substitutes a read-only offline transactions store that reports zero closed trades — the same cold-start shape as an empty `trades` table — so `_calculate_kelly_sizing()` transparently degrades to the volatility-target fallback for the cycle instead of dead-lettering the symbol. Advisory recommendations keep flowing; only the Kelly refinement is temporarily unavailable until the backend recovers.

### HMM regime multiplier

The Kelly Target is further scaled by `hmm_risk_on_probability` (the HMM's current "probability that we are in a risk-on regime"). When the HMM is bearish (low risk-on probability), position sizes shrink proportionally. When the HMM is unavailable, this multiplier defaults to 1.0 (no effect).

### Practical example

```
Kelly Target = 0.14 → allocate 14% of your total capital to this position
```

If you have a $100,000 paper account, 14% = $14,000 in that ticker.

---

## 9. The Macro Regime System

The platform classifies the current macroeconomic environment before evaluating any stock. This regime gates all signals.

### The four regimes

| Regime | Trigger conditions | Effect |
|--------|--------------------|--------|
| **RISK ON** | Yield curve not inverted AND credit spreads low AND Sahm Rule low | Full signal strength |
| **NEUTRAL** | Mild deterioration — or HMM disagrees with RISK ON | Signals active but HMM may reduce sizing |
| **RECESSION** | Yield curve < −0.25 AND (credit spread > 6% OR Sahm Rule ≥ 0.6) | Kill switch may activate; BUY→HOLD override |
| **CREDIT EVENT** | Credit spreads > 6% | Kill switch may activate |

### The FRED indicators used

| Indicator | FRED series | What it measures |
|-----------|-------------|-----------------|
| Yield curve | `T10Y2Y` | 10-year minus 2-year Treasury spread. Negative = recession signal |
| Credit spreads | `BAMLH0A0HYM2` | High-yield OAS. Spike = credit stress |
| Sahm Rule | `SAHMREALTIME` | Unemployment rise trigger. ≥ 0.5 = recession signal |
| VIX | `VIXCLS` | Equity fear gauge |
| Inflation | `CPIAUCSL` | Consumer price index YoY |
| 10-year yield | `DGS10` | Nominal rate |

### The HMM second opinion

A 3-state Gaussian Hidden Markov Model (bull / sideways / bear) runs in parallel using 4 features: SPY daily returns, 20-day realized vol, VIX level, and yield curve spread. It produces a `hmm_risk_on_probability` between 0 and 1.

- If probability < 0.30 and the rules-based regime is RISK ON → **downgraded to NEUTRAL** (logged)
- If probability < 0.20 (risk_off > 0.80) and rules-based regime is RECESSION → **kill switch triggers at lower thresholds** (VIX > 25 instead of 30, Sahm ≥ 0.3 instead of 0.5)
- The HMM can only pull signals down, never push them up

If the HMM fails (insufficient data, FRED unavailable), it returns `None` and the platform behaves exactly as if the HMM doesn't exist — no degradation.

---

## 10. Validating a Strategy Before Going Live

Before trusting a strategy with real money, run the validation harness. It checks for overfitting using three rigorous methods:

```bash
python -m validation.harness --strategy main_pipeline --start 2015-01-01 --end 2024-12-31
```

### What gets checked

| Check | Pass threshold | What it means |
|-------|--------------|---------------|
| **PBO** (Probability of Backtest Overfitting) | < 0.50 | Lower is better. > 0.50 means the strategy fits noise, not signal |
| **DSR** (Deflated Sharpe Ratio) | > 0.95 | Sharpe adjusted for the number of trials — guards against cherry-picking |
| **Net Sharpe** | > 0.50 | After realistic transaction costs |
| **Max Drawdown** | < 30% | Peak-to-trough decline |

All four must pass for `"deployable": true`.

### For options-selling strategies

Add the `is_options_selling=True` flag when constructing the harness in code. This adds a fifth stress-test gate that replays the strategy through four historical shock windows:

| Window | Event | Required: survive AND max drawdown < 50% |
|--------|-------|------------------------------------------|
| OCT_2008 | Lehman collapse, VIX > 80 | Required |
| FEB_2018 | Volmageddon / XIV blowup | Required |
| MAR_2020 | COVID crash | Required |
| AUG_2024 | Yen carry unwind | Required |

### Where reports go

Reports are saved to `reports/` as:
- `reports/<strategy_name>_validation_summary.json` — machine-readable CURRENT-run snapshot, overwritten every harness run (consumed by preflight check)
- `reports/<strategy_name>_validation_report.html` — human-readable with Plotly charts
- `reports/history/<strategy_name>_validation_history.jsonl` — append-only, one row per historical run (capped at `MAX_VALIDATION_HISTORY_ROWS`), so PBO/DSR/Sharpe/MaxDD can be plotted as a trend across runs (read via `validation.harness.read_validation_history`; rendered on the web app's Strategy Health screen as a validation trend)

### Walk-forward stability

The harness also runs walk-forward analysis (rolling train/test splits) and reports how stable the Sharpe ratio is across time. A strategy that shows 1.5 Sharpe in-sample but 0.2 Sharpe out-of-sample is overfit.

---

## 11. Paper Trading Workflow

> **Advisory mode is the project default (`ADVISORY_ONLY=true`).** In this mode no orders
> are submitted to any broker — the pipeline is purely informational. This section
> documents the paper-trading workflow that applies once you have explicitly set
> `ADVISORY_ONLY=false`. See [Advisory-Only Mode](#advisory-only-mode) for the
> procedure and implications.

Paper trading = running with real market data and real logic, but simulated money (no real orders). This is mandatory before going live.

### The Paper Broker screen

**Where:** Trade → Paper Broker. The strip at the top shows equity, cash and buying power. Below it:

- **Portfolio** (default): the summary first (net and gross exposure, unrealized and realized P&L,
  win rate, and the main_pipeline track record "N of 50"), then allocation by owner. One paper
  account holds several owners: the main pipeline, pilot sleeves, module sleeves, rule-arm sleeves
  and manual trades. Only **main pipeline** trades count toward the track record and position sizing,
  so it is marked "counts". Click an owner to filter the position list; click a symbol in the movers
  or concentration lists to open it. The position list on the left searches, filters by owner,
  merges the same symbol across owners and sorts; the right pane shows the selected symbol's legs,
  entry date, holding days, the main pipeline's ATR stop and distance to it, a price chart since
  entry, and its orders and closed trades. **Buy** / **Sell** open the Trade tab with it quoted.
- **Trade**: Quick Trade for any FMP-quotable symbol (manual, paper only). While the market is shut it fills at the last price it can still trust, and the confirmation says so ("Filled at the last close, Dec 31, 2026.").
- **Orders**, **Closed trades** (with the Autopsy link) and **Trade quality controls**.
- **Lab ledger**: the paper lab's own, separate paper account (see below).

Values that can't be measured (no quote, no entry ATR, no stored prices) say "unavailable" with the
reason rather than showing 0.

### The paper-lab ledger

The paper lab (`docs/experiments/lab_README.md`) tests whole strategies in their own sleeves. Those
sleeves trade a **separate paper account**, not the main one: its own cash, which the main pipeline
and the other sleeves can never spend, and which the lab can never take from them. Lab trades never
count toward the paper track record or position sizing.

- **Size:** `PAPER_LAB_ARM_CASH` ($5,000 per arm) inside a ledger that starts with
  `PAPER_LAB_STARTING_CASH` ($100,000: 16 possible arms need $80,000, plus a cushion). Changing the setting later never re-seeds an existing ledger; to resize
  the lab before it has traded, run `python scripts/paper_lab_ledger.py --set-starting-cash N
  --reason "..."` (refused once the lab has traded; every change is logged).
- **When:** the daemon creates the ledger when it starts; the lab sleeves trade from
  `PAPER_LAB_START_DATE` (2026-12-01).
- **Where it lives:** `~/.stockpy_local/paper_lab.db`, next to the main database. Back up both.
- **Where to see it:** Paper Broker → **Lab ledger**. It is read-only: no manual trade and no reset.
  The settings are under Settings → Paper Broker → Paper-lab ledger.

### Paper trading sessions

The paper account trades in three sessions: **pre-market** (04:00-09:30 ET), **regular** (09:30-16:00 ET)
and **after-hours** (16:00-20:00 ET; on half days the close is 13:00 and after-hours runs 13:00-17:00 ET).
The Paper Broker screen shows the current session, and every order, fill and position records the
session it happened in. A session shown as "unknown" was not recorded; it is never assumed to be regular.

- Outside regular hours an order must be a **LIMIT** order and fills at the real bid/ask (a buy at the
  ask, a sell at the bid). An entry is skipped, with an `ext_*` reason shown in words, when the spread is
  wider than the max spread, the quote is older than the max quote age, or no usable quote exists. The
  max spread, limit buffer and max quote age are live settings; the help panel on the screen quotes the
  current values.
- Extended-hours fills count toward the paper track record and the Kelly sizing sample, like any other
  main pipeline fill.
- Real money and Robinhood stay regular-hours only. Extended-hours trading is paper only.
- The paper account starts at a larger balance, with the sleeve budgets scaled to match; the help panel
  shows the live starting cash and per-sleeve budgets.

### How big paper orders fill (volume-aware fills)

Paper fills now behave more like a real market for orders that are large compared with how much a
stock trades:

- **Participation cap.** In regular hours the paper account can fill at most a set share (default 5%)
  of a stock's average daily volume (ADV, from its recent daily bars, else the FMP company profile)
  per day, counting every strategy's fills in that stock that day. Above
  that it **partially fills**: the order shows status `partially_filled`, the Orders list shows both
  the ordered and the filled quantity, and the rest is cancelled. Strategies that re-balance each cycle
  simply order the remainder next time, the way a trader would work a large order over days. Before and
  after the regular session the cap is 0.5% of ADV. The size showing at the bid or ask is reported
  on the order (how many times the order exceeds it) but does not limit the fill, because FMP does
  not say whether those sizes are shares or 100-share lots.
  Both shares are live settings (`PAPER_FILL_MAX_ADV_PARTICIPATION`, `PAPER_EXT_MAX_ADV_PARTICIPATION`;
  0 turns the ADV part off).
- **Market impact cost.** A bigger order also costs more per share: the fill's cost adds
  volatility × √(order shares ÷ ADV) of the trade value (the "square-root law" from the market-impact
  literature, with its constant set to 1.0, the conservative end). A 100-share order in a mega-cap adds
  about 0.2 bp; an order of 5% of a thin small cap's daily volume adds about 90 bp per side.
- **When the volume or volatility is unknown,** there is no cap and no impact charge, and the order's
  details say why; nothing is guessed.
- **A partly closed position** (an exit that hit the cap) stays open with the rest of the shares; the
  strategy sells the remainder on its next cycle while its exit reason still holds. The state
  snapshot's `paper_partial_exits` lists the pipeline's partly closed positions for the day.
- **Unknown company size.** When FMP has no market cap for the stock, even in its company profile, the
  fill is priced as a mid-size company, not as a mega-cap (the cheaper assumption it used before).
- `PAPER_FILL_MARKET_IMPACT_ENABLED=false` turns off the impact cost and the mid-size assumption.
  Backtests are not affected by any of this.

### Splits and dividends on paper positions

Once per ET session, before the cycle marks or trades the paper account, the daemon checks FMP for
stock splits and cash dividends on every symbol the paper account holds (every owner: main pipeline,
pilot, module and rule-arm sleeves) and applies the ones whose ex-date has come.

- **Splits:** a position held across the ex-date gets qty × ratio and its average price ÷ ratio (a
  4-for-1 turns 100 shares at $100 into 400 at $25), so its value and P&L don't jump. Shorts adjust the
  same way. Its entry ATR and any rule-study shadow legs move to the new share basis too.
- **Dividends:** a long held at the close before the ex-date earns shares × dividend; a short owes it.
  The amount shows as accrued in equity from the ex-date and moves into cash on FMP's pay date (the
  ex-date when FMP has none). It counts as that owner's income, not as a trade: no order, no closed
  trade, nothing toward the track record or Kelly sizing.
- Each action is applied once, however many cycles or restarts happen. When FMP can't be reached
  nothing is applied and the next cycle retries. A position bought on or after the ex-date is left alone.
- Who held the shares at the close before the ex-date is read from the order history, so a
  position closed since then still gets its dividend, and a late split also fixes it.
- If a split arrives late, after the position already traded, its trades since the ex-date are
  re-booked on the new share basis. If a stop sold only the pre-split share count, the remaining
  split shares come back as an open position.
- FMP lists spin-offs in the same feed as splits. A spin-off is never applied (the new company's
  shares aren't modelled); it is flagged for you instead.
- Left for you, flagged in the state snapshot and pushed once: a position with no recorded open
  time and no orders; a corrected trade that was already copied into the Kelly sizing ledger
  (corrected in the paper ledger only); a spin-off. Options are never adjusted.
- `PAPER_CORPORATE_ACTIONS_ENABLED` (default on) turns it off. Details:
  `docs/known_issues/paper_corporate_actions_2026_11.md`.

On the Rule Tests screen, a study that was re-based shows a banner with the re-base instant: arm A is the
no-caps control, each other arm changes one rule, and legs entered before that instant are excluded from
the read (their close reason reads "Voided (pre-re-base arm)").

### Start paper trading

1. No broker credentials are needed: the automated pipeline trades on the local FMP paper ledger (Alpaca was removed 2026-09-30).
2. Add to `.env`:
   ```
   ADVISORY_ONLY=false
   PAPER_TRADING=true
   PAPER_TRADING_START_DATE=2026-06-24
   ```
3. Run the pipeline:
   ```bash
   python3 main_orchestrator.py
   ```
4. Watch the Paper Broker screen in the web app — you should see paper orders and positions appear

### Automate daily runs

To run automatically every trading day, add a cron job:

```bash
# Run at 9:35 AM ET every weekday
35 9 * * 1-5 cd /Users/kevinlee/Desktop/Stockpy && python3 main_orchestrator.py >> logs/pipeline.log 2>&1
```

Or use `launchd` on macOS (more reliable than cron for Mac):

```xml
<!-- ~/Library/LaunchAgents/com.investyo.pipeline.plist -->
<key>StartCalendarInterval</key>
<dict>
    <key>Hour</key><integer>9</integer>
    <key>Minute</key><integer>35</integer>
    <key>Weekday</key><integer>1</integer>
</dict>
```

### Monitor while running

Open the web app's **Mission Control** screen (`/observability`) for regime, portfolio risk,
kill switch / circuit-breaker status, and recent risk-gate blocks, and the **Portfolio**
screen for live P&L and open positions — see [§12 The Observability Dashboard](#12-the-observability-dashboard).

### Strategy sleeves: every SPY timing strategy on paper

Besides the main pipeline's own trades, every variant of the SPY timing strategies
(RSI(2) dip buyer, 12-month trend following, MACD, Coppock, vol-targeted GARCH, RSI(14)
reversal, Sortino/drawdown, Aroon) paper-trades as its own **sleeve** in the same paper
account, tagged `"<pilot>/<variant>"` (for example `macd-trend/MACD_LongOnly`). Each sleeve
uses the exact position logic its backtest uses, set at the last completed daily close and
traded once during the next session; long/short variants open cash-collateralised paper
shorts. A sleeve starts with `FORWARD_TEST_SLEEVE_CASH` and grows or shrinks with its own
P&L; all sleeves together stay under `FORWARD_TEST_MAX_ACCOUNT_FRACTION` of the account, and
the main pipeline trades first each cycle. Turn them off with `FORWARD_TEST_ENABLED=false`.

Sleeves skip the risk gate's two regime vetoes (the HMM risk-off block and the macro kill
switch), because none of their backtests has one: with them, a risk-off reading would stop
every sleeve and the paper record would measure the veto instead of the strategy. The
global kill switch, the daily-loss limit, market hours and the order-rate limit still stop
them. Skipping the macro kill switch also means sleeves still trade when FRED macro data
is missing (the gate normally fails closed then); sleeves read only SPY prices, so that
block has nothing to protect for them. `FORWARD_TEST_SKIP_REGIME_GATES=false` gives sleeves the regime vetoes again. The main
pipeline's paper orders have their own switch, described next.

### Main pipeline paper orders and the regime vetoes

While `PAPER_PIPELINE_SKIP_REGIME_GATES` is on (the default since 2026-11-23), the main
pipeline's **paper** orders also skip the two regime vetoes, so the paper ledger measures the
signals instead of the regime filter:

- A BUY or STRONG BUY that the macro kill switch turned into HOLD is still a paper BUY candidate.
- The paper risk gate skips the HMM risk-off block and the macro kill switch.
- The regime multiplier no longer withholds or shrinks the paper probe/floor
  (`PAPER_PIPELINE_PROBE_WEIGHT`), and a BUY the regime multiplier sized below the probe gets the
  probe.

Some blocks still apply. When the FRED macro data is missing, the macro kill switch still blocks
paper BUYs, because that block is a missing-data fail-closed, not a regime opinion. The global
kill switch, daily-loss limit, market hours, order rate, portfolio gross and heat limits, and the
paper entry rules (daily cap, earnings blackout, run-up filter) also still apply. Each such entry's
trade journal record carries `regime_gates_skipped: true` with the HMM risk-off probability and the
kill-switch state at entry, so outcomes can be split by regime. The **advisory recommendations
and the Robinhood queue are unchanged**: they keep both vetoes. Set
`PAPER_PIPELINE_SKIP_REGIME_GATES=false` to give the paper pipeline the vetoes back.

Sleeve trades never count toward the paper track record (closed `main_pipeline` trades), never feed the main pipeline's Kelly
sizing or scoring Edge Ratio, and stay out of the main pipeline's risk checks. See them on
**Strategies → Report Card**: the *Paper sleeves* panel shows each sleeve's target, holding,
closed trades and realized P&L, and each Pilot's *Actual* column includes its sleeves' trades.
Its *Realized Sharpe* is annualized by the average holding period (as in *Paper outcomes*) and reads "—" when
no holding period is known.
The *Paper outcomes* panel above it shows what each strategy and each signal module actually earned in paper: a per-strategy table (win rate, expectancy, Sharpe proxy, P&L), a module leaderboard ranked by *excess vs control* (the random-entry control sleeve is the baseline a module must beat), and how well each module's score predicted the main pipeline's own trades. A cell reads "—" until it has the minimum number of closed trades, which the panel states; hover the dash for the reason.

### Minimum paper trading period

The preflight check requires **90 days** of continuous paper trading before going live. This is enforced via `PAPER_TRADING_START_DATE` in your `.env`.

### Check paper costs against your real fills

Paper results only predict real-money results if paper charges what real trades cost. The paper
broker fills at FMP's last trade price and then deducts `TieredCostModel`'s charge (half the bid-ask
spread for the stock's size tier, plus 5 bps for a market order, plus sell-side fees). This report
compares that charge with what your real Robinhood fills actually cost.

Run it on the Mac, where your real fills live (it reads them with a read-only database connection
and writes nothing except the report):

```bash
cd ~/path/to/stockpy
.venv/bin/python -m scripts.paper_cost_calibration --fetch --interval 1min \
    --out ~/Desktop/paper_cost_calibration.md
```

- `--fetch` downloads intraday bars and today's market caps from FMP (read-only). If your FMP plan
  refuses 1-minute bars, the fills come back as unmeasured with the reason. Try `--interval 5min`.
  Hourly bars are too coarse: most fills will be more than the 5-minute limit from a bar, so they
  stay unmeasured unless you raise `--max-reference-age-seconds`, which makes the numbers noisier.
- `--since 2026-10-01`, `--symbol AAPL` narrow the fills. `--order-type limit` prices the model
  without the market-order slippage (Robinhood does not record which type a fill was).
- `--market-caps caps.csv` (`symbol,market_cap`) replaces today's caps with your own, for example
  caps as of the fill dates.
- `--quotes-csv quotes.csv` (`symbol,timestamp,bid,ask`, UTC) uses the bid/ask midpoint as the
  reference when you have one. The platform does not store bid/ask history itself.

**How to read it.** *Realized* is how far each fill was from the reference price, in basis points,
with **positive meaning it cost you** (you bought above it or sold below it). *Model* is what paper
would have charged for the same order. Each bucket (size tier, buy/sell, regular/extended session,
order size) gets a verdict:

| Verdict | Meaning | What it implies for paper |
|---|---|---|
| model too cheap | real fills cost more than paper charges, and the gap is bigger than the noise | paper results are **optimistic** |
| model too expensive | real fills cost less | paper results are **pessimistic** |
| within noise | no difference the data can detect | nothing to change yet |
| too few fills (n=…) | fewer than 10 fills to compare | wait for more trades |
| no model figure | extended-hours fills with no stored bid/ask, or overnight fills | paper prices these at the live bid/ask, so there is nothing stored to compare with |

Read the per-tier and per-size rows, not only the "all fills" row. Errors in opposite directions
(too cheap for large caps, too expensive for small caps) can cancel out in the pooled row. Fills with
no usable reference price are listed at the end and left out. A reference price is never guessed.
The exact definitions are in `docs/architecture/execution.md` ("Paper cost calibration vs real
fills").

---

### The Experiments tab (Strategies, Experiments)

**Strategies, Experiments** (`/strategies/experiments`) is one leaderboard of every paper experiment next to its control:
the main pipeline, the module sleeves (against the seeded random control), the forward-test sleeves, the rule-study arms,
their shadow legs and the paper-lab arms. The All / Main / Lab / Shadow buttons filter by ledger. Nothing on this tab feeds the
paper track record or Kelly sizing; only the Main pipeline row is the track record, and the lab arms are a separate ledger.

Columns: **Closed / needed** is closed trades against the number the study needs; **Read ETA** is when the study's
pre-registered read is expected; **Expectancy** is the average return per closed trade; **vs control** is the difference to the
experiment's control arm; **Sharpe** is a rough per-trade ratio, not the validation harness's; **Status** is collecting,
ready, decided, adopted, rolled back, control, not started or unavailable. Click a row to open its detail panel: key numbers,
cumulative realized P&L against its control (closed trades only), an "Is the edge real?" checklist, partial-fill counts and the
newest 200 closed trades. Escape or the Close button closes it.

**The Scoreboard view (Strategies, Experiments, Scoreboard).** The Leaderboard / Scoreboard buttons at the top of the tab switch
between the per-sleeve table and the paper lab scoreboard (`/strategies/experiments?view=scoreboard`). The scoreboard lists
everything the platform is testing in six sections: the main pipeline (closed trades against the track-record target),
the forward-test sleeves (grouped by strategy), the module sleeves (with each module's latest skip reason and the M1 plan), the
rule studies S2 to S6 (including the queued ones), every paper lab study with the shared controls, and the
options, agent and forecast studies (O1, selling SPY options with no cash; A1, an AI agent's stock picks against the same candidates picked by score; F1 and F2, two
forecast studies). O1 and A1 also list days recorded, days missed and answers not used. Each row says
what it tests, its control, its status, its closed and open counts, and the date it becomes readable: a rule study's projected read
point (and its hard stop), a lab study's next planned fidelity or edge read, M1's read day. Each section also shows the setting that
switches that kind on (read only here; the paper lab, options and agent switches are on Settings, Paper Broker). The scoreboard re-uses the Leaderboard's and Rule Tests' numbers
and obeys the same no-peek rule: rule-study, lab, options, agent and forecast rows show counts and status only (realized P&L is "—" with the reason), a
verdict appears only from a frozen read, and module-sleeve P&L stays hidden until M1's read is frozen. A section whose source
cannot be read says so and shows no rows; unknown counts are "—", never 0.

**Backtest result (paper lab rows).** Once a lab study's backtest is final, its row shows it: *Passed*, *Not passed*,
*Waiting on a check* or *No answer* (the finished test could not measure it), the yearly gap against its control in one sentence, and under "Checks met" each condition with its numbers.
Passing needs all of them: both arms clear the quality gate, the idea beats its control (one-sided p below 0.05; 0.0167 for L17), it survives the
correction for testing many ideas (Holm), and it beats 90% of random strategies (L2 also has its own forecast-skill gate). The last two use the newest line of the lab's
guard log, because the copy saved with a result can predate the other studies of its family. L9 is the luck benchmark and can
neither pass nor fail. *Not passed* means the idea is not proven (the study files say "inconclusive"), not that it is disproven.
A pass is not proof either: the test uses companies that exist today, which flatters the past (survivorship bias; for L4, whose
funds were picked with hindsight, the gap itself is flattered and the row says so). Where a study also trades on paper, that
comparison has to confirm it and stays hidden until its own read date. A study that will never be read (closed, or stopped by
its data check) says why.

**The Testing health strip.** Above the Leaderboard / Scoreboard buttons, four tiles say whether the testing machinery itself is
running (Today shows the same strip, minus the track record, as its "Testing health" card):

- **Nightly CI**: the last nightly full-suite run (RUNBOOK §5.1b). Green "Passed", red "Failed" with the failing steps, or an
  amber "!" "Deferred (nothing ran)" when the Mac had no free memory that night; a deferred run is never green. A pass older than
  a day and a half is amber too (is the timer still running?). "A run is in progress" appears while tonight's run is going.
- **Track record**: closed main-pipeline paper trades against the target, open positions and the projected Kelly sample date.
- **Lab scheduler**: the paper lab scheduler's last pass (RUNBOOK §3.25): how many studies are waiting, held or failed, and a
  line for each held read, error or paused lab sleeve. It never shows a lab result; a paused sleeve's reason is on the
  Scoreboard and in the push.
- **Batch review**: the newest batch review (its number and date, findings raised and listed, and how many are still open). The
  open count shows "—" until the review doc carries a machine-readable footer.

A grey "?" means the source could not be read (the reason is under it), never that all is well. Under the tiles, the last
cycle's experiment steps (rule shadow, forward test, module sleeves, rule-arm sleeves, lab sleeves) show ran, skipped or failed.

**Why a value is "—".** The platform shows a dash, never a zero, when it could not measure something: too few closed trades,
a control that has not traded, a source that failed to load (a notice names it), or fill impact that is not recorded per order yet.

**The no-peek rule.** For the rule-study arms and their shadow legs, and for the lab arms, you see only counts (how many entries
and closed trades) until the study's read is frozen. Expectancy, win rate and vs control stay "—" with a reason, and the detail
panel shows no trades or curve for them. That is deliberate: reading results early and stopping or changing a study when it
looks good is how an edge gets invented. Once the read is frozen the numbers appear, and the status becomes decided, adopted or
rolled back.


## 12. The Observability Dashboard

The platform's observability surface is the web app's **Mission Control** screen
(`/observability`). The old standalone `observability/dashboard.py` app and the Streamlit
desktop app's Observability tab are both gone (the desktop app was deleted in 2026-09).

Mission Control loads everything in one `GET /observability/summary` call. The sections
past the attention strip, portfolio risk, and equity chart are collapsed under a
"Background telemetry" disclosure.

### What you'll see

| Section | What it shows |
|-------|--------------|
| Attention strip (top) | Items that need action: circuit-breaker trips, portfolio heat over limit, risk-gate blocks, sizing-cap escalations, a heartbeat older than 120 s, the macro gate being off. Shows "All clear" when nothing qualifies. |
| Control · Macro regime gate | Toggle for `MACRO_REGIME_GATE_ENABLED`, plus regime, VIX, Sahm Rule, HY OAS, 10Y-2Y, HMM risk-on probability, and the snapshot's macro kill verdict (tripped / clear / unknown) |
| Portfolio risk | Sharpe, Calmar, drawdown and CAGR of the total account value (deposits and withdrawals count as gains and losses, so this is not investment performance), plus portfolio heat |
| Equity & drawdown | Equity curve and drawdown |
| Data integrity | Point-in-time fundamentals coverage and a one-symbol audit (see below) |
| Forecast skill / Forecast skill by symbol | Portfolio-wide and per-symbol forecast reliability and weights |
| Circuit breakers | Kill switch + risk-gate block counts |
| Risk gate block log | Recent blocked orders (`output/risk_gate_blocks.jsonl`) and which check blocked them |
| System telemetry | Host and process resource usage |
| Data latency | Per-symbol fetch latency (needs `MARKET_DATA_LATENCY_TRACKING_ENABLED=true`) |
| Sizing cap-event audit trail | Sizing guardrail cap events |
| Heartbeat | Current orchestrator heartbeat age (`output/heartbeat.txt`) |
| Strategy P&L | Realized P&L by strategy |
| Logs | Tail of `logs/investyo.log` |

Account holdings and P&L (equity, buying power, per-position unrealized P&L) are on the
**Portfolio** screen.

The Portfolio screen's holdings read the same Robinhood snapshot the advisory
report uses — it is the source of truth for account state (holdings, cost
basis, dividends, equity) and never contains credentials.

**Note on the paths in the table above:** `output/...` and `logs/...` are shown as short-hand
file names — as of `settings.LOCAL_DATA_ROOT` (2026-08), they actually live under
`$LOCAL_DATA_ROOT` (default `~/.stockpy_local/`), OUTSIDE the git checkout. See `docs/architecture/data-layer.md`'s `settings.LOCAL_DATA_ROOT`
subsection for the exact per-subfolder layout.

### Reading the risk card (VaR / ES) on Portfolio

The **Risk (VaR / ES)** card on Portfolio says how much the positions you hold now could lose in one
day. It is judged from each position's own stored daily returns (the last 252 trading days).

- **VaR** at 95 % is the one-day loss that only the worst 5 % of past days went beyond: on about 19
  days out of 20, a day's loss should be smaller. Switch to 99 % to see the rarer, deeper loss.
- **ES** (Expected Shortfall) is the average loss on the days that went past VaR. VaR leaves out
  how bad the bad days get; ES answers that. ES is always at least as large as VaR.
- **Coverage** ("Measured $10,000 of $11,500 held") says how much of the account the dollar figures
  describe. A position without enough stored history is listed under **Not measured** with its
  reason, never counted as a zero loss.
- A **partial bar** note means the newest stored bar is a day still in progress, so its last return
  is incomplete. An **old bars** note means that symbol's price history is not current.
- **Cached** means the figures are a recent server-side result (the server keeps one for a few
  minutes). The footer also shows the age of the account snapshot the positions came from. The
  **Account snapshot** strip at the top of Portfolio warns when that snapshot is older than 20 h.
  Refresh it from Settings → Brokers.
- When the card says "Portfolio VaR/ES not measured", it gives the reason (for example, no stored
  account snapshot yet). It shows no number in that case.

### Data integrity: the point-in-time audit (Mission Control)

A backtest is honest only if it used fundamentals the market could already see on each day. The
**Data integrity** card on Mission Control counts the cached fundamentals rows per symbol. Rows with
a report date can be checked; undated rows cannot.

To audit one symbol, pick which cached row to check, enter the symbol with a decision date
(YYYY-MM-DD) and press **Check**:

- **Newest row** (the default) checks the latest cached row. For a past decision date that row
  usually carries a later report, so it can FAIL even when the data held back then was fine.
- **Row on that date** checks the row that was current on the decision date: the newest row cached
  on or before it. Rows cached later never affect this answer. A FAIL here means a row the
  platform already held on that day carried a report dated after it, which is a real data problem.

The result names the row it checked ("checked the row cached on …"). Verdicts:

- **PASS**: that row's report date is on or before the decision date, and the row was filed or cached by
  that day. A quarter that has ended is not enough: results come out weeks later.
- **FAIL — lookahead**: the report came out after that day, so using it then would be lookahead.
- **Can't verify** (UNVERIFIABLE): there is no cached row (in "Row on that date": none cached on
  or before that day), no report date to compare, or nothing showing the numbers were out by then. This is
  not a pass.

The audit is offline: it reads only what is already cached and fetches nothing. The MCP tool
`run_pit_audit` takes the same choice (`mode="latest"` or `mode="as_of"`).

### Agentic holdings (Agent tab)

The **Agentic holdings** section on the Agent tab shows the Agentic account's positions as the
`rh-*` agents last saved them (`OUTPUT_DIR/agentic/agentic_holdings.json`). It shows when they were
saved and how old the file is. **Stale** means the file has reached the age limit shown. **Daemon
uses this file** / **Daemon ignores this file** says whether the daemon still folds these
positions into the tracked universe. A greyed-out row is one the daemon skips. The reason is in
the last column, for example "no average_cost". To refresh the file, run an agentic cycle.

### The Diagnostics bench (Research, Diagnostics)

**Research, Diagnostics Bench** (`/research/diagnostics`) answers "can I trust these numbers?" with one card per read-only
check, in three groups. It changes nothing; it only reads.

- **Track record:** *Independent bets* (how many independent bets the closed trades really are once trades entered on the
  same session count as one) and *Record integrity* (did synthetic cycles or leaked test runs leave rows in the live record).
- **Signals:** *Signal influence* (how much each module moves the composite score beyond its weight), *Sleeve vs panel IC* (does
  each module's paper sleeve agree with its cross-sectional IC), *IC coverage* (which modules have a measured IC and on how
  many days), *Forecast honest N* (how many independent outcomes back each horizon's numbers).
- **Costs:** *Paper cost calibration* (does the paper cost model charge what real Robinhood fills cost), *V3X tail attribution*
  (where the V3X replay's left tail comes from) and *Partial fills* (how often the participation cap cuts a paper order short).

Each card shows a headline (label, value, unit), the sample behind it (n, and the effective n when trades are clustered) and,
where the check itself states a verdict, a good / warning / bad marker with words next to the colour. A value is "—" when it
could not be measured; the card says why. Computed cards are cached for five minutes, so a refresh right away shows the same
numbers (the card says "cached").

Three cards, *Record integrity*, *Paper cost calibration* and *V3X tail attribution*, read a file a script produces. Until you
run it the card says "Not produced yet" and shows the exact command with a copy button; an artifact older than seven days is still
shown, with its age. The commands are in `docs/RUNBOOK.md` section 3.24.


### Staleness warning

If the orchestrator heartbeat (`output/heartbeat.txt`) is older than 120 s, Mission Control's
Heartbeat section shows a stale status and the attention strip lists it. Only a standalone
`python3 main_orchestrator.py` run writes that file; the persistent daemon never does, so under
a daemon deployment the section reads "No heartbeat" — use the Pipeline screen for daemon
liveness instead.

---

## 13. Preflight Check — Are You Ready to Go Live?

```bash
python scripts/preflight_check.py
```

Runs 27 checks total. Behaviour depends on `ADVISORY_ONLY`:

* **`ADVISORY_ONLY=true` (default)**: six checks are automatically skipped
  (shown as PASS with a per-check advisory-mode note): three broker-stack checks
  (`paper_trading_mode`, `dry_run_disabled`, `paper_trading_duration`) and
  three runtime-state checks that are false-positives for advisory runs
  (`heartbeat_fresh`, `validation_reports`, `no_unexpected_risk_blocks`).
  `advisory_only_active` always passes loudly, and `robinhood_execution_mode` /
  `state_snapshot_fresh` are **never** auto-skipped (see below — they're the
  advisory-relevant liveness/safety checks). Exit 0 when the remaining checks pass.
* **`ADVISORY_ONLY=false`**: all 27 checks run. Exit 0 only when ALL pass (required
  before going live).

| Check | Advisory skip? | Passes when | How to fix a failure |
|-------|:--------------:|------------|---------------------|
| `fred_key_configured` | No | `FRED_API_KEY` is set | Add key to `.env` |
| `key_rotation_recent` | No | `FRED_KEY_ROTATED_DATE` set and within 90 days — warning only, never blocking | Set `FRED_KEY_ROTATED_DATE=YYYY-MM-DD` in `.env` when you rotate |
| `advisory_only_active` | No | Always — PASS-loud when `true`, PASS-with-warning when `false` | Set `ADVISORY_ONLY=true` to return to advisory mode |
| `robinhood_execution_mode` | No | `ROBINHOOD_EXECUTION_MODE` is `off`/`review` (always passes), or `live` with a positive `ROBINHOOD_MAX_NOTIONAL_PER_ORDER` — independent of `ADVISORY_ONLY` since the Robinhood bridge is orthogonal to the paper-broker quarantine | Set `ROBINHOOD_MAX_NOTIONAL_PER_ORDER` to a per-order dollar cap before setting `ROBINHOOD_EXECUTION_MODE=live` |
| `macro_regime_gate_enabled` | No | `MACRO_REGIME_GATE_ENABLED=true` (blocks in live mode when off) | Set `MACRO_REGIME_GATE_ENABLED=true` in `.env` |
| `paper_trading_mode` | **Yes** | `PAPER_TRADING=true` — warning only (renamed from `alpaca_paper_mode`) | Change to `false` only when ready to go live (the automated pipeline then places no orders) |
| `live_order_routing` | No | Always — plain PASS in paper/advisory mode; PASS-with-warning when going live (`PAPER_TRADING=false`, `ADVISORY_ONLY=false`), because the automated pipeline then places no orders and real trades go only through the Robinhood queue | Nothing to fix — it is a posture reminder |
| `dry_run_disabled` | **Yes** | `DRY_RUN=false` | Set `DRY_RUN=false` in `.env` |
| `env_not_committed` | No | `.env` is not tracked by git | Add `.env` to `.gitignore` (already done in this repo) |
| `kill_switch_inactive` | No | No `output/KILL_SWITCH` file exists | Run `python -m execution.kill_switch --deactivate` |
| `state_snapshot_fresh` | No | `output/state_snapshot.json` is < 2 hours old (written by `main_orchestrator.py` / the daemon — the liveness indicator, so never skipped even in advisory mode) | Trigger a daemon cycle (`POST /run`) or run `python3 main_orchestrator.py` to regenerate it |
| `heartbeat_fresh` | **Yes** | `output/heartbeat.txt` is < 2 hours old (written by `main_orchestrator.py` only) | Run `python3 main_orchestrator.py` to generate it |
| `db_exists` | No | `quant_platform.db` exists and is non-empty | Run `python3 database_setup.py` |
| `paper_trading_duration` | **Yes** | ≥ 90 days since `PAPER_TRADING_START_DATE` | Wait — this is intentional; set your start date when you begin |
| `validation_reports` | **Yes** | The strategy that places orders, `main_pipeline`: the live paper-rules settings match a pre-registered replay variant, `reports/paper_rules_family_validation_summary.json` is deployable and dated within 30 days, **and** that variant passes on its own (family-deflated DSR, Sharpe, MaxDD). A missing/stale report, an unmatched config or a registry without `paper_rules_family` FAILs | Run `python -m scripts.refresh_validations --strategies paper_rules_family`. If the live variant honestly fails, the fix is a config/strategy decision, not a re-run — see RUNBOOK §3.4 |
| `validation_reports_research` | No (warning) | Every other registered strategy's report (research candidates, control variants) is deployable and fresh, listed by name; also names the order sources with no validation owner (Robinhood queue, flatten, MCP) | Stale/missing → `python -m scripts.refresh_validations --strategies <name>`; an honest `deployable=False` needs no action |
| `no_unexpected_risk_blocks` | **Yes** | No `minimum_validation` blocks in last 24 h | These only occur with `RISK_GATE_VALIDATION_OWNER_ENABLED=true` while `main_pipeline`'s live variant fails; `validation_reports` shows why |

### JSON output (for automation)

```bash
python scripts/preflight_check.py --json
```

Returns a JSON array suitable for parsing in CI or monitoring scripts.

### Skipping checks

```bash
python scripts/preflight_check.py --skip paper_trading_duration heartbeat_fresh
```

Useful during development when you know certain checks will fail. Do not skip checks when actually going live.

---

## 14. Setting Up Alerts

The platform has **two independent alert layers**: push notifications to your phone via ntfy.sh (new, from `alerting.py`) and channel-based alerts for operational events (Discord/Slack/email/file, from `observability/alerts.py`). Both are fully optional — the app runs without either.

---

### Phone push notifications — ntfy.sh (alerting.py)

ntfy.sh is a free, open-source push-notification service with native iOS and Android apps. No account is required for public topics.

#### Setup (5 minutes)

1. Install the **ntfy** app on your phone — search "ntfy" on the App Store or Google Play.
2. Choose a topic name that is **long and random** (it acts as your password — anyone who knows it can see your notifications). Example: `investyo-kml-x9f2q7`.
3. In the ntfy app, tap **Subscribe to topic** → enter your topic name.
4. Add to `.env` (the key is `ALERT_NTFY_TOPIC`; a bare `NTFY_TOPIC` line is ignored):
   ```
   ALERT_NTFY_TOPIC=investyo-kml-x9f2q7
   ```

#### What gets sent

| Event | Priority | When |
|-------|----------|------|
| ⚠ Errors Detected | **HIGH** (always makes a sound) | Any symbol-level pipeline failure |
| ✓ Refresh Complete | Default | At most once per US/Eastern day (not per cycle) |

The error notification lists which symbols failed and at which pipeline stage. The "refresh complete" notification includes the full run summary (BUY/SELL/HOLD counts, top 3 recommendations, duration).

**Daemon** (`ORCHESTRATOR_INTERVAL_SECONDS`): the "refresh complete" notification fires at most once per ET day, not once per cycle. Error notifications fire every cycle where errors occur. The daemon sends these only with `DAEMON_AGENTIC_QUEUE_MODE=primary`; in `off` or `shadow` it sends none.

#### Watch alerts and their LLM commentary

When `LLM_COMMENTARY_ENABLED` is on and the alert provider (`LLM_COMMENTARY_ALERT_PROVIDER`) has a key, each symbol-watch alert can carry a short commentary line under the alert text. The daemon does not wait for it: the alerts are queued and a background thread fetches the commentary and sends them, in their original order, a few seconds after the cycle step finishes. An alert whose commentary is late or fails is sent as the template text alone, never dropped or held. Settings: `LLM_COMMENTARY_ALERT_CLAUDE_MODEL` (the Claude model for alerts only; a cheaper Haiku-tier model by default, ignored by Gemini), `LLM_COMMENTARY_ALERT_BACKGROUND` (default on; off sends alerts serially inside the cycle as before), `LLM_COMMENTARY_ALERT_MAX_CONCURRENCY` and `LLM_COMMENTARY_ALERT_BATCH_DEADLINE_SECONDS`. The log line `Watch alerts sent: N (C with commentary, T template-only: D deadline, F failed), Xs` summarises each batch. On daemon shutdown still-queued alerts are sent as template text within the shutdown budget. Queued alerts are also written to `output/watch_alert_outbox.json` before they are queued and removed one by one after each push, because a watch rule fires only on an edge and the watch state is saved as soon as the batch is queued: if the daemon stops (restart, deploy, crash) before the push, the next start replays what is left once the Control API is up (so a second daemon instance never touches it), from a `WatchAlertOutboxReplay` thread, as template text (no LLM) titled `[Delayed] ...` with a first line `(Delayed: queued <time> ET; not sent before the daemon stopped)` so a late alert is never read as fresh. An entry older than `WATCH_ALERT_OUTBOX_MAX_AGE_HOURS` (default 24) is dropped with a WARNING instead of sent (`0` drops every leftover at start), a failed push during replay keeps the entry and is retried twice (30 s, 60 s) then left for the next start, a malformed entry is dropped with a WARNING, and an unreadable file is kept aside as `watch_alert_outbox.json.corrupt-<stamp>`. Delivery is at-least-once: a stop between the ntfy push and the removal resends that one alert, marked Delayed. If the outbox cannot be written the alert is still queued and sent (WARNING: lost if the daemon stops first). A push that fails while the daemon is running (ntfy down, a network error) also stays in the outbox when `ALERT_NTFY_TOPIC` is set (since 2026-12-18): the batch logs a WARNING, and the next cycle's symbol-watch step sends it again as `[Delayed] ...` with a first line `(Delayed: queued <time> ET; the first push failed)`, once per cycle until it goes out or becomes older than `WATCH_ALERT_OUTBOX_MAX_AGE_HOURS` (then dropped with a WARNING naming it). The log line `Watch alert retry: S sent, F still failing (kept), E expired` summarises each retry. Only that daemon's own failures are retried this way; if it stops first, the next start's replay sends them.

#### Without NTFY_TOPIC

When `ALERT_NTFY_TOPIC` is unset `notify()` is a silent no-op — the app runs identically. Only the rotating log file (`logs/investyo.log`, under `$LOCAL_DATA_ROOT` — see below) is written.

---

### Log file (always-on, no config needed)

`logs/investyo.log` is created automatically on first run. As of `settings.LOCAL_DATA_ROOT`
(2026-08) it lives at `$LOCAL_DATA_ROOT/logs/investyo.log` (default
`~/.stockpy_local/logs/investyo.log`), OUTSIDE the git checkout, not at the repo root — see
`docs/architecture/data-layer.md`. It rotates at 10 MB and keeps 5 backups (≈50 MB max). The format is:

```
2026-06-25 09:35:01  INFO      InvestYo.main — Evaluating 12 symbols...
2026-06-25 09:35:08  WARNING   InvestYo.main — Advisory failed for TSLA: TimeoutError
2026-06-25 09:35:09  INFO      InvestYo.main —
InvestYo Run — 2026-06-25 09:35:01 UTC  (8.4 s)
Universe: 12 evaluated  (11 OK, 1 error)
Signals : BUY=4  HOLD=6  SELL=1
Errors  : 1  (TSLA @ advisory_evaluate)
── Top 3 actionable ──────────────────────────────────
  1. BUY  AAPL     conviction=0.82  pos=4.5%  "Strong momentum..."
```

---

### Operational event alerts — Discord (easiest)

1. In Discord: open a channel → Edit Channel → Integrations → Webhooks → New Webhook → Copy URL
2. Add to `.env`:
   ```
   DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
   ```

### Slack

1. In Slack: go to api.slack.com/apps → Create App → Incoming Webhooks → Add New Webhook to Workspace → Copy URL
2. Add to `.env`:
   ```
   SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...
   ```

### Alert log file (always-on audit trail)

```
ALERT_FILE_PATH=~/.stockpy_local/logs/alerts.jsonl
```

Every alert is appended as a JSON line. Useful for post-incident review. `ALERT_FILE_PATH` is
operator-supplied and can point anywhere, but `$LOCAL_DATA_ROOT/logs/` (default
`~/.stockpy_local/logs/`) keeps it alongside `investyo.log` rather than inside the repo checkout.

### Email

```
ALERT_EMAIL_FROM=alerts@yourdomain.com
ALERT_EMAIL_TO=you@email.com
ALERT_SMTP_HOST=smtp.gmail.com
ALERT_SMTP_PORT=587
ALERT_SMTP_USER=alerts@yourdomain.com
ALERT_SMTP_PASSWORD=your_app_password
```

For Gmail: use an App Password (not your main password). Google account → Security → 2-Step Verification → App Passwords.

### Alert severity levels

| Level | Examples |
|-------|---------|
| **CRITICAL** | Kill switch activated, broker position drift detected, broker connection lost, missing/invalid validation report |
| **WARNING** | Portfolio heat > 5%, correlation concentration, large fill slippage vs model cost |
| **INFO** | Order filled, daily rebalance complete, end-of-day summary |

---

## 15. The Kill Switch / Pause Gate

In **advisory mode** (`ADVISORY_ONLY=true`) the kill switch sentinel (`output/KILL_SWITCH`)
repurposes as a **pause-recommendations gate**: when the file exists, the daemon cycle
(`main_orchestrator._main_body()`; formerly also `main.run_once()`) logs `"Advisory paused by kill-switch sentinel — skipping evaluation cycle"` and returns
an empty RunResult for that cycle.  `main_orchestrator._main_body()` returns immediately
before `run_pipeline()` so the last written `state_snapshot.json` and HTML report are
preserved.  No broker interaction exists to halt — this is purely a signal-generation pause.

In **live-execution mode** (`ADVISORY_ONLY=false`) the sentinel also causes `OrderManager`
to raise `KillSwitchActiveError` before any order reaches the broker.

### Check status

```bash
python -m execution.kill_switch --status
```

### Activate (pause advisory / block live orders)

```bash
python -m execution.kill_switch --activate --reason "investigating anomaly"
```

In advisory mode: next pipeline run skips evaluation and logs the pause reason.
In live mode: `OrderManager` raises `KillSwitchActiveError` before any order. The pipeline
continues to run and produce signals — only order submission is blocked.

The web app's Settings → General screen also has a pause/resume toggle for the same
sentinel (resume is disabled there while `ADVISORY_ONLY=false`; resume at the console).

### Deactivate (resume)

```bash
python -m execution.kill_switch --deactivate
```

### How it works

The kill switch is a file: `output/KILL_SWITCH`. Its presence = active. The platform
checks for file existence on every evaluation or order attempt — no database, no network
call, no race condition. To activate from code:

```python
from execution.kill_switch import GlobalKillSwitch
ks = GlobalKillSwitch()
ks.activate("VIX spiked above 45")
```

### Automatic kill switch (live mode only)

In live-execution mode, the platform auto-fires the kill switch when the macro regime
becomes extreme. You don't need to trigger this manually — it fires when:

- `vix > 30` AND `sahm_rule >= 0.5` (base condition), OR
- The regime is RECESSION AND HMM agrees risk-off > 70% AND `vix > 25` OR `sahm >= 0.3`
  (faster trigger with HMM agreement)

In advisory mode, this auto-fire has no practical effect (no orders to block) but the
sentinel is still written so the web app's kill-switch banner activates and the operator is alerted.

### Macro-triggered advisory gating (independent of the kill switch)

Even when the kill switch is **not** active, the advisory engine applies conservative
overrides when macro conditions deteriorate.  These are applied per-symbol inside
`engine/advisory.evaluate()` before the holding-aware overlay:

| Condition | Effect on advisory signal |
|---|---|
| `market_regime = RECESSION` or `CREDIT EVENT` | Hard gate: all BUY / STRONG BUY → HOLD |
| `VIX > 30` OR `Sahm Rule ≥ 0.5` | Soft gate: composite score penalised by `ADVISORY_MACRO_SCORE_PENALTY` pts (default 10; always 25 when `HMM_REGIME_GATE_MODE=block`) |
| Finance / Financial Services / Real Estate sector AND yield curve inverted (`< 0`) OR HY OAS > 6% | Sector veto: BUY → HOLD for structurally exposed sectors |

When a gate fires, the advisory rationale explains the override (e.g. "Macro regime is
RECESSION: systemic risk gate halts fresh equity allocations").  Existing holders may
still receive a SELL from the loss-cut rule even when a macro gate is active — the gate
only suppresses *new* BUY allocations.

---

## 16. Adding Tickers or Changing the Universe

### Universe Transparency Screen

The **Universe Transparency** screen (under Operations → Universe Transparency) allows you to inspect the operational status of your tracked tickers. The top-line metrics show a three-number distinction:
- **Tracked universe**: The total number of symbols processed.
- **Forecast-covered**: Symbols with enough history for price projections.
- **Full coverage**: Symbols with both quotes and fundamentals.

If a symbol is not currently tracked and you want to look it up, you can use the **Symbol Screener** to search the wider market.

### Explain This Ticker

On the Universe Transparency screen (and other ticker lists), you can click the **ⓘ button** next to any symbol to open the **Explain This Ticker** slide-over drawer. This drawer breaks down exactly why a symbol is tracked (e.g., held in your account, on a watchlist, or from the fallback sheet), its current data coverage, and if it is being automatically dropped due to consecutive bad rating cycles.

### Reading the Search Attention screen

The **Search Attention** screen (`/research/trends`, under Research) shows how much people are searching Google for each ticker, and lets you audit how that number was built. It is read-only: it displays what the daemon has already saved and never calls Google itself.

**Why it looks the way it does.** Google Trends only returns a short window per request, and it scales each window so its busiest day is 100. Two windows therefore disagree about the level. The platform downloads several *overlapping* windows, measures how the shared days compare, rescales each window to match the one before it, and joins them into one long series (this is *overlap stitching*). ASVI (Abnormal Search Volume Index) then compares each day with that term's own recent normal: above 0 means more attention than usual, below 0 means less.

**Picking a term.** The list on the left (or top, on a phone) shows every term with data: when it was last downloaded, how old that is (marked stale once it is well past the refresh interval), how many stitched days it has, and its latest ASVI. A coverage line says how many tracked symbols have data. Choose a term to load it.

**What each part shows**

- **Raw windows** - one line per downloaded window, exactly as Google returned it, each on its own 0-100 scale. The windows overlap by a few days. Expect the lines to sit at different heights; that is the problem stitching solves.
- **Seams table** - one row per join between windows. It lists the overlap dates, the sum of the overlap in each side, the *applied factor* (the multiplier actually used to rescale the new window) and the *pair factor* (a diagnostic: the ratio from just the two neighbouring raw windows). A large gap between the two factors means earlier corrections changed this seam. A *degenerate* seam means the overlap was zero or nearly so, so no honest ratio exists; the row shows dashes instead of a made-up number.
- **Stitched chart** - the rescaled windows drawn together, with the final stitched series on top and the seams marked. If the stitch worked, the rescaled windows line up across each overlap.
- **ASVI chart** - the attention score over time. The first days have no baseline yet and are left blank on purpose. The length of the baseline is shown on the screen.
- **Honesty strip** - the facts you need to trust the rest: whether refresh is enabled, the latest download attempt and its result, the age of the last complete download, and the recompute check below.

**Statuses**

| Status | Meaning |
|---|---|
| `ok` | A complete download exists and its stitched series is saved. Everything above is shown. |
| `stitched_only` | A stitched series is saved but no complete download is on record (for example the raw rows were pruned). The stitched chart and ASVI show; raw windows and seams do not. |
| `partial_only` | Only incomplete downloads exist (some windows failed, often a rate limit) and nothing was stitched. Nothing is charted, and the reason says why. |
| `no_data` | Nothing has been downloaded for this term yet. Refresh is on, so it will be fetched in a later pass. |
| `disabled` | Nothing is stored and the Trends refresh switch is off. |
| `error` | Reading the saved data failed. The reason names the kind of error only. The rest of the app is unaffected. |

**The recompute check.** For an `ok` term the screen re-runs the stitch from the saved raw windows and compares it day by day with the stitched series stored in the database. "Matches" means the same dates and values equal to within a rounding error, so what you see is exactly what the signal consumes. A mismatch means the stored series came from a different download than the latest complete one, or the stitching code changed since it was saved. It is a warning to look closer, not proof the numbers are wrong; the next complete download for the term replaces the stored series and normally clears it.

**Incremental updates.** With `GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED` on (the default), most refreshes download only the newest window (one request instead of six) and rescale it onto the stored series; a full download still runs every one to two weeks (`GOOGLE_TRENDS_FULL_REFRESH_DAYS`). On such a term the batch status reads `1/1 windows, incremental`, and a blue notice says how many incremental updates there have been since the last full download, the factor the newest window was rescaled by, and how many days it shared with the stored series. The raw windows and seams are still those of the last full download, and the recompute check covers only the days before the first incremental update (the updates replaced the newer days on purpose). The latest ASVI is computed entirely inside the newest window, so the rescale factor does not change it.

**Two things that look like bugs but are not**

- *The newest point is yesterday, not today.* Google reports the current day while it is still accumulating, so it is biased low; the downloader drops those *partial day* rows.
- *Two downloads disagree by a few points.* Google answers from a random sample of its logs (*sampling noise*). On the operator's own database one complete day came back as 78, 79, 80 and 81 across four downloads. Read sustained moves, not single-point wiggles.

### In `.env` (simplest)

```
DEFAULT_TICKERS=["AAPL","MSFT","GOOGL","AMZN","META","NVDA","TSLA","JPM","JNJ","XOM"]
```

### Running a backtest on the S&P 500 universe

The `universe_engine.py` module can reconstruct the S&P 500's historical constituents (point-in-time, to avoid survivorship bias):

```python
from universe_engine import UniverseEngine
ue = UniverseEngine()
universe = ue.get_universe(as_of_date="2020-01-01")  # constituents as of that date
print(f"Survivorship bias estimate: {ue.survivorship_bias_warning()}")
```

### Pair trading universe

For pairs trading, pick tickers that are economically related (same sector, similar business). `price_df` holds one column of daily closes per ticker; the screen tests every pair on log prices:

```python
from pairs.cointegration import find_cointegrated_pairs
for pair in find_cointegrated_pairs(price_df):
    # half_life = days for half the spread to close (kept only between 5 and 60)
    # adjusted_p_value = corrected for how many pairs were tested (kept at 0.05 or below)
    print(pair.ticker1, pair.ticker2, pair.half_life, pair.adjusted_p_value)
```

Then get the signal for one pair:

```python
from signals.pairs_trading import generate_pairs_signals
signals = generate_pairs_signals(price_df["XOM"], price_df["CVX"])
```

- **You need at least 500 daily bars (about two years).** With fewer, the z-score is blank and the position stays 0.
- `spread` is in log units: 0.01 is about 1%, not one dollar.
- `beta` is dollars of the second ticker per dollar of the first.
- An empty screen is normal. The more tickers you test at once, the stronger the evidence each pair needs.

---

## 17. Adjusting Signal Weights

The final score for each ticker is a weighted sum of the registered signal modules (the table below lists the core ones; `settings.SIGNAL_WEIGHTS` is the full list). Weights are set in `settings.py` (or overridden in `.env` as a JSON dict via `SIGNAL_WEIGHTS`).

### Current weights and what each module measures

| Module | Default weight | What it measures |
|--------|----------------|-----------------|
| `macro_regime` | 45.0 | Is the macro environment supportive? (highest weight — regime gates everything) |
| `edge_garch` | 35.0 | Mathematical edge ratio and GARCH tail-risk volatility |
| `dividend_quality` | 25.0 | Dividend history, payout ratio, yield stability |
| `rsi_extremes` | 20.0 | RSI overbought/oversold extremes |
| `graham_value` | 15.0 | Price vs Benjamin Graham intrinsic value |
| `macd_momentum` | 15.0 | MACD crossover momentum |
| `aroon_trend` | 15.0 | Aroon oscillator trend strength |
| `timeseries_momentum` | 15.0 | 12-month time-series momentum (Moskowitz/Ooi/Pedersen) |
| `cross_sectional_momentum` | 15.0 | 12-1 month cross-sectional rank vs peers (Jegadeesh-Titman) |
| `multifactor` | 15.0 | Fama-French: Value, Quality, Low-Vol, Size composite |
| `forecast_alignment` | 10.0 | Do ARIMA/Monte Carlo/HW/Prophet agree on direction? |
| `relative_strength` | 10.0 | Price strength vs SPY |
| `sortino_drawdown` | 10.0 | Sortino ratio and drawdown penalty |
| `rsi2_mean_reversion` | 10.0 | RSI(2) short-term mean reversion (Connors) — suppressed in RECESSION/VIX>30 |
| `regime_multiplier` | 0.0 | **Always 0** — this module only scales Kelly Target, never contributes to the score |

### To adjust weights

In `.env`:

```
SIGNAL_WEIGHTS={"macro_regime": 50.0, "edge_garch": 40.0, "graham_value": 20.0, ...}
```

You must include all modules in the dict (or it falls back to the defaults). The score is the sum of `(module_score × weight)` across all active modules — modules suppressed by `is_active_in_regime()` contribute nothing that cycle.

---

## 18. Google Sheets Integration (Legacy)

**Retired in step 4e (2026-09).** The Pilots PWA (`webapp/`) is the platform's only
frontend, and nothing reads or writes the Google Sheet anymore. After step 4e, `main.py` (now
archived) had no Sheet write path and no Sheet2-column-A universe fallback (see
[Section 4](#4-choosing-your-ticker-universe)).

The old code (`reporting/sheet_publisher.py`, `reporting/sheets_client.py`) was moved
to `legacy/reporting/` rather than deleted, so it can be restored if needed — see
`legacy/README.md`. `credentials.json` (the Google service-account key this integration
used) is no longer read by any active code; it isn't tracked by git and the operator
manages it independently of this repo.

If you're restoring this from `legacy/`, the original setup was: create a Google Cloud
service account with the Sheets + Drive APIs enabled, save its JSON key as
`credentials.json` in the project root, and share the target spreadsheet with the
service account's email as Editor. The Sheet had a "Sheet2" tab (column A = ticker
symbols, the old universe fallback), a "FidelityData_Automated" tab (output, overwritten
each run), and an optional "Transactions" tab.

---

## 19. Running Tests

```bash
# Run everything
pytest

# Run a specific file
pytest tests/test_quantitative_models.py

# Run a specific test
pytest tests/test_quantitative_models.py::test_graham_number_imaginary_bounds

# Run with verbose output
pytest -v

# Run and stop at first failure
pytest -x
```

### Key test categories

| Test file | What it covers |
|-----------|---------------|
| `tests/test_quantitative_models.py` | Core math: Graham Number, RSI, Kelly, GARCH |
| `tests/test_indicators_lookahead.py` | Lookahead bias checks for all technical indicators |
| `tests/test_risk_gate.py` | All 10 pre-trade risk gate checks |
| `tests/test_kill_switch.py` | Kill switch lifecycle |
| `tests/test_alerts.py` | Alert channel dispatch (Discord, Slack, email, file) |
| `tests/test_preflight.py` | All 17 preflight checks |
| `tests/test_hmm_synthetic.py` | HMM regime detector accuracy |
| `tests/test_kelly.py` | Kelly sizing formula and fallback |
| `tests/test_multifactor.py` | Fama-French multifactor signal |
| `tests/test_validation_rsi2.py` | RSI(2) strategy backtest (real SPY data, 2000–2023) |

### Tests that require network access

All tests are offline (the Alpaca smoke test moved to `legacy/tests/` on 2026-09-30).

---

## 20. Troubleshooting Common Problems

> **Where these files actually live:** several fixes below reference `quant_platform.db`,
> `output/heartbeat.txt`, `output/risk_gate_blocks.jsonl`, etc. as if they sit at the repo root.
> As of `settings.LOCAL_DATA_ROOT` (2026-08), they instead live under `$LOCAL_DATA_ROOT`
> (default `~/.stockpy_local/`) — a machine-global folder OUTSIDE every git checkout/worktree.
> Substitute e.g. `~/.stockpy_local/quant_platform.db` or `~/.stockpy_local/output/heartbeat.txt`
> for the bare filenames below (or your own `LOCAL_DATA_ROOT` override). See
> `docs/architecture/data-layer.md`'s `settings.LOCAL_DATA_ROOT` subsection for the full layout.

### "FRED_API_KEY is not configured"

Set `FRED_API_KEY=your_key` in `.env`. Get a free key at fred.stlouisfed.org.

### "FRED_API_KEY not configured. Operating with deterministic MockDataEngine."

This means no `FRED_API_KEY` is set in `.env` — `data_engine.live_data_configured()` is
the real/mock switch (a FRED-key check). Set `FRED_API_KEY=your_key` to get real data,
then restart the daemon (it builds its data engine once at start). Without one the
pipeline still computes on synthetic data, which is fine for testing code changes, but
writes no queue, pushes, paper orders, snapshot, dashboards or freshness marker (the
synthetic-data gate; the log says `SYNTHETIC DATA:` each cycle). (Before 2026-09 this gate keyed off `credentials.json`, the now-
retired Google Sheets service-account file — see
[Section 18](#18-google-sheets-integration-legacy) — which tied real-vs-mock data to an
unrelated integration; deleting that file no longer has any effect on this choice.)

### Pipeline runs but Kelly Target is always the same value

The Kelly formula needs trade history. Check how many closed trades are in the database:

```bash
sqlite3 quant_platform.db "SELECT COUNT(*) FROM trades WHERE exit_price IS NOT NULL;"
```

If < 30, you're in the vol-target fallback. The system will log: `"Insufficient trade history for Kelly sizing — falling back to vol-target"`.

### "heartbeat_fresh" preflight check failing

The orchestrator hasn't run recently enough. Run it once:

```bash
python3 main_orchestrator.py --dry-run
```

This generates `output/heartbeat.txt`. The check passes if that file is < 2 hours old.

> Only a standalone `main_orchestrator.py` run writes that file; the daemon never does, so under a daemon deployment its absence is expected (preflight reports it as such). A standalone `--dry-run` in `primary` mode also writes the real execution queue and sends pushes (see the dry-run note above), so don't run it just to silence this check.

### Orders are being blocked by risk gate

Check the block log:

```bash
tail -20 output/risk_gate_blocks.jsonl | python3 -m json.tool
```

Each entry shows which check blocked the order and why. Common causes:
- `market_hours` — order attempted outside 9:30–16:00 ET
- `max_correlation` — new position too correlated with existing one
- `daily_loss_limit` — account is down > 2% today
- `minimum_validation` — with `RISK_GATE_VALIDATION_OWNER_ENABLED` on, `main_pipeline`'s live paper-rules variant does not pass its validation (BUYs only; exits are never blocked)

### HMM probability is always None

The HMM needs at least 100 aligned rows of SPY price + VIX + yield curve history. If FRED is down or the SPY fetch fails, `hmm_risk_on_probability` returns `None` and the platform falls back to rules-based regime only. Check logs for:

```
MacroEngine: HMM fit failed — [reason] — returning None
```

### "GJR-GARCH failed to converge ... Falling back to 20-day historical standard deviation"

**This is almost never a "not enough data yet" problem.** If the warning text contains a Python error like `got an unexpected keyword argument 'method'`, it is an **`arch` library API mismatch**, not a model failure — and it means *every* ticker is silently using the cruder 20-day historical-vol fallback instead of the real GJR-GARCH estimate, no matter how much price history you have.

The fix is already applied in `volatility/garch.py`: `GarchVolatilityEstimator.estimate_gjr_garch_volatility()` calls `model.fit(update_freq=0, disp='off')` with no `method=` kwarg (`arch ≥ 8.0` removed it; the default SLSQP optimizer converges fine). If you see this warning again after a dependency upgrade, check the `arch` version (`.venv/bin/python3 -c "import arch; print(arch.__version__)"`) and re-inspect the `fit()` signature — do not re-add `method=` or `options={"method": ...}`. Verify with:

```bash
.venv/bin/python3 -m pytest tests/test_quantitative_models.py -k garch -v
```

A *genuine* convergence failure (rare) names a numerical reason rather than a Python `TypeError`, and self-heals as more daily returns accumulate.

### "python-dotenv could not parse statement starting at line 1"

The first line of your `.env` is a free-text comment without a leading `#`. python-dotenv treats any non-`KEY=VALUE`, non-`#`, non-blank line as unparseable and warns (harmlessly). Prefix the line with `#`. To find any other offending lines:

```bash
grep -nP "^[^#=\s]" .env   # lists lines that aren't comments, key=value, or blank
```

### Signal is HOLD even though the score is high

Check if the macro kill switch is active: the pipeline forces BUY/STRONG BUY → HOLD when `killSwitch` fires. Also check if `USE_DUAL_MOMENTUM_OVERLAY=true` and the Dual Momentum allocator selected the safe asset (BIL) — this zeros out all Kelly Targets for SPY and VEU, which can cause HOLD behavior.

### "No validation summary JSON files found in reports/"

Refresh the registered strategies' validations at least once:

```bash
python -m scripts.refresh_validations --workers 4
```

This writes `reports/<strategy>_validation_summary.json` for every strategy in `STRATEGY_REGISTRY`. The preflight `validation_reports` check judges only `main_pipeline`, through the paper-rules family summary and the variant matching the live settings; every other registered strategy is reported on the warning-only `validation_reports_research` line. The risk gate's `minimum_validation` check receives data only when `RISK_GATE_VALIDATION_OWNER_ENABLED` is on (default off): then a failing live variant withholds `main_pipeline` BUYs; with it off, and for every other order source, the check has nothing to judge and passes.

---

*Last updated: 2026-07-10. Reflects: Tier 5.3 kill-switch pause gate wired into `main.run_once()` and `main_orchestrator._main_body()`, macro-triggered advisory gating (RECESSION hard gate, VIX/Sahm soft gate, sector veto) added to §15. Prior: Tier 5.1 `ADVISORY_ONLY=true` default (broker quarantine), advisory-mode preflight auto-skip (§13), Strategy Matrix mode toggle suppressed under advisory mode, new Advisory-Only Mode section, Sheet2 column-A universe fallback, `load_dotenv()` placement fix.*

## Safety tab (formerly Gravity Audit) — what to check when an order is blocked

The desktop app's Safety tab was deleted in 2026-09. In the web app, **Mission Control**
(`/observability`) has the equivalent **Circuit breakers** section (kill switch +
risk-gate block counts) and the **Risk gate block log** (recent entries from
`output/risk_gate_blocks.jsonl`). Run the Gravity audit from the **Console** screen.

The old Dependency Map view (which data sources feed which consumers) has no web app screen;
the map itself is still `shared/dependency_map.py` (`impacted_consumers([...])`).

When the orchestrator vetoes orders unexpectedly:
1. Open Mission Control.
2. Look at Circuit breakers and the Risk gate block log for the most recent trip.
3. If it's the kill switch, deactivate it with the Settings → General toggle or
   `python -m execution.kill_switch --deactivate` (the sentinel file is `output/KILL_SWITCH`).
4. If it's a risk-gate block, read the recorded check, threshold, and observed value —
   those tell you *which check* fired and *by how much*.

## Advisory-Only Mode

`settings.ADVISORY_ONLY=true` is the project default. It quarantines the entire broker-
execution surface so the pipeline can run safely without ever touching a live or paper
account.

### What changes when ADVISORY_ONLY=true

| Layer | Behaviour |
|-------|-----------|
| `main_orchestrator._execute_broker_orders` | Returns immediately with an INFO log — no broker imports reached |
| Web app status banner | Reads "Advisory Only Mode (Live Execution Disabled)" |
| Web app execution-mode selector (Settings → General) | Shows Advisory; switching modes writes `ADVISORY_ONLY`/`DRY_RUN` and needs a typed confirmation |
| `scripts/preflight_check.py` | Eight broker/advisory-false-positive checks auto-skip; `advisory_only_active` = PASS-loud; `robinhood_execution_mode` and `state_snapshot_fresh` always run |
| Kill switch sentinel | Repurposes as a pause-recommendations gate (see §15) |

### Re-enabling broker execution

```bash
# 1. Set in .env
ADVISORY_ONLY=false
DRY_RUN=false
PAPER_TRADING=true   # paper ledger; with false the automated pipeline places no orders

# 2. Verify preflight (all 27 checks must pass)
python scripts/preflight_check.py

# 3. Launch pipeline (paper mode)
python3 main_orchestrator.py
```

`ADVISORY_ONLY=false AND DRY_RUN=false AND PAPER_TRADING=false` is the "going live" posture:
the automated pipeline then places **no orders** (`execution/broker_selection.py::resolve_broker_backend()`
returns None, CRITICAL log + alert). Real-money orders go only through the Robinhood execution queue,
with per-trade human confirmation.

---

## Strategy Matrix tab — Global Execution Mode toggle

The desktop app's Strategy Matrix tab was deleted in 2026-09. In the web app the execution
mode selector is on **Settings → General**, with four modes:

| Mode | ADVISORY_ONLY | DRY_RUN | What happens |
|---|---|---|---|
| Advisory | true | — | No broker contact at all (project default). See [Advisory-Only Mode](#advisory-only-mode). |
| Simulation | false | true | OrderManager intercepts every intent before any broker contact. |
| Paper | false | false | Orders route to the FMP paper ledger (`PAPER_TRADING=true`). No real money. |
| Live | false | false | `PAPER_TRADING=false`: the automated pipeline places no orders; use the Robinhood queue. |

Every mode change needs a typed confirmation, and the flags (`ADVISORY_ONLY`, plus
`DRY_RUN` and `PAPER_TRADING` for non-advisory modes) are written together so a half-state
can't be set. **Setting takes effect on the next orchestrator/advisory launch.**

Signal-module weights, enabled/disabled modules, and each module's version fingerprint
(sha256 prefix + file mtime) are on **Settings → Strategy**. If you redeployed a strategy
file but the fingerprint and mtime haven't moved, the file did not actually change on disk.

### Dynamic weights panel (Strategies → Matrix, and Settings → Strategy)

The **Dynamic weights** panel at the top of the Strategy Matrix is read-only. It shows how
the signal weights would adjust on their own from the validation evidence the platform
already has, and why. It never changes a weight.

- **Mode badge.** `off` = nothing is computed. `shadow` = proposed weights are computed and
  recorded every cycle, but scores still use the base weights, so nothing changes. `on` = the
  applied weights replace the base weights in every score. The mode is set on the server
  (`DYNAMIC_SIGNAL_WEIGHTS_MODE`, a dangerous key that needs typed confirmation). Flipping it
  from `shadow` to `on` is the operator's decision, made after the point-in-time replay
  validation has passed; the panel does not offer a switch.
- **Status.** `ok` = evidence is current for every module. `partial` = some modules have no
  usable evidence yet and use the gate prior or stay at their base weight. `stale` = the
  newest evidence could not be refreshed and the last good weights are held. `unavailable` =
  nothing could be computed; every module stays at its base weight, and the panel states why.
- **Per module.** Weights are shown as base (the configured, regime-resolved weight),
  proposed (base x multiplier) and applied (equals base unless the mode is `on`), followed by
  the multiplier. The **gate** line is the latest deployability verdict (with PBO, DSR, Sharpe,
  MaxDD and run date) and is only a weak prior: a standalone verdict is not proof of a module's
  value inside the blend. The **live IC** line is the module's measured predictive power: its
  status (`ok`, `immature`, `undefined`), mean IC, the Newey-West t-statistic and `n_eff`
  (effective independent observations). Immature or undefined IC is never used and never
  shown as zero. The reasons list says in words what moved the multiplier.
- **Unmeasured = a dash.** A value the engine could not measure shows "—", never 0. A pinned
  module (for example `macro_regime`, whose score is the same for every symbol, so a
  cross-sectional IC does not exist) has no gate or IC factor.
- **Scope limits** are listed at the bottom of the panel: the gate prior cannot be rebuilt
  point-in-time, and the replay validation covers only part of the module list.

The data comes from `GET /strategy/dynamic-weights`, which reads the `dynamic_signal_weights`
block the orchestrator writes into `output/state_snapshot.json` each cycle. Before the first
cycle that writes it, the panel shows the "unavailable" state with that reason.

## Reports tab — Live vs Backtested provenance + drill-down

The desktop app's Reports tab (and its live-vs-backtested banner and per-symbol drill-down)
was deleted in 2026-09. In the web app, a symbol's detail page (`/symbol/:ticker`) and the
**Signal Breakdown** screen (`/signals`) explain a symbol's current score, and
**Trade History** (`/trade-history`) lists closed trades.

## Advisory-Only Mode (Tier 5.1, default-on)

The project ships with **`settings.ADVISORY_ONLY=true`** as the default. In this mode the platform runs the full quant pipeline — fetches data, computes indicators, runs forecasts, sizes positions, writes the HTML report and JSON payload — but **never submits orders to any broker**.

**What you will see:**
- Web app: a status banner reading "Advisory Only Mode (Live Execution Disabled)"; Settings → General shows Advisory as the current execution mode.
- Orchestrator: an INFO log line `"ADVISORY_ONLY=True — broker execution surface is quarantined; skipping all order submission, reconciliation, and broker imports."`
- Preflight: a new `advisory_only_active` row at position #2; the broker-dependent rows (`paper_trading_mode`, `dry_run_disabled`, `paper_trading_duration`; earlier versions also had the since-removed `alpaca_configured`) show as PASS with reason `"(skipped: ADVISORY_ONLY=True — broker check not applicable)"`.

**To re-enable broker execution:** set `ADVISORY_ONLY=false` in `.env`, then restart the orchestrator. See §1 of `docs/RUNBOOK.md` for the paper→live switch checklist.

## Symbol Watch Alerts (Tier 1.4)

The platform can send proactive ntfy push notifications whenever a symbol's advisory action flips or conviction crosses a threshold — without you needing to poll the dashboard.

### Prerequisites

1. **ntfy app** — install on your phone from the App Store or Google Play (search "ntfy").
2. **ALERT_NTFY_TOPIC** must already be set in `.env` (see §14 of this guide for the one-time setup). Watch alerts piggyback on the same topic; no second subscription is needed.

### How it works

At the end of every daemon cycle, `watch_engine.py`:
1. Loads rules from `watch_rules.yaml` (project root).
2. Loads the previous run's state from `output/watch_state.json`.
3. Compares the current advisory output against the previous state.
4. Fires alerts for any matched rules.
5. Saves updated state atomically for the next run.

A symbol missing from one cycle keeps its last state, with the time it was last seen. When it
comes back, a changed action still alerts, and a level that held does not alert again. After 5
trading days without it, the state is dropped and it counts as new.

**A burst arrives as one push (since 2026-12-21).** When one cycle fires more than
`WATCH_ALERT_DIGEST_THRESHOLD` alerts (default 5), you get a single "🔔 N watch alerts"
push instead of N separate ones. It is grouped by transition, for example
`HOLD → BUY (12): ATI, CNQ, …`, with every symbol named up to 15 per line and then
"+N more". The digest gets no LLM commentary. It uses the same outbox and `[Delayed]`
retry as a single alert. Set the threshold to `0` to get one push per alert again.
Why: 20-60 alerts at once tripped ntfy's rate limit, and pushes were lost.

### Rule schema (`watch_rules.yaml`)

```yaml
rules:
  - symbol: "*"          # "*" = all symbols in the current universe
    alert_on: conviction_above
    threshold: 0.85      # [0.0 – 1.0]  required for conviction_above / conviction_below
    priority: high       # high | default | low  (maps to ntfy X-Priority header)
    label: "High conviction"   # optional free-text label in the notification

  - symbol: "AAPL"
    alert_on: action_change
    priority: default
```

**`alert_on` values:**
| Value | Fires when… |
|---|---|
| `action_change` | Action flips (e.g. HOLD→BUY, BUY→SELL). **Never fires on the very first run** (no prior state to compare). |
| `conviction_above` | Conviction rises to ≥ threshold for the first time. Stays silent while the condition persists. Resets when conviction drops back below threshold. |
| `conviction_below` | Mirror of `conviction_above` — fires on the first run where conviction falls below threshold. |

### Environment variables

| Variable | Default | Notes |
|---|---|---|
| `WATCH_RULES_FILE` | `watch_rules.yaml` | Path to the YAML rule file. Relative paths are resolved from the working directory where the daemon is launched (the stack service uses the repo root). |
| `NTFY_DASHBOARD_URL` | *(empty)* | Optional URL appended to every alert body (e.g. `http://localhost:5173`). Tap the notification to open the web app directly. |

### Adding or editing rules

1. Open `watch_rules.yaml` in any text editor.
2. Add, remove, or modify `rules` entries.
3. The changes take effect on the **next** daemon cycle — no restart needed.

### Resetting alert state

Conviction-above/below alerts use edge-triggering to avoid notification spam. If you want an alert to fire again immediately (e.g. after adjusting the threshold), delete `output/watch_state.json`. The next run treats all symbols as first-run and re-evaluates from scratch.

### Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| No alerts ever fire | `ALERT_NTFY_TOPIC` is unset or empty (a bare `NTFY_TOPIC` is ignored) | Set `ALERT_NTFY_TOPIC=your-topic` in `.env` |
| Rule in YAML but no alert | `alert_on` value not recognised, or threshold out of `[0, 1]` | Check `logs/investyo.log` for a WARNING "Skipping rule…" line |
| `conviction_above` never re-fires | Edge suppression is working as intended | Delete `output/watch_state.json` to reset |
| Stale symbol keeps alerting | Symbol was removed from universe but `watch_state.json` still has its entry | A removed symbol is not evaluated, so it sends nothing. Its state is dropped after 5 trading days |

---

## Verbose Advisory Rationale (Tier 1.5)

By default the per-symbol rationale is a single terse paragraph suitable for dashboards and phone notifications. Set `RATIONALE_VERBOSITY=verbose` in `.env` to unlock a four-section institutional-grade narrative.

### Prerequisites
- `.env` must exist (copy from `.env.example`).
- No additional dependencies.

### How it works
Every time a daemon cycle evaluates a symbol it calls `engine.advisory.evaluate()`. When `RATIONALE_VERBOSITY=verbose`:

1. `evaluate()` pre-computes win-rate data from `TransactionsStore` (same database used by Kelly sizing).
2. It also pulls first-line `__doc__` strings from all signal modules that are active in the current macro regime.
3. Both data blobs are passed to `_build_rationale()` which appends four labelled sections after the standard paragraph.

### The four verbose sections

| Label | What it shows |
|---|---|
| **[A] Regime context** | HMM probability level and FRED macro snapshot (VIX, Sahm Rule, yield-curve spread) so you immediately understand whether macro filters are active or bypassed. |
| **[B] Calibration** | Strategy win-rate and Kelly edge estimate from closed trades, so conviction is grounded in a real track record rather than a single signal. Falls back gracefully when fewer than 30 trades exist. |
| **[C] Invalidation** | Explicit "flip points" that would void the current recommendation: RSI reversal levels, score breakdowns, VIX/Sahm macro gate tripwires, sector-veto conditions, and SMA-200 trend break. |
| **[D] Theory notes** | First-line docstring of each regime-active signal module, so an analyst can understand the theoretical basis without reading source code. |

### Enabling verbose mode

```bash
# In .env
RATIONALE_VERBOSITY=verbose
```

Then restart the platform (`.env` is loaded at entry-point startup):

```bash
launchctl kickstart -k gui/$(id -u)/com.investyo.stack   # the always-on daemon (RUNBOOK §0.1)
# or, without the stack service:
python3 main_orchestrator.py  # one full async pipeline run
```

The `rationale` field in the HTML report and Google Sheet will now show the extended narrative.

### Switching back to standard mode

```bash
# In .env
RATIONALE_VERBOSITY=standard   # or just remove the line; 'standard' is the default
```

### Example verbose rationale

```
AAPL: Accumulate a new position. The multi-signal composite score is 72/100
(moderately bullish; regime: RISK ON); the 30-day blended forecast implies
5.0% upside (target $105.00 vs current $100.00); Aroon oscillator (72) indicates
a strong uptrend. (Raw strategy signal: BUY.)

[A] Regime context: RISK ON — HMM strongly confirms risk-on (risk-on p=0.82).
VIX=18.4, Sahm Rule=0.10, 10y-2y spread=+0.32.
[B] Calibration: This multi-signal setup has shown a 64% win rate over 84 closed
trades (payoff ratio 1.8:1; Kelly edge 0.45 — positive — edge exists).
[C] Invalidation: score drop below 35 converts signal to RISK REDUCE; RSI rising
above 35 (currently 22) voids the oversold entry; VIX > 30 or Sahm Rule ≥ 0.5
applies the macro score penalty (−10pt by default); close below SMA-200 ($95.00) invalidates the
uptrend filter.
[D] Indicator notes: Aroon Trend: Aroon Oscillator chop-filtering for trend
detection; Macd Momentum: MACD Bullish/Bearish crossover scoring; Timeseries
Momentum: Moskowitz/Ooi/Pedersen time-series momentum.
```

### Compliance and audit use

The `[A]–[D]` markers are stable labels — compliance reviewers can cite "section [C] invalidation thresholds" without parsing the full text. The verbose rationale is entirely data-driven; no new thresholds are hard-coded (all flip points reference the `CONFIG` dict in `engine/advisory.py`).

### Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| No verbose sections even after setting `RATIONALE_VERBOSITY=verbose` | `.env` was not reloaded | Restart the daemon (`launchctl kickstart -k`) or `main_orchestrator.py` — settings are loaded once at startup. |
| `[B]` shows "Insufficient closed-trade history" | Fewer than 30 closed trades in `quant_platform.db` | Expected on fresh installations. Run for several weeks to accumulate trade history. |
| `[D]` section absent | All signal modules filtered out by `is_active_in_regime()` (e.g. RECESSION regime) | Expected in extreme macro regimes where most signals are suppressed. Check the `[A]` section for the regime name. |

---

## Autonomous Advisory Agent

**Archived (step 5.5, 2026-10).** The self-pacing `python3 main.py --agent` loop
(`engine/advisory_agent.py`) went to `legacy/` with `main.py`. The orchestrator daemon has no
equivalent: its own timer (`ORCHESTRATOR_INTERVAL_SECONDS`, inside the 04:00-20:00 ET weekday window) and
`POST /run` pace cycles instead. Its market-hours helpers now live in `shared/market_hours.py`, which the
daemon, the pipeline and preflight share. The loop never placed an order; it re-ran the analysis on an
adaptive cadence and re-pinged you about high-conviction signals you had not acted on (backlog reminders,
persisted in `output/agent_state.json`). To restore it, revert the step 5.5 PR (see `legacy/README.md`).

---

## Trade-Signal Alerts

**Archived (step 5.5, 2026-10).** The conviction-momentum ("building" / "fading") and stop/target-proximity
ntfy alerts were sent by `engine/trade_signals.py`, which only the archived agent loop called; it now lives
in `legacy/engine/trade_signals.py`. The daemon's per-cycle Symbol Watch alerts
([Symbol Watch Alerts](#symbol-watch-alerts-tier-14)) remain the active push alerts about individual names.

---

## Robinhood Execution Bridge

The Robinhood Execution Bridge (Tier 8) is the **opt-in, paper-first** path that
lets the platform act on its advisory output through the Robinhood Trading MCP.
It is **off by default** and independent of `ADVISORY_ONLY` (which governs the
separate automated paper-broker surface).

Because the MCP is consumed by a **Claude Code agent** — not the headless
Python pipeline — the platform only writes a gated, dry-run proposed-order queue
(`output/execution_queue.json`); a Claude Code agent (`/rh-execute`) is the only
actor that ever calls the MCP. *Python writes intents; the agent writes
outcomes* to `output/execution_receipts.jsonl`.

### One-time setup (local, interactive)

```bash
claude mcp add robinhood-trading --transport http https://agent.robinhood.com/mcp/trading
# then in Claude Code:  /mcp  → robinhood-trading → authenticate (OAuth)
```

Open and fund a dedicated Robinhood **Agentic account** with a small, capped
amount — agent orders only ever touch that account; your main account stays
read-only. Smoke-test the read tools (`get_accounts`, `get_portfolio`) before
enabling any placement.

### Execution modes

Set `ROBINHOOD_EXECUTION_MODE` in `.env`. Roll out strictly `off → review → live`.

| Mode | What happens |
|------|--------------|
| `off` (default) | Nothing is written. Zero behavior change. |
| `review` | The queue is emitted; `/rh-execute` only *simulates* via `review_equity_order` and stops. This is the paper/dry-run stage. |
| `live` | An intent may be placed **only** when the risk gate passed, the kill switch is clear, and a per-order notional cap is set — and `/rh-execute` still asks you to confirm each order individually. |

`ROBINHOOD_MAX_NOTIONAL_PER_ORDER` is a hard per-order dollar ceiling; `live`
requires it `> 0` or `preflight_check.py` fails.
`ROBINHOOD_MIN_NOTIONAL_PER_ORDER` (default `0` = off) is an optional floor: a BUY the risk
sizing put below it is rounded up to it, but only when the floor fits under the cap, the advisory's
5% single-name cap (5% of equity) and your buying power, and never for a BUY sized at `0`. A BUY the
floor cannot afford is dropped instead of rounded (unknown buying power counts as "cannot afford"):
the daemon log says why at INFO, and the queue lists it under `min_notional_dropped` with the limit
that blocked it. So keep the floor at or below the cap. A rounded-up intent says so
(`min_notional_applied`, with the original `sized_notional`).

### Running it

```bash
python3 -c "from shared import daemon_client as d; print(d.trigger_run())"
# one daemon cycle writes $OUTPUT_DIR/execution_queue.json when the mode != off
# (DAEMON_AGENTIC_QUEUE_MODE=primary, live since 2026-10-12); /rh-execute does this refresh itself
# then in Claude Code:
/rh-execute                      # previews every order; in live mode, places with confirmation
```

### Stopping placement immediately

The kill switch blocks all placement (checked when the queue is built and again
before each order):

```bash
python -m execution.kill_switch --activate --reason "halt robinhood execution"
```

Or set `ROBINHOOD_EXECUTION_MODE=off` so the next run emits nothing. Full
operating procedure: see `docs/RUNBOOK.md` → "Robinhood Live Execution
Procedure".

### Limit orders and idempotency

An intent may request a **limit order** rather than a market order: it carries
`order_type: "limit"` and a `limit_offset_bps` (the maximum slippage you'll
tolerate in basis points). When `/rh-execute` handles such an intent it resolves
the limit price from the *live* quote at review time — a BUY caps at
`quote × (1 + bps/10000)`, a SELL floors at `quote × (1 − bps/10000)` — so you
never chase a stale price. Market orders (the default) behave as before.

Placement is also **idempotent**: every filled order is recorded in an
append-only ledger (`output/execution_placed.jsonl`, keyed by
`date:symbol:side`), and before placing anything the skill checks whether that
same order was already placed today. If it was, it is skipped — so re-running the
queue after a partial session never double-fills.

### Checking the queue, receipts, and reconciliation

The desktop app's Robinhood panel was deleted in 2026-09. In the web app, the current
`output/execution_queue.json` (each intent, its mode, `allow_place`, and gate reasons for
blocked intents) is shown read-only on the **Agent** (`/agentic`) and **Commands** screens.

Receipts and reconciliation have no web app view yet. What the agent previewed, placed, and
skipped is in `output/execution_receipts.jsonl` and the placed-intent ledger
(`output/execution_placed.jsonl`); `execution/receipts_store.py` matches those against your
account's actual Robinhood fills. Check them after every live run.

Placement always goes through the `/rh-execute` skill with per-order confirmation — no web
app screen places Robinhood orders.

---

### Hands-off mode: the four-agent cycle

With the optional timer on (see `docs/RUNBOOK.md`, "Agentic cycle
(unattended)"), four agents run on their own after each fresh queue during
market hours: one researches the queued stocks, one writes a short thesis per
order, one checks every order against your real account, and the Trader sends
the survivors to your phone. You'll get:

- **An approval request in the Robinhood app** for each order. Nothing trades
  until you tap Approve. Declining is final for the day; the agents never
  resend it.
- **One push per cycle**: "2 trades awaiting your approval in Robinhood", then
  one line per order with its share count, limit price and thesis, plus what
  was vetoed and why. In review mode it says "Review run: N would pass, M
  vetoed" and nothing is sent.
- **"Agentic cycle stopped"** if a step failed. Nothing more was sent from that
  cycle; the next queue starts fresh.

The **Pending approvals** card on the Agentic Trading screen shows the same
list: what's waiting on you with its thesis and what it would take to be
wrong, what you decided recently, and how the last cycle went. The card only
shows; you approve or decline in the Robinhood app.

### The burn-in check (Agent 5)

A fifth agent, the **Reviewer**, checks the other four once a day and pushes a
short report: "Burn-in day 4/10: NOT READY", with what's still missing. It
compares what the agents sent with what really filled in Robinhood, shows how
each approved trade has moved against its thesis ("too early to judge" until
the thesis horizon), and flags anything unsafe, such as an order that executed
without your tap. The Pending approvals card shows the same verdict. **Ready for
live** is only a recommendation: you switch to live yourself, in settings.

**Starting the burn-in** is one command on the Mac, from the repo folder:
`./scripts/install_agentic_timers.command --burnin`. Type `REVIEW` when asked.
It puts the agents in review mode with a $50 per-order cap (review sends
nothing to your phone), turns on both timers, and lists anything that would
still stop the agents from running. `--check` shows that list without changing
anything; `--uninstall` turns both timers off.

### Catalyst calendar and analyst revisions (agent tools)

Two read-only commands the agents (and you) can run from the repo folder. Neither
places, sizes or blocks an order.

- **What's coming up for the queued stocks?**
  `.venv/bin/python -m data.catalyst_calendar --json` lists, for every symbol in the
  execution queue (or `--symbols AAPL,MSFT`), the next earnings date, ex-dividend and
  payment dates, and high-impact US macro releases over the next 10 days (`--days N`).
  Every item says where it came from (FMP) and when it was read. If a date can't be
  read, it says "unavailable" and why (no FMP key, not on your FMP plan, bad data); it
  never guesses. "none_listed" for earnings means FMP shows no future date, not that
  there is none. Add `--rh-earnings <run>/inputs/earnings.json` to compare with
  Robinhood's dates: a mismatch is flagged with both dates, never resolved for you.
  If the macro list is marked "partial", some releases had no impact rating, so an
  empty list doesn't mean a quiet week.
- **Have analysts changed their view?** FMP only shows today's consensus, so the
  platform keeps dated copies. `.venv/bin/python -m data.analyst_revisions snapshot`
  saves one for every tracked symbol (it skips symbols saved in the last 20 hours);
  `.venv/bin/python -m data.analyst_revisions report --days 30 --json` shows how the
  price target and buy/hold/sell counts moved between saved copies, with both dates.
  Until a symbol has two saved copies it says "insufficient history". Nothing runs the
  snapshot automatically yet; schedule it yourself (daily after the close is enough).

## In-App Help & Glossary

The web app's **Help & Glossary** screen (`/help`) gives instant access to every concept in
this guide.

### What you'll find

| Widget | Where | What it does |
|---|---|---|
| "How this works" panel | Top of each screen | Plain-English summary of the screen's purpose; expanded on a screen's first visit only |
| `?` info tips | Section headings (e.g. on Mission Control) | Definition of that section's concept |
| Glossary | Help & Glossary screen → search box | Searchable definitions of every metric, gate, and term |

### First-run onboarding tour

The web app has an onboarding flow for first-time use. To see it again, use **Reset
onboarding** on Settings → General.

### Help-key convention

The web app keeps its own help text in `webapp/src/help/helpContent.ts`
(`TAB_HELP` and `GLOSSARY`); that is what the screens render. The Python-side catalog,
`shared/help_content.py`, is keyed the old way — metric tooltips by `"<tab>.<metric_name>"`
in `METRIC_HELP`, where a missing key returns `""` and **never raises** (CONSTRAINT #6) —
and its only consumers are the `MODEL_RETRAIN_WINDOW_DAYS` constant and tests (the
Streamlit-era wrappers that rendered it were archived to `legacy/shared/help_widgets.py`). Its `TAB_HELP` ids are the legacy tab
ids; each entry says which web app screen replaced the tab (or that the surface was
archived). `tests/test_help_content_live_surfaces.py` fails if that text describes the
deleted Streamlit app or the archived `--agent` loop as live.

### Anchor-contract invariant

Every glossary entry's `guide_anchor` field **must** resolve to a real heading slug in
this file. The contract is enforced by:

- `tests/test_help_content.py::TestAnchorValidity` (runs in CI on every push).
- Gravity step 77 check 3.

If you rename any heading in this file, search for the old slug in `shared/help_content.py`
and update it to match the new slug; otherwise the anchor test will fail.

## §16 Remote Prompt Updates (Prompt Registry)

> **Security boundary (must never be overridden):** Fetched prompts are advisory text only.
> They can change what an AI is *told* — they cannot change what the platform is *permitted to do*.
> Order submission, advisory quarantine, risk gates, and the kill switch are enforced in Python code,
> not in any prompt. This invariant is verified on every Gravity audit run (step 69, check 7).

### What the registry is

`prompt_registry/` is a versioned, cryptographically-signed store for every AI-facing instruction
(master pre-prompt, Gravity step bodies, etc.).  Publishing a new version and moving the "latest"
pointer is the *only* over-the-internet update mechanism — it never touches Python modules, settings,
or the broker execution surface.

| File / path | Role |
|---|---|
| `prompt_registry/baseline/` | Git-committed fallback bodies (always available, no network) |
| `output/prompt_cache/` | Signed on-disk cache of fetched versions (rollback depth = 5 by default) |
| `prompt_registry/__main__.py` | CLI: `list`, `get`, `sync`, `pin`, `rollback`, `diff`, `verify`, `publish` |
| Web app Settings → Prompts (`/settings/prompts`) | Resolved version / source per ID, body and diff viewer, pin/clear-pin, Sync (runs as a job) |

### Resolution order (CONSTRAINT #4 — never empty)

```
Pin (PROMPT_REGISTRY_PINS) → Remote latest (verified) → Disk cache (verified) → Baseline → sentinel
```

The sentinel body is a one-line placeholder; `get()` never returns `""`.

### Day-to-day operator workflow

#### Fetching the latest master pre-prompt to paste

```bash
python -m prompt_registry get master_preprompt
```

The body is printed to stdout.  Pipe to `pbcopy` on macOS to copy directly to the clipboard:

```bash
python -m prompt_registry get master_preprompt | pbcopy
```

#### Checking what version is resolved for every ID

```bash
python -m prompt_registry list
```

Output columns: `prompt_id`, `resolved_version`, `source` (pin / remote / cache / baseline).

#### Syncing all IDs from the remote manifest

```bash
python -m prompt_registry sync
```

Fetches the manifest, verifies HMAC-SHA256 signatures, writes to `output/prompt_cache/`.
Requires `PROMPT_REGISTRY_URL` and `PROMPT_REGISTRY_SIGNING_KEY` set in `.env`.
**CONSTRAINT #5 — never called on a timer.**  Sync is explicit (CLI, or Sync on the web app's Settings → Prompts screen).

#### Pinning a specific version

```bash
python -m prompt_registry pin master_preprompt 1.1.0
```

Writes `PROMPT_REGISTRY_PINS={"master_preprompt": "1.1.0"}` to `.env` (via `shared/env_io`).
Effective on the **next** launch — never hot-swaps a running process.

#### Rolling back to the previous cached version

```bash
python -m prompt_registry rollback master_preprompt
```

Sets the pin to the second-newest entry in `output/prompt_cache/master_preprompt/`.
Fails gracefully (non-zero exit, clear message) when fewer than two versions are cached.

#### Verifying cache integrity

```bash
python -m prompt_registry verify
```

Re-checks HMAC-SHA256 signatures and guardrail constraints for every cached version.
Non-zero exit if any file fails — useful in CI or after a manual cache edit.

#### Diffing two versions

```bash
python -m prompt_registry diff master_preprompt 1.0.0 1.1.0
```

Prints a unified diff to stdout.  The web app's Settings → Prompts screen renders a diff inline.

### Publishing a new version (author machine only)

Publishing requires `PROMPT_REGISTRY_PUBLISH_TOKEN` and `PROMPT_REGISTRY_SIGNING_KEY` in `.env`.
The runtime platform **never** needs `PUBLISH_TOKEN` — only the author's machine does.

```bash
# 1. Write the new prompt body to a file
echo "Updated master pre-prompt body …" > /tmp/master_preprompt_v1.1.0.txt

# 2. Publish to the registry backend (signs with SIGNING_KEY, uploads with PUBLISH_TOKEN)
python -m prompt_registry publish master_preprompt 1.1.0 /tmp/master_preprompt_v1.1.0.txt
```

After publish, any platform with `PROMPT_REGISTRY_ENABLED=true` will pick up the new version on
the next explicit `sync`.  Platforms with the registry disabled continue using their baseline copies
unchanged.

### Environment variables

| Variable | Secret? | Default | Purpose |
|---|---|---|---|
| `PROMPT_REGISTRY_ENABLED` | No | `false` | Master switch; baseline-only when `false` |
| `PROMPT_REGISTRY_BACKEND` | No | `http` | Storage backend (`http` / `local` / `firestore`) |
| `PROMPT_REGISTRY_URL` | **Yes** | — | Protected HTTPS URL of the signed manifest |
| `PROMPT_REGISTRY_TOKEN` | **Yes** | — | Bearer read-token for `PROMPT_REGISTRY_URL` |
| `PROMPT_REGISTRY_PUBLISH_TOKEN` | **Yes** | — | Higher-privilege publish credential (author only) |
| `PROMPT_REGISTRY_SIGNING_KEY` | **Yes** | — | HMAC-SHA256 key for body verification |
| `PROMPT_REGISTRY_PINS` | No | `{}` | Version pins JSON dict |
| `PROMPT_REGISTRY_REFRESH_SECONDS` | No | `0` | Refresh cadence (0 = on-demand only) |
| `PROMPT_CACHE_DIR` | No | `output/prompt_cache` | On-disk cache path |
| `PROMPT_CACHE_KEEP_VERSIONS` | No | `5` | Rollback depth per prompt ID |
| `PROMPT_MAX_CHARS` | No | `50000` | Max body size enforced by guardrails |

The four secret keys are masked in the web app's settings screens and raise `SecretWriteError` if a write
is attempted through the `shared/env_io` path (CONSTRAINT #3).  Edit them by hand in `.env` only.

### Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `get()` always returns baseline | `PROMPT_REGISTRY_ENABLED=false` or no `PROMPT_REGISTRY_URL` | Set both in `.env`, run `sync` |
| Signature verification failed | `PROMPT_REGISTRY_SIGNING_KEY` mismatch | Confirm the key matches the one used at publish time |
| `publish` exits non-zero immediately | `PROMPT_REGISTRY_PUBLISH_TOKEN` absent | Set the token in `.env` on the author machine only |
| `rollback` says "fewer than 2 versions" | Only one version in cache | Run `sync` to fetch the remote manifest, then retry |
| Settings → Prompts shows all sources as "baseline" | Registry disabled or never synced | Enable registry and run Sync from Settings → Prompts (or `python -m prompt_registry sync`) |

---

## AI Insights & AI Control Center

The web app covers the platform's AI commentary/research features in two places. Both are
strictly **advisory and operator-triggered** — no AI output here ever places or modifies an
order.

### Per-symbol AI reads (Symbol detail page)

Each symbol's detail page (`/symbol/:ticker`) has on-demand AI sections:

| Section | What it does | Requires |
|---|---|---|
| Opal research brief | Qualitative thesis/catalysts/risk-factors brief grounded in real news + earnings-calendar data (never invents numbers) | `OPAL_RESEARCH_ENABLED=true` + `OPENAI_API_KEY` (or `GEMINI_API_KEY` if routed to Gemini) |
| Claude analyst note | Plain-English rationale for the current Action Signal | `LLM_COMMENTARY_ENABLED=true` + `ANTHROPIC_API_KEY` |
| Gemini chart pattern read | Sends a price chart to Gemini Vision and returns a structured pattern/trend/support-resistance read | `LLM_COMMENTARY_ENABLED=true` + `GEMINI_API_KEY` |

Nothing calls out to an AI provider until you click. The **Strategy Health** tab
(`/strategies/health`) has an AI disagreement section comparing the latest Claude analyst
verdict and Gemini chart-pattern verdict per symbol (read from the durable commentary cache).

### AI Control Center (Settings → AI)

A **Capabilities** section with one toggle per underlying master switch (several capabilities
share `LLM_COMMENTARY_ENABLED`, so one toggle covers them all) and a provider selector where a
capability can be routed to more than one provider, plus a **Provider telemetry** section
showing the last real call per capability. The capability list is whatever the backend
registry reports (`GET /llm/status`). Writes go to `.env` through the Pilots API
(`LLM_WRITES_ENABLED`). Run the Gravity audit from the **Console** screen; set the pipeline
schedule on Settings → Data & Automation.

Provider API keys (`ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY`)
are secret-only and can never be set from the web app — edit `.env` directly.

### Relevant environment variables

| Variable | Default | Purpose |
|---|---|---|
| `LLM_COMMENTARY_ENABLED` | `false` | Master switch for Claude analyst notes + Gemini alerts/vision |
| `ANTHROPIC_API_KEY` | _(none)_ | Required for Claude analyst notes |
| `GEMINI_API_KEY` | _(none)_ | Required for Gemini alerts, chart vision, and Opal when `OPAL_RESEARCH_PROVIDER=gemini` |
| `OPAL_RESEARCH_ENABLED` | `false` | Independent master switch for the Opal research agent |
| `OPAL_RESEARCH_PROVIDER` | `openai` | `openai` or `gemini` — which backend runs Opal |
| `OPENAI_API_KEY` | _(none)_ | Required when `OPAL_RESEARCH_PROVIDER=openai` |

See `docs/FEATURE_TIER_HISTORY.md` (Tier 9 sections) for the full build history of
each agent, and `docs/plans/OPAL_BUILD_SPEC.md` for Opal's design record.

### Standing rule

Every AI action in the web app is operator-triggered (a button click). Nothing here
calls another AI agent, watches a PR, or re-invokes itself automatically — the same "no automatic AI invocation" rule
that applies to Claude Code sessions on this repo applies to the platform's
own AI features.

## 17. Report Library

The web app's **Report Library** screen (`/operations/reports`) is a single place to browse and read every report
file the platform produces. It is file-backed — it renders files that already exist on
disk and never calls the broker or fetches live market data (the only writes are its two
Generate buttons, for the daily briefing and the NotebookLM export). Think of it as a
document viewer over the pipeline's output folder.

### What it surfaces

- **Orchestrator dashboards.** The full-pipeline daily report
  (`daily_report_dashboard.html`, holdings, P&L, action signals, rationale and the
  "Δ Since Last Run" band) and its volatility-band chart
  (`volatility_bands_dashboard.html`). The daemon rewrites both at the end of each full
  cycle that reaches its snapshot step; a cycle skipped by the kill switch, or one that
  returned early because the data was still fresh, leaves them as they were. If they look
  out of date, trigger a cycle from the Pipeline screen.
- **Daily HTML report (retired).** The older holdings-aware `daily_report.html` was written
  only by the archived `main.py` (step 5.5). It is listed only if an old copy is still on
  disk and is no longer refreshed.
- **Daily briefings.** One human-readable briefing per day. Older briefings stay available
  so you can look back at a previous day's read. The screen has a button to generate
  today's briefing (the same job as `python scripts/daily_briefing.py`), and one to
  generate the NotebookLM export.
- **Validation reports.** Per-strategy validation output (PBO / DSR / Sharpe /
  Max Drawdown gate verdicts and the walk-forward/CPCV detail). A validation
  report appears here only **once a strategy has been through the validation
  harness** — until then there is nothing to show for that strategy.

### Viewing and downloading

Each file can be **viewed inline** (an opt-in "View inline" toggle) or
**downloaded** to your machine for archiving or sharing. Nothing is modified —
opening or downloading a report never changes it or re-runs any analysis.

### A note on freshness

Each file shows its modified time, so you can see how old it is. The dashboards track the
daemon's last completed full cycle; a validation report is as old as the last harness run
for that strategy. When a dashboard and the web app seem to disagree, trust the web app
(it reads the latest state snapshot) and refresh the dashboard with a new cycle.

---

## 18. Validation Lab

The desktop app's Validation Lab tab was deleted in 2026-09. In the web app:

### Running a validation

Use the **Commands** screen (`/commands`) to build a
`python -m scripts.refresh_validations --strategies ...` run, or press
**🧪 Bulk Validate All Strategies** to start with every registered strategy selected.
Executing from the web app needs `COMMAND_EXECUTION_ENABLED=true`; otherwise the screen
composes the command for you to paste into a terminal. The **Console** screen's
**Run Backtest** form launches the same harness for a comma-separated list of strategy ids
and a date range. The harness never calls the broker or submits any order.

### Watching the run

A launched command runs as a background job. The top status bar's "Jobs" chip shows it
from any screen, and the launching screen streams its log.

### Reading the results

The run writes `reports/*_validation_summary.json`. The **Strategy Health** screen shows
per-pilot validation results, and the **Report Library** lists each strategy's validation
summary and HTML report. Each summary has a **deployable** verdict plus the four standard
gate values — **PBO**, **DSR**, **Sharpe**, and **Max Drawdown** — judged against the
thresholds in `validation.thresholds` (PBO below its cap, DSR and net Sharpe above their
floors, Max Drawdown below its limit). The preflight `validation_reports` check judges only the strategy
that places orders, `main_pipeline`: the variant of `paper_rules_family` matching today's settings must pass
on its own, in a family report less than 30 days old. Every other registered strategy appears on the
warning-only `validation_reports_research` line; summaries left by strategies no longer in the registry are ignored.

---

## Sentiment Dynamics Tab

The web app's **Sentiment Dynamics** screen (`/sentiment`) is a per-symbol, on-demand view of two
independent sentiment signals plus a real GJR-GARCH asymmetric-volatility
computation. It never fabricates a number when data isn't available — every
metric is either a genuine computed/fetched value or an honest "—" with an
explanatory note.

### Two distinct signals

1. **News Catalyst Sentiment** — the same `news_sentiment` field the
   always-on pipeline's `NewsCatalystSignal` already computes from recent
   FMP headlines (FinBERT neural score, or a keyword-lexicon fallback)
   and persists into `output/state_snapshot.json`. A symbol with no scored
   news shows an honest empty state rather than a fabricated neutral score.
2. **Antigravity Agent Sentiment + GJR-GARCH Volatility** — an on-demand call
   to `sentiment_risk_engine.SentimentRiskEngine.get_live_sentiment()`, which
   asks a Google Antigravity LLM agent (`engine/agent_sentiment.py`) to score
   recent news headlines for sentiment, intensity, and source credibility,
   plus a real per-request GJR-GARCH(1,1,1) fit
   (`compute_asymmetric_volatility()`) over the symbol's price history to
   measure the asymmetric leverage effect and shock persistence
   (α + β + γ/2). These are independent computations shown together, not one
   signal — don't conflate them with News Catalyst Sentiment above.

### When the Antigravity agent is unavailable

The agent requires the `google.antigravity` SDK to be installed and a
`GEMINI_API_KEY` set in `.env`. When either is missing, or the live call
fails, the screen shows an honest **"unavailable"** note and blanks (`—`) for
LLM Sentiment / Intensity / Credibility — it never falls back to a
fabricated placeholder number. The GJR-GARCH Volatility Persistence metric is
computed independently of the agent, so it can still show a real value even
when the agent itself is unavailable (as long as there are at least 100 daily
return observations to fit on).

The screen reads the `GET /metrics/sentiment/{symbol}` endpoint in
`api/metrics_api.py`, backed by the same `SentimentRiskEngine` methods.

---

## 21. Running the Read-Only State API Securely

The platform ships a small, **standalone read-only API** (`api/state_api.py`)
that serves the state the pipeline has already persisted to disk. It is a
foundation for a future web/mobile frontend — **not the trading engine**. It
never touches the broker, never fetches live market data, and never runs any
analysis. It only reads `output/state_snapshot.json` and the closed-trades
table, exposing four endpoints:

| Endpoint | Returns |
|----------|---------|
| `GET /health` | `{"status":"ok"}` liveness of the API process (always open, no token) |
| `GET /state` | The full parsed `output/state_snapshot.json` (404 if no snapshot yet) |
| `GET /signals` | Just the `signals` list from that snapshot |
| `GET /trades` | Closed trades from the transactions store (`[]` when there are none) |

It is deliberately **not wired into the web app or any orchestrator** — you launch it yourself, on demand, when you want a read-only
HTTP view of the persisted state.

### 1. Generate a bearer token

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Copy the printed value — that is your token.

### 2. Configure `.env`

Add the token and the allowed browser origins to your `.env`:

```
STATE_API_TOKEN=<paste-the-token-here>
CORS_ALLOWED_ORIGINS=["http://localhost:3000"]
```

`STATE_API_TOKEN` is a **secret** (masked in the web app, never writable from it).
`CORS_ALLOWED_ORIGINS` is a JSON list of the browser origins allowed to call
the API; the default is `["http://localhost:3000"]`. The API answers `GET`
requests only.

### 3. Launch the API

```bash
uvicorn api.state_api:app --port 8600
```

No extra dependencies are needed — `fastapi`/`uvicorn` are already in
`requirements.txt`.

### 4. Call it with curl

Health is always open (no token required):

```bash
curl -s localhost:8600/health
# {"status":"ok"}
```

Once `STATE_API_TOKEN` is set, the data endpoints require the token. Without
it you get a `401`:

```bash
curl -s -o /dev/null -w "%{http_code}" localhost:8600/state
# 401
```

With the token, the request succeeds:

```bash
curl -s -H "Authorization: Bearer <token>" localhost:8600/state
```

### ⚠️ Warning: leaving the token blank disables auth

Authentication is **fail-open**: if `STATE_API_TOKEN` is unset or empty, the
`/state`, `/signals`, and `/trades` endpoints are served **without any
authentication** (and the API logs a startup warning to that effect). This is
convenient for zero-config local use — a localhost-only API bound to your own
machine is fine unauthenticated. But if you expose port 8600 to a network or
the internet, **always set `STATE_API_TOKEN`** first; otherwise anyone who can
reach the port can read your persisted state and closed-trade history.

---

## 22. Using the Retrospective Learning Loop

The **Retrospective Learning Loop** provides systematic post-mortem trade autopsies and pattern intelligence across your paper-trading history. Rather than simply logging trade profit and loss, the learning loop captures point-in-time quantitative context at order entry (model conviction, signals, macro indicators, and market regime) and evaluates realized outcomes against excursion bounds (MAE/MFE) and strategy calibration expectations.

### Accessing the Retrospective Journal

You can explore retrospective autopsies and cohort analytics through multiple interfaces:

1. **Pilots PWA (Web Application)**:
   - Navigate to **Trade > Retrospective Journal** (`/retrospective`) via the desktop sidebar or mobile "More" menu.
   - Alternatively, open the **Trade** hub (`/trade`) and select the "Retrospective Journal" card.
   - From the **Paper Broker** (`/paper-broker`) screen, click the "View Retrospective Journal →" link above the Closed Trades table or click the **Autopsy →** button on any closed trade row.
2. **REST API**:
   - `GET /pilots/paper-broker/trades/{trade_id}/retrospective`: Fetch full post-mortem autopsy for a single trade.
   - `GET /pilots/paper-broker/retrospective/insights?limit=100&symbol=&strategy_id=`: Retrieve batch pattern intelligence and cohort breakdowns.
   - `GET /pilots/paper-broker/bridge/metrics`: Retrieve synchronization health and completeness metrics.

### Trade Journal & Excursion Autopsy

Tab 1 of the Retrospective Journal lists closed paper trades with multi-axis filtering (by symbol, strategy, and provenance). Clicking on any trade opens the **Retrospective Detail Modal**, which brings together:

- **Execution Realization**: Realized P&L ($ and %), fill prices, slippage against target order price, execution commissions, and holding duration.
- **Entry Decision Context**: What the engine saw at the moment the position opened — macro regime (e.g., RISK ON, NEUTRAL), key macro indicators (VIX, yield curve spread, high yield OAS), top active signal modules, and model conviction score ($[0.0, 1.0]$).
- **Excursion Analysis**:
  - **Maximum Adverse Excursion (MAE)**: The deepest unrealized drawdown experienced while the trade was open. Helps assess whether stop-losses were set too wide or entries were poorly timed.
  - **Maximum Favorable Excursion (MFE)**: The peak unrealized profit achieved during the trade life.
  - **Edge Ratio**: Ratio of favorable to adverse excursion ($\text{MFE} / \text{MAE}$). An edge ratio $> 1.0$ means the trade moved further in its favor than against it. It is shown as unavailable when the trade never moved against its entry (MAE of zero has no finite ratio). MFE/MAE follow the trade's direction (for a short, the favorable move is the drop) and, on daily bars, cover the whole entry and exit days, so they can include prices from just before the entry or after the exit.
  - **Holding Period Efficiency**: Realized P&L relative to MFE, measuring how effectively profit was captured before exit.
- **Model Calibration Placement**: Compares the entry conviction score to the strategy's historical backtest validation reports (`ValidationReport`), placing the trade in its conviction decile bin to evaluate whether higher-conviction bets produce higher realized win rates.
- **Deterministic Narrative Autopsy**: A rule-based post-mortem analysis generated without external LLM latency or hallucination risks, structured into Execution Summary, Conviction Calibration, Excursion Analysis, and Actionable Lessons.

### Strict Cohort Isolation (Pattern Insights)

Tab 2 of the Retrospective Journal presents aggregated cohort analytics (`generate_batch_retrospective_insights`). To guarantee mathematical honesty and prevent distorted performance statistics, trades are strictly partitioned into three mutually exclusive cohorts:

1. **Automated Cohort**: Algorithmic trades initiated by platform strategies with forward-captured entry snapshots.
   - Evaluated for algorithmic win rate, profit factor, mean edge ratio, mean MAE/MFE, and Brier score calibration quality.
   - Includes per-strategy breakdown tables isolating individual Pilot performance.
2. **Manual Cohort**: Discretionary trades submitted manually by the operator.
   - Tracked with independent win rate and profit factor metrics.
   - Conviction calibration is explicitly flagged as **"Not Applicable"** because manual entries do not carry model-generated probability distributions.
3. **Unrecorded Cohort**: Historical trades executed prior to the rollout of retrospective snapshot capture.
   - Isolated to prevent missing historical context from poisoning current algorithmic samples.

**Quant Integrity Invariant**: The platform **NEVER** blends automated and manual trades into unified top-level metrics. You will never see a combined "portfolio win rate" or "overall profit factor" that conflates model-driven signals with operator discretion.

### Honest Fallback States (Anti-Fabrication Policy)

In accordance with platform integrity constraints, the retrospective engine never hallucinates, estimates, or synthesizes missing historical data:

| State / Display Badge | Condition | System Behavior |
|-----------------------|-----------|-----------------|
| `"Snapshot not captured at entry for this trade"` | Trade executed before retrospective capture was enabled, or manual entry without an active engine cycle. | `entry_context` is set to `None`. Decision context panel displays honest missing notice. No pseudo-snapshot is fabricated. |
| `"Evaluation data unavailable"` | Trade excursion cannot be computed due to missing market price bars or unbridged state. | `mae`, `mfe`, and `edge_ratio` are set to `null` (`None`). UI displays `"Unavailable"`. |
| `"Model calibration not applicable"` | Discretionary manual trade or uncataloged/custom strategy ID. | Calibration status is `"not_applicable"`. No theoretical curve is invented. |
| `"Insufficient sample in conviction bin (n < 5)"` | Fewer than 5 closed trades recorded in the given conviction bin ($[0.0, 0.2)$, etc.). | Calibration status displays `"insufficient_sample"`. The system refrains from claiming statistical significance. |
| `"Bridge error"` | Paper trade failed synchronization into the analytical transactions store. | Error diagnostic message and failure timestamp are exposed in the modal's diagnostics drawer. |

### Synchronization Bridge & Completeness Telemetry

When paper trades close in `PaperAccountStore`, an atomic database bridge records them into `TransactionsStore` for unified portfolio evaluation.
- **Fail-Open Isolation**: Order fills and closures always succeed. If an error occurs during bridge synchronization, the trade is committed with `bridge_status="failed"` and the error details are recorded for inspection.
- **Completeness Metrics**: The banner at the top of the Retrospective Journal monitors `getBridgeReliability()`, displaying the percentage of successfully bridged trades, total synchronized count, and failure count.


## 23. Paper outcome attribution (`scripts/paper_outcome_report.py`)

The paper ledger is the platform's only source of *realized* results, so it is also what the
signal modules are judged against. `python scripts/paper_outcome_report.py` (read-only; `--json`
for machine output, `--since 2026-11-01` to window it) prints three tables:

- **Strategies** — one row per paper `strategy_id` (`main_pipeline`, `module/<name>` sleeves and
  the `module/control_random` control, forward-test sleeves, `Manual Trade`): closed and open
  counts, win rate, expectancy (mean per-trade return), median hold, a Sharpe proxy, and trades
  per day.
- **Modules** — for each signal module: its own sleeve's expectancy and its *excess over the
  random control* (the question "does this module beat random entries?"), plus how
  `main_pipeline`'s realized return lined up with that module's entry score (rank IC and the
  top-third vs bottom-third expectancy).
- **Forward tests** — each forward-test sleeve's realized numbers beside the latest backtest
  Sharpe (strategy-level, not per variant).

A "-" is never a zero: it means the number is below its minimum sample (5 trades for rates and
expectancy, 10 for the Sharpe proxy and IC) or is missing, and the reasons are printed under the
tables. The Sharpe proxy is `mean/std` of per-trade returns scaled by `sqrt(365.25 / mean hold
days)` -- one slot holding the trades back to back, so holding many positions at once does not
inflate it; it is a comparison aid, not a daily-return Sharpe. The same data feeds the dynamic signal weights:
a module sleeve's excess over control is shrunk by `n / (n + DYNAMIC_WEIGHTS_PAPER_PRIOR_N)`
(default 30) and shown per module in the Strategy Matrix "Dynamic weights" panel, where it only
changes scores if `DYNAMIC_SIGNAL_WEIGHTS_MODE` is `on` (default `shadow`).


## 24. Rule testing

**Where:** Strategies → **Rule Tests** (`/strategies/rule-tests`) is the full screen: pick a study on
the left (S1, S2, S3), read its Overview, Arms, Entries, Pre-registration and Results tabs, and use the
control room below for auto-adoption, rollbacks and the daily read. Before a study's read is frozen
the screen shows progress only; the Entries tab shows how many legs of each entry are open or closed,
never which arm closed, and the Results tab stays locked. The same studies also appear, read-only, on
the Strategy Report Card, section "Rule testing".

**Report Card panels:** Strategy Report Card, section "Rule testing" (read-only). It holds two panels: the
pre-registered rule studies (`GET /strategy/rule-studies`) and the entry-decision log
(`GET /strategy/entry-decisions`). Each panel loads on its own, so one failing does not blank the
other.

### Rule studies (S2, the ATR stop)

A rule study paper-trades the live rule against alternatives on the same entries, as shadow legs
(virtual positions: no orders, no capital, never counted toward the paper track record). Each study
card shows its progress and one **read state**:

| read_state | What it means |
|---|---|
| `collecting` | The planned entries or divergent pairs are not reached yet. Progress only; no results. |
| `read_point_reached_unfrozen` | The read point is reached but nothing is frozen yet. Still no results; the daily timer freezes the read. |
| `read_pending` | The read point is reached but the read cannot be frozen yet. No results yet. |
| `frozen` | The read is frozen and written once. Per-arm results and the verdict show only now. |
| `frozen_unreadable` | A frozen read exists but cannot be parsed. Nothing is shown from it, and the panel says so. |
| `data_unavailable` | Some of the study's data could not be read. Every number that depends on it reads "unavailable", never 0: an unreadable legs store blanks the entries, divergent pairs, agreement and legs-lost share; unreadable real closes blank only the A-shadow agreement. Weeks elapsed is date-derived and always shown. |

**Why the parameters are read-only.** The arms, planned entries, minimum divergent pairs, hard
stop, minimum A-shadow agreement and significance level are pre-registered in
`execution/rule_studies.py` and `docs/experiments/s2_atr_stop.md`. Changing them after data comes
in would void the pre-registration, so changing one is a docs plus code change, not a form.

**The setting a study reads is different.** The live value of `PAPER_PIPELINE_ATR_STOP_MULTIPLE` is
still edited in Paper Broker, Trade-quality controls (the card links there). If it no longer
equals the control arm's value, the study is **paused**: no new legs open and existing legs run to
exit. The card and the controls row both show the live value, the arm value and what to do.
**To resume,** set the setting back to the control arm's value; the next cycle opens legs again.
A setting that cannot be read also pauses the study (it fails closed).

**Frozen read.** The daily rule-evidence timer (`scripts/com.investyo.daily-rule-evidence.plist`)
fills the entry-decision outcomes and, once the read point is reached, freezes the study's read to
`OUTPUT_DIR/rule_studies/<study>_read.json`. The webapp never writes it; a page load has no side
effects. Results are shown only from that file, so there is exactly one look at the data.

### Entry decisions (S1, the run-up filter)

The log records every BUY candidate the paper pipeline took or skipped, with the reason, and the
forward return that followed. Skipped-versus-taken differences are descriptive, not causal.
For the S1 study (the 20-day run-up cap) the result is **withheld**: the difference and its
standard error appear only once the study's pre-registered floor (dates, rows, no-bars share,
horizon, all shown in the panel) is met. Until then the panel shows the withheld text and the
progress toward the floor. Other groups are exploratory and carry no multiplicity correction.

The `PAPER_PIPELINE_MAX_RUNUP_20D` row in Trade-quality controls says S1 is measuring that rule.
There is no registered value to compare against, so no mismatch warning is shown.
