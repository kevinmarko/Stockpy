# InvestYo Advisory Platform — Runbook

Operational reference for day-to-day use, incident response, and maintenance.

> **Advisory mode is the project default (`ADVISORY_ONLY=true`).**
> In this mode the pipeline runs end-to-end — data fetch, indicators, forecasts,
> position sizing, HTML report — but **never submits orders to any broker**.
> Sections that describe broker-execution behaviour are marked **⚠ N/A in advisory mode**
> and are retained so future operators who lift the quarantine have a complete reference.
> See `docs/HOW_TO_GUIDE.md → "Advisory-Only Mode"` for the procedure to re-enable
> broker execution.

---

## 0. Everyday Startup (macOS double-click)

The platform's only UI is the Pilots PWA (`webapp/`). The old Streamlit desktop app
(`launch_app.command`, `launch_gui.command`, `legacy/streamlit_command_center/`) was
deleted in 2026-09; git history has it.

**Double-click `launch_webapp.command`** in Finder or the Dock to start the web app. It asks
whether to run against offline mock data (the default) or live data. In live mode it starts
`data_api` (`:8603`) and `metrics_api` (`:8604`) if they aren't already up, starts the
orchestrator daemon (Control API `:8601` + Pilots API `:8602`) when neither port is up, and
writes `webapp/.env.local` so
the app points at them. It does not run the pipeline for you. For a backend that keeps
running with no Terminal window open, see §0.1.

`launch.command` (the old headless `main.py --interval 60` loop) was removed in step 5.4b-ii, and
`main.py` itself was archived to `legacy/main.py` in step 5.5: the orchestrator daemon is the one runtime. For a headless backend use the always-on stack
service (§0.1), or run `.venv/bin/python3 -m desktop.orchestrator_daemon` in a Terminal.

**If `.venv` is missing** (e.g., fresh clone), run `./setup.sh` (creates `.venv` with Python 3.12
via uv and installs `requirements.txt`).

**Running the pipeline from the web app**: the **Pipeline** screen (`/pipeline`) shows the
orchestrator daemon's live status, run history, and dead-letter queue, and has the run
triggers ("Run full advisory pipeline" plus stage-scoped ones). Runs go through the daemon.
The old desktop app's live 0–100% progress bar (`output/progress.json`) has no web app
equivalent yet.

**Run states in "Full run history"** (`pipeline_runs`, since 2026-11-23): `running` (written when
the cycle starts), `succeeded` / `failed` (when it ends), and `interrupted`, which the next daemon
start gives to a run a previous daemon process left `running`. That means a restart or kill
stopped the cycle before it finished (or its final history write failed), so its outcome was
never recorded. It has no finish time or duration. Its outputs may be partial: check the next
cycle's run, not the interrupted one. Restarts inside a cycle are the usual cause, so a run of
`interrupted` rows points at restart churn (RUNBOOK §0.1 / the stack service).

**Strategy validation**: the **Commands** screen (`/commands`) can compose and (with
`COMMAND_EXECUTION_ENABLED=true`) run `scripts.refresh_validations`, including a
"🧪 Bulk Validate All Strategies" button. The **Strategy Health** screen shows validation
results per pilot.

The **daily HTML report** leads with a **"Δ Since Last Run" band**: new BUYs, action
flips, conviction moves (`|Δ| ≥ SNAPSHOT_CONVICTION_DELTA_THRESHOLD`, default 0.20),
holdings added/dropped, and regime changes. Powered by rotated state snapshots in
`output/history/` (pruned after `SNAPSHOT_HISTORY_DAYS=30` days). The band is hidden
on first ever run.

**Not sure what a term means?** The web app's **Help & Glossary** screen (`/help`) has a
searchable glossary, and each screen has a dismissible "How this works" panel.

The **Calibration** screen (`/calibration`) holds the **Decision Journal** (log a decision
per signal; entries go to `output/decision_log.jsonl`) and **Conviction Calibration**
(whether stated conviction scores match empirical win rates per bin). The **Attribution**
screen (`/attribution`) has the **Brinson-Fachler** allocation / selection / interaction
breakdown.

### 0.1 Always-On Backend for the Webapp (recommended)

The Pilots PWA (`webapp/`) is the platform's only frontend (the Streamlit desktop app was
deleted in 2026-09). This subsection is the operator sequence for running the webapp against
the always-on backend stack that already exists in this repo
(`scripts/com.investyo.stack.plist` + `scripts/investyo_stack_service.sh`), so the refresh
loop and APIs keep running with no Terminal window open.

1. **Install (or confirm) the always-on backend stack service** — double-click
   `scripts/install_stack_service.command` (idempotent; safe to re-run). This installs the
   `com.investyo.stack` launchd job (`RunAtLoad` + `KeepAlive`), which starts at login and
   keeps running with no app window open: the orchestrator daemon (warm refresh every ORCHESTRATOR_INTERVAL_SECONDS
   cycles + Control API `:8601`) plus `data_api` (`:8603`) and `metrics_api` (`:8604`) as
   separate processes. It also unloads the older single-run `com.investyo.daily-advisory`
   job, which this supersedes (see §5.1). Verify with `launchctl list | grep com.investyo.stack`
   and `tail -f output/stack_daemon.log`.
2. **Set `PILOTS_API_ENABLED=true` in `.env`** (default `False`) so the same always-on daemon
   process also hosts the Pilots API (`api/pilots_api.py`) on `:8602`, rather than it needing
   a separately-launched `uvicorn` server. This flag is read once at daemon startup — this is
   the one setting genuinely required for the webapp to have a live backend running
   continuously, independent of any window.
3. **Restart the stack so the flag takes effect** — re-run
   `./scripts/install_stack_service.command` (it unloads + reloads `com.investyo.stack`), or
   manually:
   ```bash
   launchctl unload ~/Library/LaunchAgents/com.investyo.stack.plist
   launchctl load   ~/Library/LaunchAgents/com.investyo.stack.plist
   ```
   The same reload (not a `kickstart -k`) is how a change to the plist itself, such as its
   `ProcessType` (`Standard` since 2026-12-07: `docs/known_issues/daemon_background_qos_2026_12.md`),
   takes effect: launchd reads the plist only when the job is loaded.
   **This same restart is required any time you add or change `STATE_API_TOKEN`,
   `FOLLOW_API_TOKEN`, or `ORCHESTRATOR_DAEMON_TOKEN` in `.env`** — every one of these is
   read once at process startup (`pydantic-settings`, no live reload), so an already-running
   backend keeps serving with the OLD value (typically surfacing as a 403 "Command endpoint
   disabled: `<TOKEN>` not configured" even though the token IS set in `.env` on disk) until
   restarted. The in-app "Restart daemon" webapp button **cannot** fix a stale
   `ORCHESTRATOR_DAEMON_TOKEN` on its own — `POST /daemon/restart` is itself gated by that
   same stale token — so this out-of-band restart is the only way out of that specific trap.

   **If you also run `launch_webapp.command` in live mode, check which process actually owns
   each port before assuming the stack restart above was enough**: `launch_webapp.command`'s
   `_start_api` helper only starts `api.pilots_api:app` / `api.control_api:app` / etc. as their
   own standalone `uvicorn` processes when nothing is already listening on that port — if one
   is already up, it silently *reuses* it rather than restarting it, even on a later re-run of
   `launch_webapp.command`. So a standalone process started this way can end up outliving (and
   never being touched by) a `com.investyo.stack` restart. Confirm with:
   ```bash
   lsof -nP -iTCP:8601,8602,8603,8604 -sTCP:LISTEN
   ```
   and cross-reference each PID's start time (`ps -p <pid> -o lstart,command`) against your
   `.env` edit time — anything older needs killing and relaunching by hand (or via
   `launch_webapp.command`, once the stale one is gone) before it will pick up the new token.
4. **Point the webapp at the live backend** — per `webapp/README.md`: set
   `VITE_USE_MOCK=false` (default `true`) in `webapp/.env.local`, plus `VITE_API_BASE_URL`
   (default `http://localhost:8602`) / `VITE_API_TOKEN` if they differ from the defaults, then
   `npm run dev` (or build/serve for a standing install). No component code changes —
   `src/api/client.ts` is the single mock/live switch point.

**What this does NOT require**: no data-layer or pipeline change. The whole sequence above
is: one `.env` flag, confirming a launchd service that already ships in this repo, and the
two webapp env vars `webapp/README.md` already documents for its own mock↔live switch.

### 0.2 Caddy + Tailscale (Remote/Production Access)

Once the always-on backend stack from §0.1 is running, `investyo_stack_service.sh` also starts
a **Caddy** reverse proxy on **`127.0.0.1:8888`** (`scripts/Caddyfile`, deliberately
loopback-only — see the comment at the top of that file) that fronts all four backend ports
(Pilots API `:8602` under `/svc/*`, Data API `:8603`, Metrics API `:8604`, Control API `:8601`)
plus the built Pilots PWA static bundle (`webapp/dist`) — a single port to reach the whole
platform from a phone or another machine on your **Tailscale** tailnet, over HTTPS, without
opening anything to the public internet **or your local LAN** (Caddy itself never listens on
anything but loopback; `tailscale serve` in step 3 below is the only thing that publishes it,
and only to devices signed into your own tailnet).

1. **Sign in to Tailscale** (one-time, if not already): `sudo brew services start tailscale &&
   sudo tailscale up`, then confirm with `tailscale status` (note the MagicDNS hostname it
   prints, e.g. `your-machine.your-tailnet.ts.net` — you'll need it in step 6). Also install and
   sign in to the Tailscale app on your phone/other device.
2. **Install Caddy** (one-time): `brew install caddy`. Verify: `caddy version`.
3. **Build the webapp bundle** (whenever `webapp/` source has changed): `./scripts/build_webapp_prod.sh`.
   This is a manual/pre-deploy step, not run automatically by the stack service (mirrors how
   `.venv` is built once by `setup.sh`, not rebuilt on every service start) — if `webapp/dist`
   is missing, the stack service now warns and skips starting Caddy rather than serving a 404
   (see the guard in `scripts/investyo_stack_service.sh`).
   **This script also owns `webapp/.env.production.local`** (the build-time config that points
   the built bundle at your Tailscale origin instead of `localhost` — see `webapp/.env.example`)
   — on first run it auto-generates that file from `tailscale status` (step 1 must already be
   done), and on every run it refuses to build at all if `VITE_USE_MOCK` isn't explicitly
   `false` in it, so this can never silently ship a build that fabricates mock data instead of
   showing your live backend. The file is gitignored (`*.local`) and safe to hand-edit; delete
   it to force regeneration against the current Tailscale hostname.
4. **Expose the proxy over Tailscale** (**one-time, per machine** — not a per-start step):
   ```bash
   tailscale serve --bg --https=443 / http://127.0.0.1:8888
   ```
   This config is **persistent**: it survives reboots and `tailscale down`/`up` cycles, and is
   only cleared by `tailscale serve reset` or a full `tailscale logout`. Verify anytime with:
   ```bash
   tailscale serve status
   # https://<your-machine>.<your-tailnet>.ts.net (tailnet only)
   # |-- / proxy http://127.0.0.1:8888
   ```
5. **Restart (or just confirm) the stack service** so Caddy picks up a freshly-built `webapp/dist`
   — same restart sequence as §0.1 step 3. Caddy itself starts/stops automatically as part of
   `investyo_stack_service.sh`; there is no separate launchd job for it.
6. **Reach it**: `https://<your-machine>.<your-tailnet>.ts.net/` from any device signed into the
   same tailnet (phone, laptop, etc.) — no VPN config, no port-forwarding, no public exposure.
   **The first load from a new device shows a `TokenGate` prompt** — this is a non-loopback
   origin, so the webapp asks for the backend's `STATE_API_TOKEN` once (stored only in
   `sessionStorage`, never baked into the build — see `webapp/src/components/TokenGate.tsx`).
   Get the value from `.env`'s `STATE_API_TOKEN` on this machine (not from a chat transcript or
   any tool that might echo it) and enter it there.

**Troubleshooting**:
```bash
tail -f output/stack_caddy.log            # Caddy's own stdout/stderr
tailscale serve status                    # confirm the tailnet mapping is still active
curl -sf http://localhost:8888/           # confirm Caddy itself is serving locally
curl -sf https://<tailnet-hostname>/      # confirm the Tailscale path end-to-end
```
If `output/stack_caddy.log` doesn't exist and `stack_daemon.log`/the other two logs show the
rest of the stack came up fine, check for a `WARNING: caddy binary not found` or
`WARNING: webapp/dist/index.html not found` line in the service's own stderr (`launchctl list`
→ check the job's `StandardErrorPath`, or `output/` if using the older foreground launcher) —
Caddy is deliberately optional and skips itself rather than crash-looping the whole stack over
a missing binary or an unbuilt bundle (see the guard comment in
`scripts/investyo_stack_service.sh`). If the page loads but shows stale/fabricated-looking data,
check `webapp/.env.production.local`'s `VITE_USE_MOCK` — `scripts/build_webapp_prod.sh` refuses
to build with it unset/true, but a build produced before that guard existed could still be
sitting in `webapp/dist`; rebuild.

---

## 1. ⚠ N/A in Advisory Mode — Paper → Live Switch

> **This section is suppressed while `ADVISORY_ONLY=true`.**
> The pre-launch readiness check (`scripts/preflight_check.py`) automatically skips seven
> checks: three broker-readiness checks (`paper_trading_mode`,
> `dry_run_disabled`, `paper_trading_duration`), three
> runtime-state checks that are false-positives in advisory mode (`heartbeat_fresh`,
> `validation_reports`, `no_unexpected_risk_blocks`) and the warning-only
> `validation_reports_research` line — and instead passes a single
> `advisory_only_active` check. `robinhood_execution_mode` and `state_snapshot_fresh` are
> never auto-skipped (see the Robinhood Execution Bridge section below).

**To re-enable broker execution (future use):**

1. Set `ADVISORY_ONLY=false` in `.env`.
2. Re-run `python scripts/preflight_check.py` — it now enforces all broker-readiness
   checks, including `paper_trading_duration` (≥ 90 days).
3. Follow the original paper→live procedure documented below once all checks pass.

> **Alpaca was removed 2026-09-30.** The automated pipeline's only broker is the local
> FMP paper ledger. With `PAPER_TRADING=false` and `ADVISORY_ONLY=false` (an old
> `ALPACA_PAPER=false` in `.env` is an alias) `resolve_broker_backend()` returns None and the
> pipeline places **no orders** — it logs CRITICAL and sends an alert. Real money moves
> only through the Robinhood execution queue (sections below), with per-trade human
> confirmation. The steps below therefore cover the paper posture and the going-live
> posture check, not a live Alpaca cut-over.

### Pre-switch (T-1 day) — ⚠ BROKER EXECUTION REQUIRED

1. Complete every item in `docs/GO_LIVE_CHECKLIST.md`.
2. Run `python scripts/preflight_check.py` — must exit **0** (all checks including broker
   ones must pass; `advisory_only_active` will warn that `ADVISORY_ONLY=False`).
3. Notify all stakeholders that live trading begins the next session.
4. Ensure the kill switch is **INACTIVE**: `python -m execution.kill_switch --status`

### Day-of switch (pre-market, ≥ 30 min before open) — ⚠ BROKER EXECUTION REQUIRED

1. Rotate `.env` values: **`PAPER_TRADING=false`** and **`ADVISORY_ONLY=false`** (going-live posture).
2. Verify via Settings → General (or `from settings
   import settings; assert settings.PAPER_TRADING is False`).
3. Start the orchestrator in **dry-run** once:
   ```
   python3 main_orchestrator.py --dry-run
   ```
   Expect the CRITICAL log and alert `no automated broker when going live` — that is the
   correct, fail-closed behavior (no orders are placed by the automated pipeline).
   `--dry-run` stops broker orders only: in `primary` mode this standalone cycle still writes the real
   execution queue, runs the watch engine and sends pushes. `make verify`'s cycle
   (`scripts/step5_4_verify_cycle.py`) forces the queue mode off and suppresses alerts, so it avoids those
   side effects but will not show you this alert either.
4. Place real orders only via the Robinhood execution queue (see the Robinhood Execution
   Bridge sections), one human confirmation per trade.
5. Confirm the Robinhood account positions against `transactions_store` after each fill.

**Switching back to Paper / Simulation** works identically — pick the other mode on
Settings → General, or set `PAPER_TRADING=true`. Setting `ADVISORY_ONLY=true` returns the
platform to the default quarantine state regardless of `PAPER_TRADING`.

---

## 1.1 Phone Push Alerts (ntfy.sh)

The daemon sends push notifications via ntfy.sh (`alerting.py`). Configure once; no
account required.

**Setup**:

1. Install the **ntfy** app (iOS / Android).
2. In `.env`: set `NTFY_TOPIC` to a long random string (e.g. `investyo-abc123xyz`).
3. In the ntfy app: subscribe to that exact topic name.

**What you will receive**:

| Notification | Priority | When |
|---|---|---|
| ⚠ Errors Detected | HIGH (audible) | Any symbol-level pipeline failure |
| ✓ Refresh Complete | Default | Once per launch |

The error alert lists the failing symbol and pipeline stage so you can triage without
opening the log. In `--interval` mode, the "refresh complete" alert fires only on the
first clean cycle to avoid spam.

**If you get an error alert**:

1. Check `logs/investyo.log` for the ERROR line — it will name the symbol, stage, and
   exception.
2. If the problem is a single bad ticker (data gap, API timeout), it is automatically
   dead-lettered — the run continues and other symbols are unaffected. No action required
   unless it persists.
3. If ALL symbols are failing, check network connectivity, FRED API key, and market data
   provider keys.

---

## 2. Pre-Market Checklist (Daily Advisory Run)

Run this EVERY trading morning before 09:00 ET:

| Check | Command / Action |
|-------|-----------------|
| **Start pipeline** | Web app **Pipeline** screen → "Run full advisory pipeline" (needs the backend from §0.1), or `python -c "from shared import daemon_client as d; print(d.trigger_run())"` |
| Advisory mode active | Web app status banner shows "Advisory Only Mode (Live Execution Disabled)" |
| Heartbeat recent | `ls -la output/heartbeat.txt` (< 2 h old); or web app **Mission Control** → Heartbeat |
| Preflight pass | `python scripts/preflight_check.py` (exit 0; `advisory_only_active` = PASS) |
| Live-weight deployability | In the preflight output, `live_weight_deployability` (WARN, never FAIL) lists signal modules that carry live weight but are `failed`, `unknown` or `never_validated`, with weight, PBO/DSR/Sharpe/MaxDD and run date. It changes nothing; disabling a module is the operator's call (`DISABLED_SIGNAL_MODULES`). The same list is in `state_snapshot.json` as `live_weight_deployability`. |
| Account snapshot fresh | Approve the daemon's 08:40 ET Robinhood push (§5.1a); if the snapshot is still > 20 h old, web app **Portfolio** → Refresh |
| Holdings & P&L sane | Web app **Portfolio** screen — equity, buying power, per-position unrealized P&L. If empty, force refresh above. |
| No dead-letter failures | Web app **Pipeline** screen → Dead-Letter Queue (all symbols completed) |
| Δ Since Last Run reviewed | Open `output/daily_report_dashboard.html` (or the webapp) — check top band for unexpected action flips or conviction drops |
| Regime & VIX checked | Web app **Mission Control** → regime telemetry (Sahm Rule / HY OAS / VIX / regime) |
| Conviction calibration glanced | Web app **Calibration** screen → Conviction Calibration (win-rate bars near the diagonal) |
| **(post-deploy only)** DB tables landing in one place | After any deploy touching DB-path resolution (e.g. `settings.LOCAL_DATA_ROOT`-related changes): a daemon restart without error is NOT proof every code path picked up the new path — verify by direct inspection (`lsof` on the DB file, compare row counts/mtimes across old and new locations) that all tables are writing to the same, expected DB. See `docs/known_issues/forecast_tracker_local_data_root_split.md` for the concrete precedent (`forecast_errors` kept writing to the old DB for hours after a restart while every other table had moved). |

---

## 3. Incident Response

For systematic bug diagnosis, vulnerability classification, and root-cause investigation protocols, follow the [Stockpy Bug Hunting Process](BUG_HUNTING_PROCESS.md). Run `python scripts/bug_hunter.py` to execute automated static AST checks, webapp typechecks, and test verification gates.

### 3.1 Stale Account Snapshot

**Symptom**: Holdings & P&L panel shows `Snapshot age: Xh` > 20 h, or
`data/robinhood_portfolio.fetch_account_snapshot()` warns
`"Using stale cache (Xh old)"`. The "Δ Since Last Run" band may show incorrect
`added_holdings` / `dropped_holdings` because position changes haven't been picked up.

**Immediate action**:

Force a live Robinhood refresh (bypasses the 20-h daily cache) from the web app: Settings → **🔑 Brokers & Keys** → Robinhood refresh (`POST /brokerage/refresh` on the Pilots API; same
`force=True` fetch, via the device-approval login flow). The daemon's 08:40 ET scheduled login
(§5.1a) does the same every weekday morning. (`main.py --refresh-account` no longer exists.)

**Verify**:

```bash
python3 -c "
from data.robinhood_portfolio import fetch_account_snapshot
snap = fetch_account_snapshot(force=True)
print(f'Fetched at: {snap.fetched_at}  Positions: {len(snap.positions)}')
"
```

**Root causes to check**:

| Cause | Fix |
|-------|-----|
| Robinhood device-approval challenge triggered | Use the webapp's Settings → Brokers → Refresh (`POST /brokerage/refresh`; the daemon's 08:40 ET scheduled login drives the same isolated login worker) and approve the login on your phone within `RH_LOGIN_DEADLINE_SECONDS` (180s default) |
| No approval arrived before the deadline | Nothing was saved (see `docs/known_issues/robinhood_device_approval_login_hang_risk.md`); just retry — the login worker never leaves a half-authenticated state behind |
| `RH_USERNAME` / `RH_PASSWORD` invalid | Verify credentials; Robinhood sometimes forces a password reset after a security event |
| Network partition during overnight run | Retry manually; stale cache is returned (not an error) on live-fetch failure — the platform degrades gracefully |
| Cache file corrupt | Delete `cache/account_snapshot.json` and re-run; a missing cache triggers a live fetch |

**When to escalate**: if live fetch fails AND no cache exists, the platform logs an error
and evaluates only watchlist symbols (held positions are temporarily missing from the
universe). Verify the next run picks up holdings again; if not, check Robinhood API
availability.

---

### 3.2 Missing Recommendation for Held Symbol

**Symptom**: The HTML report or observability dashboard shows one of your Robinhood
holdings without an Action Signal (blank, `—`, or `PARTIAL` data quality), while other
symbols completed normally. The web app **Pipeline** screen's Dead-Letter Queue may show the
symbol with a stage and exception.

**Immediate action**:

1. Open the web app **Pipeline** screen → Dead-Letter Queue. Note the `stage` and `error`
   for the affected symbol.
2. Click **Retry** next to the symbol (needs `DEAD_LETTER_RETRY_ENABLED` and the command
   token) — this re-runs only that ticker.
3. If retry also fails, check the error:

| Stage | Common cause | Fix |
|-------|-------------|-----|
| `dto_construction` | Price history unavailable (ticker delisted, bad symbol, market closed) | Confirm the symbol is valid and the market is open; check `data.market_data.get_provider()` |
| `strategy` | GARCH exception | See §3.7 (GJR-GARCH warning); verify `volatility/garch.py::GarchVolatilityEstimator` |
| `forecasting` | ARIMA, Holt-Winters or Monte Carlo diverged (the CNN-LSTM was archived 2026-12 and no longer runs; no `cnn_lstm` rows are written) | Run `python3 -m pytest tests/test_forecasting_lookahead.py tests/test_forecast_rebuild_f2.py -v`; check model inputs for NaN |
| `results` | Schema validation failure | Run `python scripts/preflight_check.py`; check `config.COLUMN_SCHEMA` for missing key |

4. If the failure is persistent (> 2 consecutive runs), reduce position exposure manually
   and add a note to `output/decision_log.jsonl` via the Decision Journal ("modified —
   pipeline unable to evaluate").

**Held-symbol safety rule**: A held symbol that fails market-data probe is classified
`EQUITY_ONLY` (not `UNCOVERED`) by `data.portfolio_sync.build_sync_report()`. Its
cost-basis-anchored equity is preserved in the Holdings view (`qty × avg_cost`) — no
fabricated current price. The equity view stays accurate even while the signal pipeline
cannot evaluate the symbol.

**When to escalate**: if the same held symbol fails for > 5 consecutive trading days AND
represents > 5% of portfolio equity, re-evaluate the position manually using external
sources. The platform is advisory; the operator retains all execution decisions.

---

### 3.3 Calibration Score Dropping Below Threshold

**Symptom**: web app **Calibration** screen → Conviction Calibration shows the reliability diagram's bars
systematically below the diagonal (the system claims high conviction but actual win rates
are lower). The Calibration Error (MAE) KPI climbs above `0.10` (10 pp average
discrepancy between stated conviction and empirical win rate).

**What this means**: The advisory signals have become over-confident. The strategy's
stated conviction scores no longer reflect empirical accuracy. Left unchecked, the
calibration tracker (Tier 1.2) will flag this; the Decision Journal will show more
"passed" entries than "acted" if the operator has been manually discounting signals.

**Diagnostic steps**:

```bash
# 1. Check how many conviction-annotated closed trades underpin the bins
python3 -c "
from transactions_store import TransactionsStore
from evaluation_engine import calibration_curve
store = TransactionsStore()
df = calibration_curve(store, n_bins=10, min_trades_per_bin=5)
print(df[['bin_center', 'win_rate', 'count', 'perfect_calibration']].to_string())
"
```

```bash
# 2. Check which signal modules are active and their weights
python3 -c "
from signals.registry import global_registry
from settings import settings
for name, mod in global_registry.get_all().items():
    w = settings.SIGNAL_WEIGHTS.get(name, 0)
    print(f'{name}: weight={w}')
"
```

**Response by severity**:

| MAE | Response |
|-----|----------|
| 0.05–0.10 | Monitor. Check if a specific conviction bucket (e.g. 0.7–0.8) is systematically wrong; reduce weight on the corresponding signal module via the web app's Settings → Strategy screen. |
| 0.10–0.15 | Re-run the strategy validation harness: `python -m validation.harness --strategy <name> --start 2015-01-01 --end 2024-12-31`. If PBO > 0.50 or DSR < 0.95, the strategy is no longer deployable. Reduce its `SIGNAL_WEIGHTS` entry to `0` until the next retrain cycle. |
| > 0.15 | Disable the strategy module via the web app's Settings → Strategy screen (`DISABLED_SIGNAL_MODULES`). Document the degradation in `output/decision_log.jsonl` (entry type: "modified"). Alert to re-evaluate the regime and signal architecture. |

**Minimum data requirement**: bins with fewer than 5 trades show `NaN` win rate (never
fabricated). A calibration MAE reading is only reliable once at least 30 conviction-
annotated closed trades exist. Before that threshold, the calibration diagram is
informational only — do not act on single-bin anomalies.

**Re-calibration procedure** (after signal weights are adjusted):

1. Run the pipeline for 5–10 trading sessions to accumulate new conviction-annotated
   trades (ensure `conviction` is being passed to `record_trade()` — check
   `transactions_store.TransactionsStore.record_trade`).
2. Re-check the calibration diagram. If MAE recovers below 0.10, remove the restriction.
3. If MAE does not improve, run the full validation harness and consider strategy
   retirement.

---

### 3.4 Validation Report Missing for Active Strategy

**Symptom**: Dashboard shows "No validation reports" OR `preflight_check.py` fails
`check_validation_reports` — OR you receive the daily
`scripts/preflight_check.py --validation-staleness-only` CRITICAL alert
(§5.4).

Reports are re-generated automatically every month (§5.4) and checked for
staleness every day, so seeing this should now mean the monthly cron job
itself stopped running (crontab not installed on the host, `.venv` broken,
network/yfinance outage, etc.) rather than someone simply forgetting to run
it — check `logs/validations.log` on the host first.

**What the check judges (since 2026-11-21).** `check_validation_reports`
(blocking, same name as before) judges only the strategy that places orders:
`main_pipeline`, through `execution/validation_owner.py::resolve_validation`.
The live paper-rules settings (`HMM_REGIME_CALIBRATION_ENABLED` and the
calibration T/k/w, `PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY`,
`PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR`, `PAPER_PIPELINE_ATR_STOP_MULTIPLE`
with its cooldown, `PAPER_PIPELINE_MAX_RUNUP_20D`) are matched to one of the
pre-registered `validation/paper_rules_replay.VARIANTS`, and it PASSes only when
`reports/paper_rules_family_validation_summary.json` is `deployable=True`,
dated within 30 days, **and** that variant passes on its own (family-deflated
DSR > 0.95, Sharpe > 0.5, MaxDD < 30% — read from the side report
`reports/paper_rules_family_paper_rules_diagnostics.json`, which the validation run
writes next to the summary; thresholds from `validation/thresholds.py`). The side
report must come from the same run: its `replay_span` must equal the summary's
`start_date`..`end_date`, otherwise preflight FAILs with "diagnostics are from a
different run" and names both spans. The PASS
line names the variant and its numbers. FAIL reasons are exact: file not found,
stale, family not deployable, "live config = variant V0, which fails on its
own: …", "matches no pre-registered variant (unvalidated)", or a calibration
cell mismatch. The earnings blackout and the cold-start probe weight cannot be
replayed; when on they are named after `| not replayed:` rather than treated as
validated. A registry that won't import, or one without `paper_rules_family`,
still FAILs (fail closed).

**Reading the disclosures (2026-11-23).** A reason ending `; replay active span N of M days since DATE,
active-span Sharpe S` says how much of the replay the live variant actually traded (N runs from its
first non-zero return to the last replay date) and is disclosure only, so a small N means "little
evidence either way", not "performs badly", and the verdict stays the full-sample numbers; on the
`validation_reports_research` line, `(OOS paths valid N/M)` after a `deployable=False` entry means
that entry's standalone CPCV Sharpe/MaxDD average only the N of M paths in which it traded, so don't
read them as full-history figures (both are absent on reports written before 2026-11-23; why in
`docs/VALIDATION_STRATEGY_FIX_LOG.md`, 2026-11-23).

Every other registered strategy is reported on a separate, **warning-only**
line, `validation_reports_research`: research candidates that honestly FAIL,
control variants, stale or missing reports — listed by name, never blocking
the exit code. It also discloses the order sources with **no** validation
owner (the Robinhood `advisory`/`composed` queue, `flatten_on_kill`, MCP
agent orders): no backtest covers those, and the check says so instead of
passing them. Before 2026-11-21 the single check required all ~30 registered
strategies to be deployable, so one honest research FAIL kept it red forever
(`docs/known_issues/validation_gate_wrong_population_2026_11.md`).

**Order-time enforcement is opt-in.** `RISK_GATE_VALIDATION_OWNER_ENABLED`
(default `false`, a `DANGEROUS_KEYS` member) makes the daemon resolve the same
verdict once per cycle and pass it to the risk gate's `minimum_validation`
check: a non-pass withholds every `main_pipeline` BUY that cycle (telemetry
WARNING "Validation owner: main_pipeline BUYs withheld this cycle -- …");
exits, ATR stops and RISK REDUCE always run (`minimum_validation` never blocks
a SELL). Turning it on while the live variant fails stops new paper entries —
and so the paper track-record count — until the config or the result
changes. Turn it on/off from the Feature Flags screen (typed confirmation);
rollback is setting it back to `false` (takes effect next cycle). It ships off
as an operator-approved exception to the features-ship-on policy. Since #1249
the live defaults (calibrated HMM + 3/day + 2/sector + 2.5× ATR stop + 0.10
run-up filter) map to replay variant **V3X** (`paper_rules_v3x_caps_stop_runup`,
registered 2026-11-21). Until the family is re-run with it, the check FAILs with
"paper_rules_family: no diagnostics for variant V3X" and the flag would withhold
every BUY. Re-run on the Mac (network + full history; ~10% longer than the last
family run), then check preflight:
```bash
python -m scripts.refresh_validations --strategies paper_rules_family,paper_rules_v3x_caps_stop_runup --start 2005-01-01 --workers 1 --json
python scripts/preflight_check.py
```
V3X PASS → turning the flag on is safe to consider. V3X FAIL → the live
configuration is not validated; turning the flag on would stop paper BUYs.
**Result 2026-11-21: V3X FAIL.** Keep the flag off; see `docs/VALIDATION_STRATEGY_FIX_LOG.md`.
Two different V3X numbers exist; don't compare one with the other:
- **What preflight judges** (from the `_paper_rules_diagnostics.json` side report): the
  full-sample replay Sharpe and the DSR deflated for the family's effective trials (15).
  2026-11-21 run: full-sample Sharpe 0.107. 2026-11-23 re-run, as preflight printed it:
  Sharpe 0.134, DSR(15 trials) 0.132.
- **The single-variant harness entry** `paper_rules_v3x_caps_stop_runup`: the CPCV Sharpe and
  a one-trial DSR. 2026-11-21: Sharpe 0.326, DSR 0.919, MaxDD 2.1%, PBO 0.000. Preflight never
  shows these numbers.

A DSR deflated for 15 trials sits far below a one-trial DSR on the same returns. So "0.919 then,
0.132 now" is two measurements, not a decline.

**Immediate action**:

1. Do NOT weight the strategy heavily until a fresh report is generated.
2. Re-run the validation by hand rather than waiting for next month's cron slot:
   ```bash
   python -m scripts.refresh_validations --strategies <name> --workers 4
   # or, to re-run every registered strategy at once:
   ./scripts/refresh_validations.sh
   ```
3. If the strategy fails validation (PBO ≥ 0.50 OR DSR < 0.95 OR Sharpe < 0.50 OR
   MaxDD ≥ 30%), set its weight to 0 in `settings.SIGNAL_WEIGHTS` via the Strategy
   Matrix tab.
4. If the report was simply stale (the strategy itself still passes once
   re-run), also check why the monthly cron job didn't produce it —
   confirm `crontab -l` on the host actually contains the entries from
   `deploy/crontab.txt` (§5.4).

---

### 3.5 Portfolio Heat Exceeding Limit

**Symptom**: In a live-execution context, the risk gate would block new BUY orders with
`"portfolio_heat"` reason. In advisory mode the gate is informational — no orders are
submitted — but the observability dashboard still surfaces the heat metric.

**Normal response**: Review open positions to understand the source of adverse P&L.
The gate (when re-enabled) unblocks automatically once heat drops below
`settings.MAX_PORTFOLIO_HEAT`. No action required unless you are tracking this as an
overlay decision.

---

### 3.5b "RH_USERNAME is missing" but `.env` has it set

**Historical note (fixed 2026-08):** this section originally documented a real bug with
two independent causes, both now fixed. It's kept below in case a *new* variant of the
symptom resurfaces — the verify step at the bottom is the fast way to tell whether you're
looking at a genuine regression or something else.

**Symptom**: Log shows `ERROR - Live Robinhood fetch failed: Required environment
variable 'RH_USERNAME' is missing or empty` — yet your `.env` clearly contains
`RH_USERNAME=...`.

**Root cause #1 (fixed): `os.environ` read instead of `settings.X`.** `pydantic-settings`
reads `.env` into `Settings()` but does NOT propagate values to `os.environ`.
`data/robinhood_portfolio.py` used to read credentials via `os.environ.get()` directly,
so it saw empty strings unless `load_dotenv()` had been called first. Fixed: credentials
are now read via `settings.settings.RH_USERNAME`/`RH_PASSWORD`
(`_require_setting`, renamed from `_require_env`) — which loads `.env` independently
through pydantic-settings' own mechanism and needs no `load_dotenv()` call to see a
value at all.

**Root cause #2 (fixed): three `.env` locators disagreeing.** Even where `load_dotenv()`
*was* called, it used to be a bare `load_dotenv()` — which resolves the file via
`find_dotenv()`, walking UP from the calling file's directory. In a git worktree with no
`.env` of its own, this silently found a PARENT checkout's `.env` instead — the wrong
file, correctly reported as "missing" for a key that was only ever set in the *real*
`.env`. Fixed: `settings.ENV_PATH` (`Path(__file__).resolve().parent / ".env"`, anchored
at `settings.py`'s own location, not the process CWD or a directory walk) is now the
single anchor every `.env` locator in the codebase imports — `main_orchestrator.py`
(and, until its step 5.5 archival, `main.py`), `desktop/orchestrator_daemon.py`, all five
standalone `api/*.py` FastAPI services, and every `scripts/*.py` entry point (via the new
`scripts/_bootstrap.py::bootstrap()` — see §3.5c below) all pass `ENV_PATH` explicitly.

**Verify**:

```bash
.venv/bin/python3 -m pytest tests/test_env_loading.py tests/test_robinhood_portfolio.py -v
```

All tests must PASS. If any fail, a regression has returned. A quick manual check from
any directory:

```bash
.venv/bin/python3 -c "from settings import settings; print('RH:', bool(settings.RH_USERNAME))"
```

should print `RH: True` if `.env` (next to `settings.py`, i.e. the repo root) has
`RH_USERNAME` set — regardless of your current working directory or which worktree you
run it from.

**Companion symptoms**:

- Robinhood login now uses device-approval push (2026-08) — there is no MFA secret to
  configure at all. Set `RH_USERNAME`/`RH_PASSWORD` only; approve the login attempt by
  tapping the notification in the Robinhood app. See
  `docs/known_issues/robinhood_device_approval_login_hang_risk.md`.
- `WATCHLIST` unset AND no `watchlist.txt` AND no held positions AND `settings.DEFAULT_TICKERS`
  empty → empty universe. Fix with: `WATCHLIST=SPY,QQQ,AAPL` in `.env`, `watchlist.txt`
  (one ticker per line), or `DEFAULT_TICKERS`. (The Sheet2-column-A Google Sheet
  last-resort fallback this used to also list was retired to `legacy/` in step 4e,
  2026-09 — see `legacy/README.md`.)
- First line of `.env` is a comment without `#` prefix → `python-dotenv could not parse
  statement starting at line 1`. Prefix the line with `#`.
- Running from a git worktree that has never had `.env` copied/symlinked into it: `.env`
  lives next to `settings.py` in the checkout you're actually running from (not shared
  automatically across worktrees, same as `.venv` — both are gitignored, per-checkout
  artifacts). Copy or hand-populate a `.env` in that worktree, or run from the primary
  checkout instead.

---

### 3.5c A `scripts/*.py` backfill script fails with a missing-package error under a bare `python3`

**Symptom**: `python3 scripts/backfill_news_history.py` (or any other `scripts/*.py`
entry point) fails with a `ModuleNotFoundError`, or a dependency that's clearly installed
in `.venv` behaves as if it's "not installed" (e.g. a `pandas`/`yfinance` import error
even though it is present in `.venv`).

**Root cause**: the invoking `python3` is not `.venv`'s interpreter (e.g. Homebrew or
system Python), which lacks project-only dependencies. `main_orchestrator.py`
self-correct via its own venv-reexec guard at module top; before 2026-08, no script
under `scripts/` did.

**Fix**: every `scripts/*.py` entry point now calls `scripts/_bootstrap.py::bootstrap()`,
which re-execs the process under `.venv`'s interpreter (if not already there) before
loading `.env`, mirroring `main_orchestrator.py`'s guard exactly. Running any script with a bare
`python3 scripts/whatever.py` now self-corrects automatically — no `source .venv/bin/
activate` or `.venv/bin/python3` prefix required, though either still works.

**Verify**:

```bash
.venv/bin/python3 -m pytest tests/test_scripts_bootstrap.py -v
```

All tests must PASS — this file statically confirms every `scripts/*.py` file actually
calls `bootstrap()` somewhere in its source.

---

### 3.6 HMM Says High Risk-Off

**Symptom**: HMM risk-on probability < `1 - HMM_RISK_OFF_BLOCK_THRESHOLD` (default 0.80);
in a live-execution context this would block BUY orders with `"hmm_regime"` reason. In
advisory mode this is surfaced as a macro-regime indicator only.

**Normal response**: Monitor. The gate clears automatically as the HMM model updates.
SELL signals are never blocked by the HMM gate. Do not override unless you have high
conviction the HMM is wrong AND documented reasoning.

**Calibrated measure (`HMM_REGIME_CALIBRATION_ENABLED`, default on since 2026-11-21).** When on, the HMM value
behind this gate, the sizing multiplier, the RISK ON downgrade and the RECESSION kill-switch
agreement is the calibrated measure, not the raw P(bull): mean-labelled states, tempered and
k-session-averaged filtered posteriors, and `risk_on = 1 - (HMM_SIDEWAYS_RISK_WEIGHT*P(sideways) +
P(bear))`, with today's partial bar dropped. To compare it with the raw value, read
`OUTPUT_DIR/hmm_regime_calibration.json` (`raw_risk_on_probability` vs `risk_on_probability`,
`labels_ambiguous`, `fit_id`) or the daemon log line `HMM regime calibration: raw P(bull)=...`.
`state_snapshot.json`'s `hmm_risk_on_probability` shows the calibrated value while the flag is on.
`risk_on_probability: null` with `labels_ambiguous: true` means new entries are sized at 0 while
the gate itself passes. **Rollback:** set `HMM_REGIME_CALIBRATION_ENABLED=False` (Settings ->
Feature Flags; typed confirmation). The next cycle reads the raw value again. The rest of the
detail is in `docs/regime_model_tuning_guide.md` ("Calibrated regime measure (opt-in)").

**Bear-regime size-down (`HMM_REGIME_GATE_MODE`, default `size_down` since 2026-11-23).** In the
default mode a high risk-off reading no longer blocks longs: `hmm_regime` passes with
`size-down mode: HMM risk-off=X > T — sized by regime multiplier (floor F)`, the regime sizing
multiplier is floored at `HMM_BEAR_MIN_SIZE_MULTIPLIER` (0.25), the advisory VIX/Sahm soft-gate
penalty is `ADVISORY_MACRO_SCORE_PENALTY` (10) and an advisory BUY's size is multiplied by the same
floored factor, and the agentic preflight drops its `REGIME_RISK_OFF` veto (stale, unavailable and
flipped-regime vetoes stay). StrategyEngine's VIX/Sahm kill-switch HOLD now follows
`MACRO_REGIME_GATE_ENABLED`, but still forces HOLD on `data_unavailable`, RECESSION and CREDIT EVENT.
**Rollback:** set `HMM_REGIME_GATE_MODE=block` (Settings -> typed confirmation; it lives in the
runtime flags store). The daemon re-reads the store each wake, so the next cycle blocks again
with no restart; the agentic preflight reads it on its next run. `block` restores every
pre-2026-11-23 behavior except the StrategyEngine flag fix.

---

### 3.7 "GJR-GARCH failed to converge" Warning

**Symptom**: Log shows `WARNING - GJR-GARCH failed to converge: ... Falling back to
20-day historical standard deviation.`

**Not a data-quantity problem** in most cases. If the message contains a Python
`TypeError` / `unexpected keyword argument`, it is an **API mismatch**:

**Fix (API break)**: `volatility/garch.py::GarchVolatilityEstimator.estimate_gjr_garch_volatility()` must call
`model.fit(update_freq=0, disp='off')` with NO `method=` kwarg. `arch ≥ 8.0` removed
it. Confirm:

```bash
.venv/bin/python3 -m pytest tests/test_quantitative_models.py -k garch -v
```

Both GARCH tests must PASS with no `arch` warning.

---

### 3.8 ⚠ N/A in Advisory Mode — Reconciliation Drift

> Reconciliation drift (`CRITICAL: RECONCILIATION DRIFT`) only occurs when
> `OrderManager` is submitting orders to a broker. While `ADVISORY_ONLY=true`, no orders
> are submitted and `reconcile_state()` is not called. If you have lifted the quarantine
> and see this symptom:
>
> 1. Activate the kill switch: `python -m execution.kill_switch --activate --reason
>    "reconciliation drift"`
> 2. Compare the paper ledger (Paper Broker screen) with the Robinhood account manually.
> 3. Fix the discrepancy, then deactivate: `python -m execution.kill_switch --deactivate`

---

### 3.9 ⚠ N/A in Advisory Mode — Kill Switch Fails to Block

> Only relevant when `ADVISORY_ONLY=false` and `OrderManager` is submitting orders.
> While quarantined, the kill switch sentinel (`output/KILL_SWITCH`) repurposes as the
> **pause-recommendations gate** — see §6.

---

### 3.10 ⚠ N/A in Advisory Mode — Broker Connection Lost

> `_execute_broker_orders` is not reached while `ADVISORY_ONLY=true`. The paper
> ledger (`FMPPaperBroker`) is a local SQLite store, so there is no broker connection to
> lose; if paper orders stop, check FMP quote availability (see the FMP troubleshooting
> section below) instead.

---

### 3.11 Database Backend Outage

**Symptom**: The remote DB backend (a Postgres server configured via `DATABASE_URL`) is
unreachable — DNS failure, network partition, or an IPv6-only host on an IPv4-only
network. Logs show a single
`TransactionsStore` construction failure (e.g. `psycopg2.OperationalError: could not
translate host name … to address`) rather than a per-symbol error storm.

**What happens automatically**: This does NOT dead-letter every symbol. When
`TransactionsStore()` construction fails, both lazy call sites
(`engine.advisory._get_transactions_store()` and `StrategyEngine.transactions_store`)
catch the failure, log **once**, and substitute `transactions_store._OfflineTransactionsStore`
— a read-only stub whose `closed_trades_df()` / `open_trades_df()` return empty DataFrames.
Kelly sizing therefore sees "zero closed trades" and **degrades to the vol-target fallback**
(`sizing/vol_target.volatility_target_weight`). Advisory evaluation continues for every
symbol; only the trade-history-based Kelly refinement is lost until the DB is reachable
again. `record_trade()` / `close_trade()` still raise (a trade that was never persisted is
never fabricated as recorded — CONSTRAINT #4). The stub is cached so a DB outage does not
retry-storm the failing host once per ticker.

**Operator action**: None required for the pipeline to keep producing recommendations —
sizing is simply less refined. To restore full Kelly sizing:

1. Confirm the DB is the problem: check the single construction-failure log line.
2. If the host is IPv6-only on an IPv4 network, point `DATABASE_URL` at an
   IPv4-reachable address for the same database (many hosted Postgres providers offer an
   IPv4 connection-pooler host for this), or unset it to fall back to local SQLite.
3. Re-run the pipeline; the next `TransactionsStore()` construction succeeds and Kelly
   sizing resumes from real trade history.

Covered by `tests/test_transactions_store.py` and Gravity
`step_75_db_backend_resilience_audit`.

---

### 3.12 MCP Client Shows "Server Disconnected" (investyo)

**Symptom**: Claude Desktop's `investyo` MCP connector (or another local `gcloud`/venv-launched
MCP entry, e.g. the CLI's `investyo-platform`) shows **"Server disconnected"** immediately after
launch, with no obvious local error.

**Root causes** (check both — they present identically and can occur independently):

1. **Client-side PATH resolution.** GUI-launched apps (Claude Desktop) spawn subprocesses with a
   minimal `PATH` (`/usr/bin:/bin:/usr/sbin:/sbin`) that excludes Homebrew's `/opt/homebrew/bin`.
   A bare `"gcloud"` (or `"python3"`, `"npx"`, …) command in an MCP server config silently
   resolves to nothing — or, worse, to a *different* interpreter that lacks the required
   packages (e.g. Apple's stub `/usr/bin/python3` instead of the project's `.venv`) — and the
   process exits before completing the MCP handshake.
2. **Remote `.env` permission trap** (`investyo` only, whether reached via `gcloud compute ssh`
   — `INVESTYO_REMOTE_MODE=gcp`, the default — or a plain `ssh` to any other host —
   `INVESTYO_REMOTE_MODE=ssh`, e.g. a home Raspberry Pi or an Oracle Cloud/Hetzner/DigitalOcean
   VPS provisioned via `deploy/setup_vps.sh`). The adapter's remote command must `cd /opt/investyo`
   before `sudo -u investyo ...` — `sudo` does not change the working directory, and the SSH login
   user's home directory (the default remote cwd) is typically mode `750` and unreadable by the
   `investyo` service user. Without the `cd`, FastMCP's pydantic-settings crashes reading `.env`
   with `PermissionError: [Errno 13] Permission denied: '.env'`.

**Operator action**:

1. Check `~/Library/Logs/Claude/mcp-server-<name>.log` (Claude Desktop) for the actual traceback
   — do not guess; the two root causes above look identical from the UI alone.
2. Confirm every `command` field in `claude_desktop_config.json` / `~/.claude.json`'s
   `mcpServers` entries is an **absolute path** (`which <tool>` in an interactive shell, then
   hardcode that path — never rely on inherited `PATH`).
3. For `investyo` specifically, point `command` at `mcp_remote_adapter.py` (run via the project's
   `.venv/bin/python3`) rather than inlining a raw `gcloud compute ssh` command — the adapter is
   the single tested source of truth for both the absolute-`gcloud` resolution (`_resolve_gcloud()`)
   and the load-bearing `cd /opt/investyo` fix, so it can't drift out of sync again.
4. Fully quit and relaunch Claude Desktop (a reload is not enough — MCP server configs are read
   at app launch).

Covered by `tests/test_mcp_remote_adapter.py`; see `docs/architecture/observability-and-apis.md`
for the full technical writeup.

---

### 3.13 How to Read `output/daemon.json`

**Symptom**: the Pilots PWA's Settings screen shows the Daemon row as "Not reachable" with
"last known state" (or, after 2026-07, one of the two new sharper labels below), and you want
to know from the file itself whether the daemon actually stopped or just crashed.

`output/daemon.json` is written by `desktop/orchestrator_daemon.py` at **startup** (`state:
"running"`/`"started"`, `stopped_at: null`) and again, since 2026-07, at a **graceful**
`_teardown()` (`state: "stopped"`, `stopped_at` set — `started_at` is preserved from the
original startup value, not re-stamped). Read it directly:

```bash
cat output/daemon.json
```

| What you see | What it means |
|---|---|
| `state: "stopped"`, `stopped_at` non-null | Clean shutdown (SIGTERM handled, teardown completed). Nothing to investigate. |
| `state: "running"`/`"started"`, `stopped_at: null`, and the daemon IS actually reachable | Normal — still up. |
| `state: "running"`/`"started"`, `stopped_at: null`, and the daemon is NOT reachable | **The file is stale — it never got to run its terminal write.** This is the expected appearance of a `SIGKILL` or a crash the signal-watcher thread never caught; the file alone cannot distinguish "just killed" from "killed a week ago". |

For that last case, don't trust the file's `state` alone — the PWA's `GET /automation/status`
also probes the recorded `pid` directly (`os.kill(pid, 0)`, via `pilots.run_status._pid_alive`)
and surfaces it as `daemon.pid_alive`:

- `pid_alive: false` → the process is confirmed gone. Settings shows **"stopped — process not
  running"**. Safe to relaunch.
- `pid_alive: true` → a process with that pid exists but isn't answering the Control API.
  Settings shows **"process alive, API not responding"** — check `logs/investyo.log` for a
  hung cycle or a port conflict (`lsof -i :8601`) before force-killing it.
- `pid_alive: null` → unknowable (no pid recorded, e.g. before this fix, or the Control API
  path never probed one). Settings shows the older, ambiguous **"last known state"**.

Covered by `tests/test_orchestrator_daemon.py::TestDaemonFileWriting`/`TestSignalHandling` and
`tests/test_run_status.py::TestPidAlive`; see `docs/architecture/webapp-and-gui.md`'s
`desktop/orchestrator_daemon.py` entry for the writer side and
`docs/architecture/observability-and-apis.md`'s `api/pilots_api.py` entry for the reader side.

### 3.14 Shutdown Taking Longer Than Expected

**Symptom**: running `kill -TERM` on a daemon process, or stopping/restarting the
`com.investyo.stack` launchd job, takes noticeably longer than it used to (up to tens of
seconds instead of ~1s).

**This is very likely expected, not a hang.** As of 2026-07, shutdown timeouts across the
whole stack were re-derived from ONE published budget,
`settings.DAEMON_SHUTDOWN_TIMEOUT_SECONDS` (default **25.0s**), so that every OUTER
supervisor waits strictly longer than the daemon's own graceful-teardown needs, instead of
routinely SIGKILLing it mid-teardown as happened before this fix. The ladder:

| Level | Who | Budget (persistent daemon) |
|---|---|---|
| 0 | An in-flight pipeline cycle | unbounded — never waited out |
| 1 | Daemon `_teardown()` (`desktop/orchestrator_daemon.py`) | `DAEMON_SHUTDOWN_TIMEOUT_SECONDS` = 25s |
| 2 | launchd `ExitTimeOut` (`scripts/com.investyo.stack.plist`) / systemd `TimeoutStopSec` (`deploy/investyo-daemon.service`) | 45s |

**Why an in-flight cycle is never waited out**: a full pipeline cycle can take minutes, and
there is no safe way to abort one mid-flight (see `pipeline/runner.py`'s own docstring on
why adding cancellation there would silently turn a crash into a swallowed error). So a
daemon that's mid-cycle when its outer supervisor gives up is killed — this is
safe (no live broker contact, and
`output/state_snapshot.json` is written atomically — see below — so a kill mid-write
never corrupts it). The **persistent daemon** gets a genuinely bounded grace period long
enough to drain its two API servers and let an in-flight run finish (or, past the budget,
give up on it cleanly and log a warning) instead of being cut off mid-teardown.

**If a wait genuinely seems stuck past the ~45s window**: check
`logs/investyo.log` for `"Orchestrator daemon shut down cleanly."` (the terminal
confirmation) or `"timeout=%.1fs elapsed while a run was still in flight"` (the honest
give-up warning) — either one means teardown actually ran within budget. Its absence past
45s means something is genuinely stuck, not merely slow; check for a wedged run
(`GET /status`'s `is_running`) or an unresponsive Control API before force-killing.

Covered by `tests/test_orchestrator_daemon.py::TestShutdownBudget`,
`tests/test_daemon_runtime.py::TestShutdownTimerJoinBudget`, and
`tests/test_state_snapshot_advisory.py`/`tests/test_main_orchestrator.py`'s
`TestAtomicWrite`/atomic-write regression tests.

### 3.15 Cutover: make the daemon the agentic-queue writer (step 5.3)

**Do this only after** reviewing at least 5 trading days of shadow comparison
(`DAEMON_AGENTIC_QUEUE_MODE=shadow`, `python -m scripts.compare_shadow_queue`,
exit 0 = identical). These are operator steps; nothing in the code flips them.

1. **Make the daemon always-on.** Install the stack service (it also unloads
   the old `com.investyo.daily-advisory` job):
   ```bash
   ./scripts/install_stack_service.command
   launchctl list | grep com.investyo.stack        # expect a PID
   launchctl list | grep com.investyo.daily-advisory  # expect nothing
   ```
   If the daily-advisory job is still listed, unload it by hand:
   `launchctl unload ~/Library/LaunchAgents/com.investyo.daily-advisory.plist`.
   The service `cd`s to the repo root, so `watch_rules.yaml` (a relative
   `WATCH_RULES_FILE`) resolves from there.
2. **Turn on the daemon's morning Robinhood login in the same change**
   (§5.1a): `ROBINHOOD_SCHEDULED_LOGIN_ENABLED=true`. Without it no 08:40
   approval prompt arrives once the 08:45 `daily-advisory` job is gone.
3. **Flip the writer:** `DAEMON_AGENTIC_QUEUE_MODE=primary` (Settings → Feature
   Flags with typed confirmation, or `.env` then restart the daemon). Leave
   `ROBINHOOD_EXECUTION_MODE` as it is.
4. **Check `ORCHESTRATOR_DAEMON_TOKEN` is set.** The `robinhood-execution`
   skill refreshes the queue with `POST /run` in primary; without the token
   that call is refused (403) and the skill stops.
5. **Verify one cycle:** trigger `POST /run` (Pipeline screen, or
   `python -c "from shared import daemon_client as d; print(d.trigger_run())"`),
   wait for it to finish, then check `$OUTPUT_DIR/execution_queue.json`'s
   `generated_at` is fresh (or the log line "no queue composed" if nothing
   cleared the 0.85 floor), `watch_state.json` was rewritten, and the log has
   `Robinhood execution queue emitted` / `Agentic queue (primary)` lines. Run
   `/rh-execute` in review.

**What changes in primary:** the daemon writes the real
`queue_sources/advisory.json`, `execution_queue.json` and `watch_state.json`
and sends the summary push, watch alerts and new-intent push every cycle it
runs (hourly with `ORCHESTRATOR_INTERVAL_SECONDS=3600`; the clean-run
"Refresh Complete" push at most once per ET day, the error push every cycle
with errors). `main.py` is archived (`legacy/main.py`, step 5.5) and no longer runs.
`daily_report.html` is retired: use `daily_report_dashboard.html`
or the webapp. A paused (kill-switch) cycle writes nothing and pushes nothing; the previous
queue stays and the skill's ~30-minute freshness rule keeps it from being placed.
**A cycle on synthetic data writes nothing either** (`pipeline/synthetic_gate.py`, since
2026-11): when the daemon's engine is `MockDataEngine` (no `FRED_API_KEY`, or the FRED check
failed when the daemon started) or a price fetch came back empty, the cycle still computes but
writes no queue, advisory source, watch state, pushes, paper orders, state snapshot, dashboards
or freshness marker. It is still recorded `succeeded`; the run's progress message starts
`SYNTHETIC DATA`, the log has one CRITICAL `SYNTHETIC DATA:` line per cycle, one deduplicated
CRITICAL alert goes out, the daily summary carries a warning, and in `shadow`/`primary` the daemon
logs an ERROR at start. The daemon builds its engine once at start, so **after setting
`FRED_API_KEY`, restart the daemon**. Check the start line `OrchestratorDaemon started: engines
warm, data_engine=DataEngine` (`MockDataEngine` there means every cycle is skipped). Not gated yet:
the inner writers inside `RunPipelineStep` (forecast ledger, `dead_letter.json`, symbol-rating and
cap-audit rows) — see `docs/known_issues/synthetic_data_gate_keyless_cycle_2026_10.md`.

**Rollback (after step 5.5):** revert the step 5.5 PR (`git revert`; it restores `main.py`, the
`com.investyo.daily-advisory` plist under `scripts/` and the moved tests), then set
`DAEMON_AGENTIC_QUEUE_MODE=off` (or `shadow`) and reload `com.investyo.daily-advisory`
(`./scripts/install_schedule.command --with-daily-advisory`, or
`launchctl load ~/Library/LaunchAgents/com.investyo.daily-advisory.plist`); `main.py` resumes as the
writer on its next run. Without the revert, only the daemon can write the queue, so setting the
mode to `off` just stops queue writes. While rolled back, `/rh-execute` does not refresh the queue
itself (it only does that in `primary`): it reads whatever the 08:45 job last wrote, under the same
freshness stop.

**Cutover record (2026-10-12).** Done in this order: `daily-advisory` unloaded, then
`ROBINHOOD_SCHEDULED_LOGIN_ENABLED=true` and `DAEMON_AGENTIC_QUEUE_MODE=primary` written to the
runtime flags store (not `.env`), stack restarted, one `POST /run` verified (real
`execution_queue.json`, `queue_sources/advisory.json` and `watch_state.json` rewritten by the
daemon; `shadow/` untouched).

**How the shadow review was judged (history, from when `main.py` still ran; read this before repeating it).** Exit 0 from
`compare_shadow_queue` is not reachable while `ADVISORY_REUSE_PIPELINE_COMPUTE=true`: only the daemon
honors it (it feeds `evaluate()` the pipeline's own `Forecast_30`/`GARCH_Vol`; `main.py` refits inline),
so forecast targets differ on nearly every symbol and a symbol can cross a conviction bucket
(`tests/test_daemon_advisory_reuse_diff.py` documents this as the intended diff). Judge a paired run on:
(a) same-day, back-to-back `main.py` and `POST /run` runs, (b) the same universe, (c) every differing
row explained by the reuse forecast path, (d) queue intents differing only where a conviction bucket
crosses the 0.85 floor. Two traps seen on 2026-10-11/12:
- Benchmark rows: `SPY` leaked into the daemon's dashboard, advisory source and paper ledger until
  #1116 (`docs/known_issues/daemon_benchmark_spy_leak.md`).
- Rating streaks: `main.py` records a symbol rating on every run, the daemon once per trading day.
  Extra manual `main.py` runs on a non-trading day advance `symbol_rating_consecutive_bad_cycles` and
  can push symbols over `SYMBOL_RATING_DROP_THRESHOLD_CYCLES` early (META, SNPS and T did).
Also keep the Mac awake at 08:45 ET on weekdays: `daily-advisory` and the daemon both stop while it
sleeps (missed 2026-10-08 and 10-09).

### 3.16 Paper track record and trade quality

```bash
python scripts/feature_freeze_status.py            # text report
python scripts/feature_freeze_status.py --json     # machine output, adds a "quality" block
python scripts/feature_freeze_status.py --live-quotes   # opt in: mark open positions from live quotes (network)
```

The step-7 feature freeze is over (ended 2026-11-24 at 31 closed trades; minimum 30). The script keeps its
name and now reports the paper track record: closed `main_pipeline` paper trades toward the target of 50.

The same numbers are on the webapp's **Today** screen (`/`, Paper track record tile), served by the read-only `GET /readiness`, which calls this script's `collect_status()`. The CLI stays canonical; the tile shows "unavailable — <reason>" rather than a count when the paper DB cannot be read.

**Exit codes:** 0 once `closed_pipeline_trades >= --min` (default 30, the freeze's old minimum), 2 below
it. With the freeze over the code is informational; nothing gates on it. Only `paper_closed_trades` rows with `strategy_id == "main_pipeline"` count.

The extra "Trade quality" section is informational and read-only (the DB is opened `mode=ro`; no
writes; no network by default). It exists because the closed-trade count can be reached by quick
round trips while the pipeline's conviction positions stay open and never count:

- **Hold time of closed trades**: median, mean, share under 1 day, buckets. Trades with no
  measurable hold are counted as `unmeasured`, never as 0. Read `n` first: with few trades the
  statistics are marked "low sample".
- **Close reasons**: count per `close_reason`.
- **Entry dates**: distinct entry dates (ET, closed plus open) and the largest single-day clump. One
  big cycle of entries counts as one independent decision, not many.
- **Open positions**: days held, mark, unrealized P&L, sector. Marks default to the latest stored
  `price_bars.close` (so they can be a few days old; the mark date is printed and anything older
  than 4 days is flagged STALE). A position with no mark shows `n/a`, never cost basis. Option
  symbols are not marked.
- **Sector concentration**: share of open cost basis by sector, from the latest stored fundamentals
  snapshot (not point in time); unknown sectors are counted separately.
- **Independent bets** (JSON: `quality.independence`): trades per entry session (the US/Eastern
  date of `entry_ts`), the largest and top-3 session shares, the mean trade return with two 95%
  bootstrap intervals (resampling single trades, and resampling whole entry sessions), the design
  effect and the effective n with 95% intervals (only from 10 sessions up), and the bootstrap Kelly
  5th percentile under both schemes (`--bootstraps N`, default 10,000, fixed seed 42;
  `validation/cluster_bootstrap.py`; about 0.05 s at B=10,000, so `GET /readiness` stays cheap).

  *Why count sessions, not trades.* Trades entered in the same session share one market day, one
  regime read and one scoring pass, so when that day goes wrong they go wrong together. Fifteen
  entries on one day are closer to one bet in fifteen pieces than to fifteen bets. Resampling
  whole sessions keeps that dependence; resampling trades pretends it isn't there, so when the
  session interval is clearly wider than the trade interval, "n ≥ 30" overstates what the record
  shows. The design effect (how much clustering inflates the variance of the mean) is
  `1 + (m̃ − 1) · ICC`, with `m̃ = Σ(trades per session²) / n` and the one-way ANOVA ICC; its 95%
  interval comes from the F distribution (assumes roughly normal returns), and the effective n is
  `n / max(design effect, 1)`, never above n. With fewer than 10 sessions the design effect and
  effective n are `None` ("too few sessions to estimate"): with 5 sessions any number is noise (an
  earlier version printed a ratio of the two bootstrap variances, which for iid trades put the
  effective n above n in most simulated runs). The live record, 33 closes from 5 sessions, is in
  that case; read the two mean intervals instead. With fewer than 10 sessions the session bootstrap
  is itself unreliable (its interval tends to be too narrow) and the report says so; with one
  session there is no session interval (`None` + reason). The report always adds that clustering is
  by entry session only: multi-day holds overlap other sessions' holds and share their later market
  moves, which this ignores, so the effective n is an upper bound. The Kelly figures here are a diagnostic: production
  sizing is still `sizing/kelly.py::aggregate_kelly_lower_bound` on the transactions ledger, which
  this report never changes.

If the quality block fails it prints `Quality report unavailable: <reason>` (JSON:
`quality.error`) and the gate result and exit code are unaffected.

To see why individual trades won or lost, use the read-only post-mortem (same exclusions, same
`main_pipeline` scope by default):

```bash
python -m observability.trade_postmortem                 # P&L by close reason, entry day, regime + one line per trade
python -m observability.trade_postmortem --trade-id 18   # entry/exit decision records, regime, MFE/MAE
python -m observability.trade_postmortem --last 5 --json
```

Anything that was never persisted (no entry snapshot before 2026-10-09, no `post_trade_evaluation`
log record for MFE/MAE, no history snapshot near the event) prints as `unavailable (<reason>)`.

To line the live trades up against what the validated paper-rules backtest did (read-only, `mode=ro`,
no network, `main_pipeline` only, no S1/S2/S3 arm data):

```bash
python scripts/paper_backtest_reconcile.py --start 2026-09-28 --end 2026-11-25            # live-only diagnostics
python scripts/paper_backtest_reconcile.py --backtest-trades v3x_trades.json --json       # + gap classes vs the replay
```

Per trade it prints entry/exit, gross return, SPY over the same span, sessions held, exit reason, the
ATR stop level the rules would have set (2.5 x the recorded entry ATR when there is one, else ATR14 from stored bars dated **before** the ET entry
date, so nothing after entry moves it; both ATRs are shown; `--atr-multiple` overrides) and the gap classes
`stop_not_applied` (not closed by `stop_atr` although a daily close or the exit price breached that
level; a signal-exit trade is not charged for a breach visible only in its exit session/price; shorts get no stop; the label says the stop was demonstrably live (on/after the first `stop_atr` exit) or "unknown whether stop was active"), `missing_in_backtest`,
`missing_in_live`, `exit_timing_later` / `_earlier` and `entry_price_gap` (`--match-sessions`,
default 3; `--entry-gap`, default 1%). The summary gives win rate, average win/loss, payoff and the
break-even win rate `(1 - p0) / (1 + payoff)` (p0 = zero-return share) for live and backtest, the first exit date of every
`close_reason` (when each exit rule actually fired live), and live losers' max adverse excursion, post-fill (entry-session close, then later daily lows; highs for shorts) with the whole-day-low version as a second line (`n/a` when bars are missing, never 0). The replay itself cannot run offline (its
score panel downloads OHLCV) and `refresh_validations` does not persist per-trade lists, so the
backtest side comes from `--backtest-trades`: a JSON list in `SimResult.trades` shape (e.g.
`_paper_rules_family(closes)["sims"]["V3X"].trades`). Without it the backtest fields are null and
the report says so. Bars are dividend-adjusted vs raw live fills, and an intraday-only stop breach
is invisible on daily bars.

**Cutover 2026-11-17 — scoring parity and honest inputs (Phases 1–2 of
`.claude/scoring_parity_and_input_defaults_implementation_plan.md`).** From the first daemon cycle
after this change is merged and the daemon restarted, both the `main_pipeline` paper decisions and
the live Robinhood queue are scored differently: the live queue scores with the same inputs and
pre-computed context as the paper pipeline (it lost up to 50 points of signal weight before), a
missing technical input scores 0 instead of a bearish reading, a symbol with fewer than 2 of its 4
core technical inputs measured is held at "HOLD (insufficient data)" (score 50: no entry, no
data-driven exit), missing fundamentals are "unknown" instead of Graham −5, and portfolio heat is
measured on the real paper book. **The track-record count is unchanged** (same `main_pipeline` rows, same
`EXCLUDED_TRADES`), but trades opened before and after 2026-11-17 come from different scoring
models: when judging outcomes, split the closed trades by entry date at the cutover (e.g.
`python -m observability.trade_postmortem --json` and compare `entry_ts` before/after
2026-11-17). Before/after decision tables: `docs/known_issues/scoring_path_divergence_live_queue_2026_11.md`.
To review the paths on the live universe before restarting:
`python scripts/scoring_parity_diff.py` (read-only; `--fixture realistic` for the offline check).
Rollback: revert the Phases 1–2 PR and restart the daemon.

### 3.17 Execution mode change says "Quarantine NOT engaged" / store conflict

**Symptom:** after Settings > Execution Mode > "Advisory Only" (or another mode) and the typed
confirmation, the screen shows a warning `execution-mode-store-conflict` ("Quarantine NOT engaged"
or "Mode change not fully in force") instead of a success toast.

**What it means:** the `.env` write landed, but at least one key could not be written to the
runtime-flags store or made live. The store overrides `.env`, so **assume the old mode is still in
force**. The warning lists each key with its reason.

**What to do:**
1. If you were trying to stop order placement, engage the kill switch now
   (`python -m execution.kill_switch --status`, then activate it; §6) — it does not depend on the store.
2. Read the reason per key:
   - `a shell environment variable pins this key...` → a real shell export of that key beats both the
     store and `.env`. Remove the export from the daemon's environment (launchd plist / shell) and
     restart the stack (`launchctl kickstart -k ...com.investyo.stack`).
   - `runtime-flags store write failed (...)` / a writer refusal → inspect
     `~/.stockpy_local/output/runtime_flags.json` (valid JSON? `version` = 1? disk full / permissions?)
     and the last lines of `runtime_flags_audit.jsonl` (each record names `actor`, `pid`, `process`).
3. Retry the mode change once the cause is fixed; it must end with "Execution mode changed to ...".
4. Never hand-edit the store while the daemon is running; use
   `runtime_flags_writer.write_override`/`delete_override` with an `actor` naming you.

### 3.18 Macro kill switch or regime changed right after the 2026-11-18 data-pipeline fixes

**Symptom:** after deploying PR #1185 and restarting the daemon, BUYs start being blocked, or
`market_regime` changes, although nothing else changed.

**Why:** before #1185 the macro snapshot read each FRED series' oldest observation (T10Y2Y 1976,
UNRATE 1948, VIX Jan-1990; Sahm likewise), so the kill switch never saw a live value. It now reads
the latest one. A kill switch that fires now is the gate working for the first time, not a
regression (`docs/known_issues/fred_macro_snapshot_oldest_observation_2026_11.md`).

**Check:**
1. Look at the regime explainer or `state_snapshot.json`. The macro as-of dates should be recent
   (days, or about a month for UNRATE), not decades old.
2. Compare the readings with FRED's own pages for VIXCLS, T10Y2Y, BAMLH0A0HYM2 and SAHMREALTIME.
3. `data_unavailable=True` means a series was missing, NaN, stale or fabricated, and the gate failed
   closed. Find which in the `Error fetching economic data from FRED` / `FRED ... no finite
   observation` / `FRED ... older than the N-day maximum age` log lines. Stale means older than
   `data_engine.FRED_MAX_OBSERVATION_AGE_DAYS` (10 days for the daily series, 100 for UNRATE and
   SAHMREALTIME; PR #1186): a series FRED has stopped updating fails closed rather than feeding an
   old value to the gate.

**Do not** roll back to silence the gate. If you disagree with a threshold, change it deliberately:
the HMM-agreement levels are settings (`KILLSWITCH_VIX_THRESHOLD_AGREED`,
`KILLSWITCH_SAHM_THRESHOLD_AGREED`), and the base VIX > 30 / Sahm ≥ 0.5 levels are in
`dto_models.MacroEconomicDTO.killSwitch`.



### 3.19 Paper entry discipline and the ATR stop (main_pipeline only)

Three paper-ledger settings (2026-11-20, `execution/paper_entry_rules.py`, detail in
`docs/architecture/execution.md`). Since #1249 (2026-11-21) they default on at the
"Recommended start" values below; 0 = off restores the behavior before they existed. They change which `main_pipeline` paper orders go, never their size, and never touch
the Robinhood queue. Each is a `DANGEROUS_KEYS` member (typed confirmation in the Feature Flags
screen).

| Setting | Off | Recommended start | What it does |
|---|---|---|---|
| `PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY` | 0 | 3 | At most N `main_pipeline` BUY fills per US/Eastern day, best `Kelly Target` first |
| `PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR` | 0 | 2 | At most N open `main_pipeline` positions per dashboard sector (unknown sector = one capped `UNKNOWN` bucket) |
| `PAPER_PIPELINE_ATR_STOP_MULTIPLE` | 0.0 | 2.5 | Full close when price ≤ entry − m × ATR(14), `close_reason=stop_atr` |
| `PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS` | 5 (read only while the stop is on) | 5 | No new BUY of a symbol for N ET days after its ATR-stop close |

The recommended values were chosen up front as conventional choices, **not** fitted to the 26
closed trades and **not yet validated**. The point-in-time replay (plan PR C, variants V2/V3)
is what should confirm or replace them. Report measured outcomes only.

**Turn on** (paper only): use the Paper Broker screen's "Trade-quality controls" panel, which
shows every control's current value and turns one off, or back on at its shipped default, with
the same typed confirmation; or set any value in the Feature Flags screen (or the runtime flags
store), then restart the daemon or wait for the next wake if `RUNTIME_FLAGS_REFRESH_ENABLED`.
If a value is set in both `.env` and the runtime flags store, the store wins, so change it there
(or clear the override) when rolling back.

Ties in `Kelly Target` (always the case at cold start, when the probe sizes every BUY) are
broken by a daily hash of the ET date and symbol, not alphabetically and never by score.

**What to look for in the daemon log each market-hours cycle:**
- `Entry discipline on: daily cap=3 (filled today=…, remaining=…), sector cap=2.`
- `Entry discipline withheld BUYs this cycle: daily_entry_cap=…, sector_cap=…` when something was
  skipped. `entry_count_unavailable=…` means the paper ledger count could not be read and **no**
  BUYs went out that cycle (fail closed). Exits still run. Check the DB (`§3.11`) if it repeats.
  `stop_cooldown_unavailable=…` is the same for the stop history read. `entry_rules_error=…`
  means a rule raised (see the WARNING above it): no BUYs, exits still run.
  `stop_reentry_cooldown=…` counts BUYs withheld because the symbol was stopped out recently.
- `ATR stop: SYM price … <= stop … (entry … - 2.50 x ATR … [entry_snapshot|dashboard]), closing.`
- `ATR stop not evaluated for SYM: atr_unavailable|price_unavailable|not_in_dashboard|entry_price_unavailable|implausible_price_ratio`
  is a WARNING that the symbol has no stop this cycle. RISK REDUCE still closes it.
  `implausible_price_ratio` means price / entry is below 0.5 or above 2.0, most likely an
  unadjusted split or a bad quote: check the symbol before trusting either number.
- `ATR stop could not be evaluated (…). No stops this cycle.` means the stop code itself failed.

**Notes:** a BUY the risk gate or broker rejects does not use up a daily slot. Positions opened
before 2026-11-20 have no entry-time ATR recorded, so their stop uses the current ATR, which moves
with volatility. Stops fire only during regular US hours, like every pipeline paper order, so a
gap below the stop overnight is closed at the next open-hours cycle at the market price. The
trigger reads the dashboard `Price`, while the fill uses a fresh FMP quote, so the exit price
can differ from the price that tripped the stop.

**Rollback:** set the value back to 0 (or delete the runtime flags override). Turning the
stop off also turns the re-entry cooldown off. That restores the
old behavior on the next cycle that reads settings. No data migration is involved. The only
persistent trace is the extra `atr_at_entry` key in new entry snapshots and `stop_atr` close
reasons in `paper_closed_trades`, both harmless when the rules are off.

#### Earnings blackout and 20-day run-up filter (Options 5 and 3)

Two more paper-ledger BUY filters (2026-11-20, same module, same rules as above: default 0 = off,
`main_pipeline` only, `DANGEROUS_KEYS`, never a size change, never an exit, never the Robinhood
queue). A filtered BUY is skipped before the daily/sector cap check, so it never uses a slot.

| Setting | Off | What it does | Withheld reason |
|---|---|---|---|
| `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS` | 0 | Withhold a BUY when the next scheduled earnings date is 0..N US/Eastern calendar days away (the Agentic preflight's window test) | `earnings_within_blackout` |
| | | No earnings rows for the symbol, rows fetched more than 72 h ago (`EARNINGS_MAX_FETCH_AGE_HOURS`), or the earnings table unreadable (then **every** BUY that cycle) | `earnings_date_unavailable` |
| `PAPER_PIPELINE_MAX_RUNUP_20D` | 0.0 | Withhold a BUY whose dashboard `ROC_20` (`Close[t-1]/Close[t-21] − 1`) is above the value (0.10 = +10%); equal passes | `runup_20d_above_max` |
| | | `ROC_20` missing, NaN, infinite or not a number | `runup_20d_unavailable` |

**Validation status.** The run-up filter is replayed as the pre-registered variants V0X / V3RX
(run-up ≤ 0.10) in the paper-rules replay; no result exists until the operator's run. The
earnings blackout is **not validated by any replay**: there is no point-in-time source of
*scheduled* earnings dates back to 2005, so it can only be measured forward on the paper ledger.
Report measured outcomes only.

**Earnings data dependency.** The blackout reads the `earnings_events` table through
`HistoricalStore.next_earnings_by_symbol`, refreshed earlier in the same cycle by the FMP earnings
feed. It needs `FMP_EARNINGS_ENABLED=true` (the default). With the feed off, the daemon logs one
WARNING per cycle (`Earnings blackout is on (N days) but FMP_EARNINGS_ENABLED is False …`) and,
once the stored rows are older than 72 h, every BUY is withheld as `earnings_date_unavailable`.
Raising `FMP_EARNINGS_REFRESH_HOURS` above 72 has the same effect. A fresh fetch that lists no
upcoming report (ETFs, or only past dates) is **allowed**. A `fetched_at` more than 1 h in the
future is treated as unknown (withheld).

**Failed fetches write nothing (fixed 2026-11-20, same PR):** the FMP earnings feed used to write
the same `1900-01-01` "no data" sentinel when the fetch *failed* as when FMP genuinely listed
nothing, so a never-covered symbol read as "fresh, none listed" and passed the blackout for up to
`FMP_EARNINGS_REFRESH_HOURS`. `_apply_fmp_earnings` now calls `fetch_earnings_rows(sym,
strict=True)`, which returns `None` on a failure and `[]` only for a real empty answer; the sentinel
is written only for `[]`. After a failed fetch the symbol stays stale, its BUY is withheld as
`earnings_date_unavailable`, and the next cycle retries (one INFO line: `fetch failed for <SYM>; no
sentinel written`). With the blackout off this only means a failed symbol is re-fetched next cycle
instead of after `FMP_EARNINGS_REFRESH_HOURS`. A non-empty FMP answer with no usable row (no `date`
field: a schema change) also counts as a failure.

**Before turning the blackout on after upgrading,** let the daemon run one earnings refresh
(`FMP_EARNINGS_REFRESH_HOURS`, default 12 h) with `FMP_EARNINGS_ENABLED=true`: a sentinel written
by an older build after a *failed* fetch still reads as "fresh, none listed" until it is refreshed.

**What the blackout cannot see:** an equity whose next report FMP has not published (or does not
cover) looks exactly like an ETF, "fresh, none listed", and is allowed. Its symbol appears in the
`earnings_none_listed` INFO line; check that line for names you expect to report soon.

**What to look for in the daemon log:**
- `Earnings blackout on: 3 days from 2026-11-20; earnings rows found for X of Y BUY candidates.`
- `Entry discipline withheld BUYs this cycle: earnings_within_blackout=…, earnings_date_unavailable=…, runup_20d_above_max=…, runup_20d_unavailable=…`
- `Earnings blackout: earnings_none_listed=N (passed the earnings check, no upcoming date listed): SYM, …`
  — not a skip; these BUYs passed the blackout (the run-up filter or a cap may still withhold them,
  counted on the line above).
- `Earnings blackout: the earnings calendar is unavailable (…). No new paper entries this cycle.`
  — the table read failed; exits still ran. Check the DB (`§3.11`) if it repeats.

**Rollback:** set the value back to 0 (or delete the runtime flags override). Nothing is
persisted by either filter, so there is nothing to clean up.

#### Paper loosening: regime vetoes skipped on paper (2026-11-23)

The operator loosened `main_pipeline`'s **paper** entry discipline so the paper ledger measures
the signals, not the regime filter. The advisory path and the Robinhood queue are unchanged: they
keep the macro kill switch and the HMM risk-off veto. Real money is not affected.

- `PAPER_PIPELINE_SKIP_REGIME_GATES` (new, default **true**, `DANGEROUS_KEYS`). When it is on,
  for `main_pipeline` paper orders only:
  - a BUY or STRONG BUY that the macro kill switch turned into HOLD (`Action_Signal_Pre_Macro`)
    is a paper BUY candidate;
  - the paper `OrderManager` skips the risk gate's `hmm_regime` and `macro_kill_switch` checks
    (the same `risk_skip` set as the forward-test sleeves);
  - the probe/floor is neither withheld nor scaled by the regime multiplier, and a BUY the
    regime multiplier sized below `PAPER_PIPELINE_PROBE_WEIGHT` gets the probe.

  **Exception:** when the macro data is unavailable (`MacroEconomicDTO.data_unavailable`), the
  macro kill switch still blocks and kill-switch HOLDs stay HOLD. That block is a missing-data
  fail-closed, not a regime opinion.
- The coordinator sets the other three entry rules to off in the runtime flags store after
  merge. Their code defaults do not change: `PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=0`
  (unlimited), `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS=0` (off), `PAPER_PIPELINE_MAX_RUNUP_20D=0`
  (off).

**Still enforced on paper:** the global kill switch file, the daily-loss limit, regular US
market hours, the order-rate limit, position size, portfolio gross (`MAX_PORTFOLIO_GROSS`) and
heat (a heat-limit halt also rewrites `Action_Signal_Pre_Macro`), the sector cap and the ATR stop.

**What to look for in the daemon log:**
- `Paper regime gates skipped for main_pipeline (PAPER_PIPELINE_SKIP_REGIME_GATES): risk checks skipped: hmm_regime, macro_kill_switch; macro-held BUYs are paper BUY candidates.`
- `Paper regime gates skipped: N macro-held BUY row(s) are paper BUY candidates.`

Every such entry's `key_indicators_json` carries `regime_gates_skipped: true`,
`regime_skipped_risk_checks`, `action_signal_advisory` (the action the advisory path saw),
`regime_hmm_risk_off_prob`, `regime_hmm_risk_off_block_threshold`, `regime_macro_kill_switch`
and `regime_macro_data_unavailable`, so closed trades can be split by regime.

**Revert:** set `PAPER_PIPELINE_SKIP_REGIME_GATES=false` (Feature Flags screen or the runtime
flags store), and put the entry rules back in the runtime flags store at their previous values:
`PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=3`, `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS=5`,
`PAPER_PIPELINE_MAX_RUNUP_20D=0.1`. The daemon reads them on its next wake. Nothing persists
except the extra tags on entries made while the switch was on.

### 3.20 Dynamic signal weights: shadow → on, and rollback

`DYNAMIC_SIGNAL_WEIGHTS_MODE` (`off` | `shadow` | `on`, default `shadow`, a `DANGEROUS_KEYS`
member). Shadow computes and records the per-module weight multipliers every cycle without
changing any score (`docs/signals/README.md`, "Dynamic signal weighting").

**Read the shadow decision.** `state_snapshot.json` → `dynamic_signal_weights`: `status`
(`ok` / `partial` / `stale` / `unavailable`), `computed_for`, and per module `base_weight`,
`proposed_weight`, `multiplier`, `gate.verdict`, `ic.status` / `t_nw` / `n_eff`, `reasons`. The
daily state is `OUTPUT_DIR/dynamic_signal_weights_state.json`.

**One-time panel backfill** (optional; it gives the live IC a head start from the rotated
snapshots):

    python scripts/backfill_signal_score_panel.py          # dry run: counts only
    python scripts/backfill_signal_score_panel.py --write  # writes signal_module_scores_daily

The script never overwrites a row the daemon already wrote.

**Before flipping to `on`:**
1. The point-in-time replay (Workstream C, `scripts/refresh_validations.py`) shows no significant
   underperformance of the dynamic schedule against static weights, and the dynamic trial passes
   the gate.
2. `dynamic_signal_weights.status` has been `ok` for the last few cycles, and the `reasons` read
   sensibly.
3. Expect lower scores. There is no rescaling, so downweighted modules pull every score toward 50
   and fewer names reach BUY. The paper track-record count will then grow more slowly.

**Flip:** set `DYNAMIC_SIGNAL_WEIGHTS_MODE=on` through the settings editor (typed confirmation) or the
runtime flags store. The daemon re-reads the store each wake when `RUNTIME_FLAGS_REFRESH_ENABLED`;
otherwise restart it (`launchctl kickstart -k`). Then check:
- the next snapshot's `dynamic_signal_weights.applied` is `true`, and `signal_weights_used` differs
  from `SIGNAL_WEIGHTS` for the downweighted modules;
- `python scripts/preflight_check.py` shows no `dynamic_signal_weights` WARN. That check WARNs only
  when the mode is `on` and the state is `stale` or `unavailable`.
- New paper entries carry `signal_weights_mode: "on"` and `signal_weight_multipliers_applied` in
  `key_indicators_json`.

**Rollback:** set the mode back to `shadow` (keeps recording) or `off`. If you used the runtime flags
store, clear that override too, or the stored value wins over `.env` (§3.17). Scores return to the
static weights on the next cycle. The state file and the panel table are observability only;
leave them in place. Deleting the state file just restarts the smoothing (it re-seeds from the last
snapshot).

**If the evidence breaks while `on`:** the last good multipliers are held for up to 3 trading days
(`status: stale`, preflight WARN), then every multiplier is 1.0 (`unavailable`), which is the same
as static weights. Fix the cause (validation DB: §3.11) and the next cycle recomputes.

### 3.21 Rule-study auto-adoption (paper only): see, roll back, turn off

When a rule study's single frozen read says ADOPT (S2 `docs/experiments/s2_atr_stop.md`, S3
`docs/experiments/s3_entry_rules.md`), the daily rule-evidence timer (18:15 ET weekdays) changes
that arm's one paper setting in the runtime-flags store and sends a push alert. Only seven
`PAPER_PIPELINE_*` keys can ever change (`execution/rule_study_promotion.py::ALLOWED_KEYS`); nothing real-money, Robinhood or queue-related.

```bash
python scripts/rule_study_promotion.py --status          # every decision, with before/after
python scripts/rule_study_promotion.py --dry-run         # what it would do now, writes nothing
python scripts/rule_study_promotion.py --rollback <id>   # undo one applied change
```

- **Rollback** restores the store's previous override (or removes the override if there was none)
  and is refused when the value was changed by someone else since; then fix it by hand in
  Settings. The daemon picks the change up on its next wake. Rolling back does not re-arm the study.
- **Turn it off:** set `RULE_STUDY_AUTO_ADOPT_ENABLED=false` (it then only reports).
- **`deferred: other_study_unsettled:<study>`** means the key is a control setting of another study
  still collecting or whose own adoption is pending (S2 waits for S3). **`waiting_sleeve_read`**
  means S3's paper-sleeve read is not frozen yet. **`refused: live_changed`** / **`baseline_changed`**
  mean the setting (or the rest of the study's control baseline) no longer equals what the study
  measured against, so its result no longer applies: decide by hand. **`applying`** older than 10
  minutes is an interrupted run; the next run re-claims it under its own token and finishes or
  clears it (`interrupted_apply` when it cannot tell, decide by hand). `recovered_by_other_run` (an
  `applied` result) means a recovery finished this run's write first; `slot_reclaimed` means a
  recovery took the slot before this run wrote, so it wrote nothing. An undo only happens while the
  store still holds that run's own write; otherwise the reason says another writer changed it.
- **`expired`** (terminal, one "ADOPT read expired" alert): the frozen ADOPT read is more than 30 ET
  sessions old (from its `today_et`) and was never applied, whether it was waiting, deferred or
  refused. It is never applied automatically; decide by hand. `refused: read_date_unavailable`
  means the read has no usable date (missing, unparseable or in the future).
- **`refused: sleeve_undecided`** (since 2026-11-25, backlog F2): the frozen paper-sleeve read could
  not decide for the arm (`sleeve_contradicts` is null: e.g. too few divergent sleeve weeks,
  capacity-bound, runner coverage), or it claims a sizing-only arm the registry does not confirm.
  Auto-adoption fails closed; the frozen read never changes, so decide by hand (or let it expire).
  Before this it applied with a "sleeve: not checked" note.
- **`failed: audit_store_unreadable`**: the `rule_study_promotions` table could not be read, so
  nothing was written and no row or alert was made. Check the DB (§3.11); the next run retries.
- **Alerts** repeat for a study still waiting or deferred every 5 runs or 7 days, with the elapsed
  time. The applied alert says when the daemon applies it (next wake with
  `RUNTIME_FLAGS_REFRESH_ENABLED`, otherwise next restart), the sleeve state ("sleeve: agreed"
  or "no sleeve" for a sizing-only arm), any other live promotion it is
  combined with, and the rollback command. After an applied or rolled-back change, add a row to
  the adoption ledger in `docs/experiments/README.md`.
- The CLI exits 2 when any study is `refused`, `failed` or `expired` on that run.

### 3.22 Extended-hours paper trading (pre-market and after-hours)

Paper only, always on since 2026-11-25 (no switch: turning it off means reverting the PR).
main_pipeline, every paper sleeve and the rule-study shadow ledger trade/evaluate in the
pre-market (04:00–09:30 ET) and after-hours (16:00–20:00 ET; 13:00–17:00 on NYSE half days)
sessions on NYSE trading days. Overnight, weekends and holidays stay closed. The Robinhood
queue, the agentic agents and every real-money path are unchanged (regular hours only).

**How it shows up**

- Daemon log, each extended cycle: `fmp_paper: pre-market paper session: LIMIT orders at the
  real bid/ask.`, `Extended-hours (pre) quotes: a/b held bids, c/d BUY-candidate asks usable (n
  held names retried after a failed fetch; book ...)` and, after each paper step,
  `Extended-hours quote book after <step>: {fetches, refetches, symbols, reasons}`. All the
  cycle's prefetches share one budget, `PAPER_EXT_CYCLE_QUOTE_BUDGET_SECONDS` (240 s).
- Orders: `paper_orders.order_kind` is `ext_pre` / `ext_post`; every extended order is a LIMIT
  (BUY limit = ask × (1 + `PAPER_EXT_LIMIT_BUFFER_BPS`), SELL limit = bid × (1 − buffer)) and
  fills at the live ask/bid, never at the stale `/quote` close. Costs keep commission/SEC/TAF
  but no modelled spread or slippage (the bid/ask already paid it).
- Positions: the entry snapshot's `key_indicators_json` has `session` (`pre`/`post`/`regular`)
  and, for extended fills, `ext_quote` (bid, ask, sizes, quote time, age, spread, limit, fill
  side); a closed trade's `exit_context_json` has `exit_session` and `ext_quote`. Rows without a
  session key are from before 2026-11-25 (or a manual / MCP fill).
- Entry-decision log (`entry_decisions`): new `session` column; in pre/post `decision_price` is
  the ask (`price_source` `ext_ask`), set only for a name whose ask the book served; a BUY that
  was never priced (all BUYs withheld, no usable ask) has no decision price.
- These fills count toward the 50-trade track record and Kelly like regular fills.
- Position marks (equity, heat, daily loss) still use `/quote` outside regular hours, i.e. the
  prior close: a pre-market gap shows in the marks only at the open. Stops and exits use the bid.

**Reading the ext reasons** (`execution/extended_quotes.py`; entry-decision `reason`, sleeve
order `error`, rule-arm `skips`, shadow `ext_unpriced`)

| Reason | Meaning | Action |
|---|---|---|
| `ext_spread_too_wide` | spread > `PAPER_EXT_MAX_SPREAD_BPS` (75) for an entry, > `PAPER_EXT_EXIT_MAX_SPREAD_BPS` (300) for an exit / stop | normal for thin names |
| `ext_stale_quote` | quote older than `PAPER_EXT_MAX_QUOTE_AGE_SECONDS` (300 s) or printed before the session opened | normal for quiet names |
| `ext_no_quote` | no quote, or a zero bid/ask size | normal pre-market |
| `ext_bad_quote` | crossed / non-positive / malformed quote | check one by hand if it repeats |
| `ext_not_marketable` | the touch moved past the order's limit between quote and fill | retried next cycle |
| `ext_fetch_failed` / `ext_fmp_unavailable` | FMP did not serve the quote (error, timeout, no key, cooldown) | vendor outage if many: two or more in one cycle block the S3 arm-only entries (`live:ext_quote_outage`) |
| `ext_prefetch_deadline` / `ext_not_fetched` | the cycle's prefetch budget ran out before this symbol | many of these: FMP is slow; check the FMP throttle |
| `ext_get_timeout` | a single quote read waited past its cap (fill read 30 s, fresh exit price 20 s); the fetch still finishes in the background | retried next cycle; many of these: FMP is slow |
| `ext_session_ended` | the session changed between the decision and the order (e.g. a sleeve still running at 16:00 / 20:00) | none: the order is not sent; blocks that cycle's S3 arm-only entries |

A BUY with one of these is skipped (logged); an exit or stop with no usable bid is not sent
and is retried next cycle (`Extended-hours (post) exits not sent this cycle (no usable bid)`).
Exits are re-priced off a fresh bid right before submission with the wider
`PAPER_EXT_EXIT_LIMIT_BUFFER_BPS` (50 bps); an exit the bid still fell through is logged as
`Extended-hours (pre) exits rejected as not marketable this cycle: SYM=n` — if one name repeats
every cycle in a fast gap, raise the exit buffer (paper only) or wait for the open.
**Stops on thin names.** A held name with no fill-usable bid still gets its ATR stop judged, on a
stop-check bid: the same session's quote up to `PAPER_EXT_STOP_CHECK_MAX_AGE_SECONDS` (2 h) old
and `PAPER_EXT_STOP_CHECK_MAX_SPREAD_BPS` (500) wide (log: `Extended-hours (post) ATR stops judged
on a stop-check bid ... N triggered [...]`). A triggered stop is sent only with a fresh fill-usable
bid at submission; otherwise `Exit SYM not sent this post-market cycle: no usable bid at
submission (...)` and it is re-checked every cycle (at the latest the 04:00 pre-market or the
open). `ATR stop not evaluated for SYM: price_unavailable` now means the name had no quote at all
from this session (or one wider than 500 bps). All five are paper-only settings.
A name whose quote just stands unchanged (thin after-hours names often do for 20-50 min): the
one forced re-read at submission returns the same old print, and since 2026-11-25 (operator,
"Allow old-quote exits"; `PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED`, on) a TRIGGERED ATR stop then
fills against that standing quote at its bid (up to 2 h old, at most 300 bps wide, printed this
session; the broker's `quote_context` shows `old_quote_exit: true`, `quote_age_s` and
`qty_over_touch_size`, which is often far above 1 on thin names). Signal exits, `RISK REDUCE`,
sleeve closes and entries keep the 300 s age limit. Turn the setting off to make old-quote stops
wait for a fresh print or the open again. Any extended-session stop whose submission bid (fresh
or standing) is back above the stop level is held (`stop_not_confirmed`). The shadow ledger's
legs use the same standing quote for their ATR stops. Wide-but-fresh quotes (up to 300 bps) fill for every exit.
The daily-loss limit's start-of-day equity is now taken at the day's first tradable cycle
(usually 04:00 ET pre-market), so it includes the overnight gap.
Expect, from the 2026-11-25 sample, about half the names to be unquotable pre-market.

### 3.23 A step timed out and left threads running

**Symptom:** the daemon log shows `Cycle abandoned (step '...' timed out ...)` and, about
`DAEMON_CYCLE_THREAD_JOIN_SECONDS` (default 30) later, `worker thread(s) still running after
...; freeing the run slot anyway`.

**What it means:** the run is recorded FAILED and the run slot is free, so the next cycle can
start. The leftover threads write nothing durable, because the cycle is closed
(`pipeline/cycle_abandon.py`), but they still use CPU and may hold the FMP rate limiter.
`OrchestratorDaemon.status()["abandoned_threads_alive"]` counts them.

**What to do:** if the count stays above 0 across cycles, a step is wedged on a blocking call.
Find it from the stall alert's stage name and the log. Restart the stack (`launchctl kickstart -k
gui/$(id -u)/com.investyo.stack`) to clear the threads. Background:
`docs/known_issues/daemon_step_timeout_leftover_threads_2026_11.md`.

### 3.24 The per-step cycle record and the three diagnostics artifacts (2026-11-26)

**`OUTPUT_DIR/cycle_steps.json`.** The daemon's cycle owner (`main_orchestrator._main_body_impl`, `finally` after
`runner.run`) writes it after every full cycle: one row per pipeline step (`ran`, `skipped`, `failed`, `timed_out`,
`not_reached`), `outcome`, timestamps and `total_seconds`. Unlike `state_snapshot.json` it is also written when a step
raised or timed out and the cycle was abandoned, which is exactly when you need it (Today shows it as "Last cycle, step by
step"; `GET /pipeline/last-cycle`). It is not written for a synthetic-data cycle. Missing file means no full
cycle has run since this shipped: Today shows an empty state with the reason. Safe to delete; the next cycle rewrites it.

**Diagnostics artifacts.** Three Research, Diagnostics cards read JSON files from `OUTPUT_DIR/diagnostics/` and show the
command that produces a missing one. Run from the repo root (`OUTPUT_DIR` is `settings.OUTPUT_DIR`; substitute its path):

```bash
mkdir -p "$OUTPUT_DIR/diagnostics"
# Record integrity: synthetic cycles or leaked test runs in the live record
python scripts/audit_synthetic_data_leftovers.py --out "$OUTPUT_DIR/diagnostics/record_integrity.json"
# Paper cost calibration (Mac: needs the real broker fills and FMP)
python -m scripts.paper_cost_calibration --fetch --interval 1min --json-out "$OUTPUT_DIR/diagnostics/paper_cost_calibration.json"
# V3X tail attribution (Mac only: needs FMP and the macro store)
python -m validation.paper_rules_tail_attribution --source fmp --out-dir "$OUTPUT_DIR/diagnostics"
```

An artifact older than 7 days is still shown, with its age; re-run its command to refresh. The V3X card refuses a replay
whose source is not `fmp`. Nothing writes these on a schedule yet.


---

### 3.25 Paper lab automatic reads (`scripts/lab_scheduler.py`, 2026-11-27)

The operator chose "Auto-run and push" for the paper lab's one-time backtest reads
(`docs/experiments/lab_README.md`, 2026-11-27). The timer `com.investyo.lab-scheduler`
(Tuesday–Saturday 02:30, §5.1) runs one pass:

1. **L9's coverage**, frozen first to `OUTPUT_DIR/lab_studies/l9_random_lottery_coverage.json`.
   Its `common_start` fixes the window guard B is measured on. No group is read before it.
2. **Each group** (L1, L3, L5, L6; L7 and L8 only freeze coverage until lab plan PR 4 builds
   their books): coverage frozen once, then the one `lab_backtest --freeze` read in the same
   pass (`LAB_COVERAGE_COOLING_DAYS`, default 0). Every run uses
   `lab_studies/lab_candidates.txt` (snapshot once) and the last NYSE session before the pass
   as its end. Caches: `LOCAL_DATA_ROOT/lab_caches/scheduler/` (keyed by that end; every group's are
   pruned to the newest few after each pass, never the one a group's coverage record names or a
   refused coverage pass pinned. An unreadable coverage record deletes nothing of that group (look
   for `caches not pruned` in the scheduler's log). The sleeve stage prunes L7's events cache by the
   same rule. A pass, or `lab_sleeve_build --run`, with `--output-dir` and no `--cache-dir` prunes
   none of them).
   **Keep markers.** `<stem>_<end>.pkl.keep` is an empty file beside a cache that a coverage record
   names, and no run deletes a marked date, whatever its `OUTPUT_DIR`. This matters because a checkout
   can override `OUTPUT_DIR` (`.env.example` ships a relative `./output`) while the cache folder is
   shared, so a run there sees no coverage records. Markers are written at three points: by the
   coverage pass, before it writes the coverage record (if a marker cannot be written the coverage is
   not frozen: an `error` event, retried next pass); at the start of every scheduler pass but a dry
   run, for the records that already exist (a failure there logs `keep marks not written`); and
   before anything is pruned. `lab_sleeve_build --run`
   on its own marks L7 only, and only when it reaches L7's rows. A marker that cannot be written
   before pruning deletes nothing of that group (`caches not pruned` in the log). **Do not delete
   `.keep` files.**
   **Rollout order.** The first lab run after deploying this should be a real (not dry) scheduler pass
   from the live checkout; the nightly timer's pass is one. `lab_sleeve_build --run` is not enough
   (L7 only). Wave 1's caches were never pruned before, so they have no markers yet and a run on
   another `OUTPUT_DIR` made first could delete one that a waiting read needs. A checkout on older
   code ignores markers: update it, or do not use it for lab runs.
   **Limits.** The end a refused coverage pass pinned (not frozen) is not marked (losing that file
   costs only a refetch). Two runs on different output dirs share no lock, so one pruning while another
   is still in its coverage pass can delete a cache before it is marked. Markers are permanent, also
   those written by scratch `--output-dir` runs, and a marked cache is never deleted, so disk use grows
   slowly.
3. **After a read freezes:** L9's window for that group (`lab_studies/l9_windows/<study>.json`),
   both guards appended to `lab_studies/lab_guards_log.jsonl`, a push, and a draft dated note
   `lab_studies/<study>_note.md`. An agent copies the note into the study file in a docs PR.
4. **L9's own read** freezes once L1, L3, L5 and L6 have.

Everything is write-once: a frozen file is never rewritten or re-run. Nothing is adopted here.

| You see | Meaning | Do |
|---|---|---|
| Push "Lab Lx: held" | Its frozen coverage is short of the 500-name universe on some rebalances | Read the coverage file. If the read should still run: `python scripts/lab_scheduler.py --release-short lx` (L9 too, if it is held) |
| Push "Lab Lx: held" saying "held by the operator" | You (or an agent at your request) ran `--hold lx`; the coverage froze, the read waits | When it may run: `python scripts/lab_scheduler.py --unhold lx`. A hold outlasts any cooling |
| L2's coverage looks wrong during its 7-day cooling | The read has not frozen yet, so it can still be stopped | `python scripts/lab_scheduler.py --hold l2 --reason "..."` before the cooling ends (the push names the date); fix the data, then `--unhold l2` |
| Push "Lab Lx: error" | A run failed; nothing was frozen | It is retried next pass; read `~/.stockpy_local/output/scheduled_lab_scheduler.err` |
| "waiting: L9's coverage is not ready" | Every group waits for L9's common start | Release or fix L9's coverage first |
| A read you think is wrong | Frozen files are never deleted to re-run | Add a dated note to the study file; the read stays as the record |

**Wave 3 (L14 to L16, 2026-12-21).** Their coverage can end in a STOP, which is permanent, so a
pass on broken inputs is refused instead of judged. `lx` below is `l14`, `l15` or `l16`.

| You see | Meaning | Do |
|---|---|---|
| "Lab Lx: stopped" | The frozen coverage triggered the study's own STOP rule. The read never runs; the group counts as p = 1 | Nothing. It cannot be undone |
| "Lab Lx: held", "its STOP rule triggered on it ... not final" | The STOP was counted on a universe short of 500 names, which may have caused it | Read `lab_studies/<study>_coverage.json`. To accept it, which makes the STOP final: `python scripts/lab_scheduler.py --release-short lx`. Otherwise leave it held and have the shortfall looked into; there is no command that redoes a frozen coverage |
| "Lab Lx: held" without a STOP | As for every group: short coverage | `python scripts/lab_scheduler.py --release-short lx` lets the read run |
| "Lab Lx: error", "coverage refused ... fetches failed (NAMES)" | Some downloads failed. The end is pinned, so the next pass asks only for those | Wait a few nights. If the same names keep failing (`lab_studies/.coverage_pending_<study>` counts the passes) and you accept them as having no rows: `python scripts/lab_scheduler.py --release-failed l15 --symbols AAA,BBB --reason "delisted, FMP errors"` (L15, L16, L18 and L20 only). It refuses a name that did not fail, and works only before the coverage freezes |
| "coverage refused ... below the N% sanity floor", "not one name has ...", "sector map ..." | The input arrived but is mostly unusable: a renamed field, an empty download, a bad `forecasting/data/ticker_sectors.csv` | Have the input or the parser fixed. Each pass downloads L15's or L16's rows again (about 25 MB); to pause that, unload the timer (§5.1), since `--hold` stops only the read |
| "freeze refused: a wave-3 pre-freeze check failed (...)", "retried next pass" | The read did not match its frozen coverage, or something in it was not measured. Nothing was frozen | Nothing yet; it is tried once more |
| "freeze refused ... not re-run until one changes" (waves 2, 3 and 5, and L17) | The same refusal twice, on the same code and inputs | Fix the cause; a new commit or changed input runs it again by itself. After a fix it cannot see (bars, disk): `python scripts/lab_scheduler.py --release-refused lx` |

Each distinct set of coverage reasons is pushed once; repeats are in the last-pass record only.
To stop a read for any other reason: `python scripts/lab_scheduler.py --hold lx --reason "..."`,
then `--unhold lx`.

**L17 (2026-12-23)** has no STOP rule and no other new command. "control_undecided" for it means L5's
eligibility record is missing or unreadable, so L17 was not decided; it is tried again the next night. Never
write either record by hand.

**Wave 5 (L18 to L20, 2026-12-26).** Backtest only, no paper sleeve, read after L17 on the `from2005` bars, own
Holm family (m = 3). The wave-3 STOP rules and the wave-3 table above apply, with `lx` = `l18`, `l19` or `l20`.
L18 and L20 each keep their own EDGAR facts cache (`l18_facts_v2_<end>.pkl`, `l20_facts_v2_<end>.pkl`); L20 copies what
L18's holds for the same end, so a name is normally fetched once. A pass that could not read more than 1% of the names
(status `error`) is refused and retried, never frozen as a STOP. L19's pass is
refused when the vendor's volume looks already split-adjusted (`volume_unit_check`): bring that one to a developer.
`--release-failed` also takes `l18` and `l20`; L19 reads prices and volume only and takes none. A coverage pass
or read is also refused when, on average, under half of a month's universe members have any usable input (a
filing with facts for L18 and L20, a session with volume for L19).

**See what would run:** `python scripts/lab_scheduler.py --dry-run` (runs, writes and pushes
nothing). **Turn it off:** unload the timer (§5.1). **Run now:**
`launchctl kickstart gui/$(id -u)/com.investyo.lab-scheduler`. The first pass fetches bars
for three data families and EDGAR facts for L3 and L8, so it can take hours; later passes
only check files.

**The last-pass record (2026-11-30).** After every real pass the scheduler writes
`OUTPUT_DIR/lab_studies/lab_scheduler_last_pass.json` atomically: `started_at`, `finished_at`,
`exit_code` (1 when any event is an error) and every event of the pass. A dry run,
`--release-short` and a pass that finds the lock held write none; a pass that raises still writes
one, with a `scheduler` error event. The PWA's Testing health strip (Experiments tab, Today card;
`GET /system/testing-health`) reads it: the counts per event kind and a line for each held read,
error or paused lab sleeve. It passes on the text of held, waiting, error and coverage-frozen
events only; a frozen read, a guard result or a sleeve event is counted, never shown (those carry
results). Before the first record exists the strip shows "no last-pass record yet" and the last
`at` stamp of `lab_guards_log.jsonl`. A pass older than 96 h (the timer skips Sunday and Monday)
turns the tile amber.

**Addendum: the paper-lab sleeve stage (C1 PR 1, 2026-11-27).** Before the reads (since
2026-12-24; and once more after them when a read froze in that pass), each pass runs
`scripts/lab_sleeve_build.py` (it places **no order**; the trading step is a later PR). It decides
each group once, on the gate only, into `OUTPUT_DIR/lab_sleeves/eligibility/`; on signal nights it
writes each trading sleeve's target book once to `lab_sleeves/targets/` and each signal day's
universe to `lab_sleeves/universe/`; once a sleeve has started it records the replay twin and the
live NAV in the lab database (`lab_replay_days`, `lab_sleeve_marks`). **The timer must be installed
before the start** (originally 2026-12-31, for the Friday 2027-01-01 02:30 pass that was to decide the groups starting 2027-01-04; the start moved to 2026-12-01 on 2026-11-30, so the next pass decides them) and
writes their first targets. Pushes arrive as "Lab SLEEVES: ...".

| You see | Meaning | Do |
|---|---|---|
| "sleeves decided: <group> paper trades from ..." / "does not paper trade" | The group's write-once eligibility | Nothing; read `lab_sleeves/eligibility/<group>.json` for the gate fields |
| "sleeves unreadable" / "sleeves read date unknown" | A read file is unreadable, or a hand-frozen read has no freeze date | Fix the file, or add the draft note `lab_studies/<group>_note.md` starting `- YYYY-MM-DD`; retried next pass |
| "sleeves schedule drift" | A rebuilt target or universe differs from the frozen one (usually revised vendor bars) | The frozen file stands; see `lab_sleeves/targets/drift.jsonl` |
| "sleeves disagreement" | A read frozen later disagrees with a shared control's gate decision | The decision stands (operator answer 3); note it in lab_README |
| "error: ... bars end ..., not ..." | FMP had not served the last session yet | Retried next pass |

**Rehearse** before the start: `python scripts/lab_sleeve_build.py --rehearse 2026-11-30 --skip-l3`
(every arm's target for that signal day, into `~/.stockpy_local/lab_caches/rehearsal/<date>/`; never
under `lab_sleeves/`). **Status:** `python scripts/lab_sleeve_build.py --status`. After 2026-12-31,
copy `lab_sleeves/universe/lab_universe_2026-12-31.json` to `docs/experiments/` in a docs PR
(lab_README rule 1).

**Addendum: the lab's safety stops (C1 PR 2, 2026-11-27).** The same stage then checks, for every
sleeve that has had a fill, the three stops in lab_README on the last finished session: drawdown
worse than 25% (exactly 25% passes); a treatment more than 15 points worse than its control on the
same day (exactly 15 passes); tracking error against the replay twin above 5% annualized over the
last 20 sessions (exactly 5% passes; not measured until 20 clean sessions after the first fill).
A tripped stop **pauses** the sleeve: it holds its positions, places no orders and keeps being
marked. It is never a verdict. One row in `lab_sleeve_pauses` (lab database) and one
high-priority push "Lab SLEEVES: sleeves paused".

| You see | Meaning | Do |
|---|---|---|
| "sleeves paused: lab/... PAUSED on <day>: ..." | A stop tripped | Read `python scripts/lab_sleeves.py --status`. Tracking error usually means a bug (fills, prices, a missed rebalance); drawdown may be the market. When you have looked: `python scripts/lab_sleeves.py --unpause <sleeve> --actor <you> --reason "<why>"` |
| "sleeves stops not current: no <day> mark for ..." | The pass ran after the next open, or bars or the ledger were unavailable | Those sleeves place no orders until a pass marks them; check `scheduled_lab_scheduler.err` |

**Un-pause is the operator's call only** (an agent never runs it on its own judgment). The pause
row is kept with who, when and why; the stops re-arm from that day (the drawdown peak and the
tracking-error window restart), and the sleeve trades again at its **next scheduled rebalance**
(a target signalled on or after the un-pause), never at once. There is no setting to turn the
stops off.

**Addendum: the lab sleeves trade (C1 PR 3, `LabSleeveStep`, 2026-11-27).** From
`PAPER_LAB_START_DATE` (2026-12-01; was 2027-01-04 until the 2026-11-30 operator move) each daemon cycle in **regular hours** trades the eligible lab
sleeves on the separate lab ledger toward their frozen target books: on a fill day the first
regular-hours cycle freezes each sleeve's plan (`lab_sleeves/plans/<group>/<arm>/<fill_day>.json`),
and that cycle and the next ones send only what is left (sells first). The live daemon runs
hourly (`ORCHESTRATOR_INTERVAL_SECONDS=3600`), so the first rebalance (2026-12-01 under the 2026-11-30 move) (about 950 orders if
every stock arm trades) spreads over the first regular-hours cycles at the lab's own limit of
`PAPER_LAB_MAX_ORDER_RATE_PER_MIN` (60) orders a minute; the main account's limit (10) is unchanged.
It never trades pre/post, a paused sleeve, or a sleeve whose stops were not evaluated for the last
session.

**Order rate of the other paper sleeves.** The forward-test, module and rule-arm sleeves have their own limit,
`PAPER_SLEEVES_MAX_ORDER_RATE_PER_MIN` (60, since 2026-12-22). Set it to 10 to restore the old pacing.

**Before the start (2026-12-01 since the 2026-11-30 operator move; first targets come from the pass that decides each group):** the scheduler timer installed; after the pass that decides the groups
`python scripts/lab_sleeve_build.py --status` shows the decided groups and their targets, and
`python scripts/lab_sleeves.py --preview` shows the orders the first regular-hours cycle of the start
date (`PAPER_LAB_START_DATE`, 2026-12-01, a Tuesday) would send (it writes, orders and pushes nothing).

| You see | Meaning | Do |
|---|---|---|
| Push "Lab sleeves: targets missing" | A fill day with no target for that sleeve (the nightly stage failed or the timer is not installed) | Check `scheduled_lab_scheduler.err`; run `python scripts/lab_sleeve_build.py --run`; the sleeve trades late once the target exists (the lag is recorded) |
| `lab_sleeves_status.json` row `skip: ...` | Why a sleeve did not trade this cycle (paused, stops not current, done, before start) | Usually nothing; `python scripts/lab_sleeves.py --status` |
| Plan status `cash_skips` / `blocks` | A buy lacked cash, or the risk gate refused it | Read it; the fidelity read fails a rebalance only when more than 0.5% of the sleeve stayed unbought for lack of cash (lab_README, 2026-12-27) |
| Plan status `done_reason: "cash_limited_remainder"` | The fills cost a little more than the plan's quotes, so the last buy took only the share that fit, and the shortfall left is at most 0.5% of the sleeve's NAV | Nothing; the replay twin's tracking-error stop still sees the difference |
| The cycle after a lab fill day starts late | A busy fill day (the first session of a month): about 950 orders at 60/min hold `LabSleeveStep` up to 0.8 x `PIPELINE_STEP_TIMEOUT_SECONDS` (~24 min), and cycles run one after another. The pacer admits 59 orders per 61 s, so the time is orders / 59 x 61 s plus ~3.5 min of serial quotes before the first order (measured 2026-12-02: 975 orders, 1231.7 s) | Expected once a month; orders past the deadline are deferred to the next cycle (sleeves that sort last, e.g. `lab/l6_*`, `lab/l7_*`, `lab/l8_*`, lag an hour). 2027-01-04 (monthly + quarterly + weekly arms, first L3 and L8 fills) is estimated at ~1,500-1,700 orders, so expect a deferral; see `docs/known_issues/lab_sleeve_fill_day_duration_2026_12.md` |

**The 3-month fidelity reads (`scripts/lab_paper_read.py`, 2026-12-27).** The nightly pass checks every trading group's
sleeves against their own replays and freezes each group's read once, in the first pass after its date (first: L1, L5, L6 on 2027-02-26),
to `lab_studies/<group>_fidelity.json`. It places no order and changes nothing that trades. `python scripts/lab_paper_read.py`
prints the frozen reads and the progress so far.

| You see | Meaning | Do |
|---|---|---|
| `fidelity_early_warning` | Before its date, one test would fail as things stand (pushed once per sleeve and test) | Look for the cause now: a missed rebalance, a short buy, a wrong charge |
| `fidelity_waiting` | The read is due but something cannot be measured (the text says what) | Fix the input; it is retried every night and never guessed |
| `fidelity_frozen ... passed` | All four tests passed for every arm and the control | Nothing; the 12-month read is next |
| `fidelity_failed` (high priority) | A test failed; the file says which | Fix the cause, then the operator restarts the clock: `python scripts/lab_paper_read.py --restart <group> --actor <you> --reason <what was fixed>`, on the Mac, before the open or after the close. The new clock starts at the next open. It works once: after a second failure the group is dropped by rule, but no code stops its sleeves; that is the operator's step |

**The 12-month, A1 and O1 reads (`scripts/paper_study_reads.py`, 2026-12-27).** The same nightly pass computes each of these once,
when due, and freezes it to `OUTPUT_DIR/lab_studies/`. Until a read is due it compares nothing. `python scripts/paper_study_reads.py`
prints the frozen reads. Nothing changes trading.

| Read | File | Due | What it says |
|---|---|---|---|
| Lab edge read, per group | `<group>_edge.json`, then `_edge_2.json`, ... | The group's `edge_read` date (moved by a fidelity restart), after the fidelity read is settled | `adopt` (recorded only), `drop` or `inconclusive` (read again 12 months later, on every day) |
| A1 agent picks | `a1_agent_picks_read_1.json`, `_2.json` | 252 usable paired returns (504 for the second look) | The study file's decision table |
| O1 options shadow | `o1_options_shadow_read.json` | 24 closed `put` trades, or 2029-01-31 | Numbers only, no verdict |

| Event | Meaning | What to do |
|---|---|---|
| `read_frozen` | A read was saved (pushed once) | Read it. Automatic adoption of an `adopt` is registered (lab_README, 2026-11-27) but not built; a `drop` does not stop sleeves by itself |
| `read_waiting` | The read is due but an input is missing (the text says which) | Fix the input; it is retried every night and never guessed |
| `error` | A study read failed with a code error | Report it; the other reads still ran. The pass exits non-zero |
| `read_health_check` | A1 reached 63 usable marks (once) | Run `python -m execution.agent_paper status`; check operations only, never an arm's value |

**Where you see them (2026-12-28).** Strategies, Experiments, Scoreboard: a saved read appears on its study's row (the lab row, O1
or A1) with its result, one sentence and the details behind it. Before that the row says when the next read is due. A saved
12-month `adopt` or `drop`, A1's final look and O1's read mark the row **Decided**; nothing changes what trades. The screen
reads only the saved files, so it cannot show a comparison early. What a row can say instead of a result:

| The row says | Meaning |
|---|---|
| "this date has arrived and no read is saved yet" | Normal until the next 02:30 ET pass. If it persists, look for a `read_waiting` or `fidelity_overdue` event |
| "the 3-month read failed; ... once the clock is restarted" | No next date exists until you run the `--restart` above |
| "Unreadable" | A saved file is damaged, or `OUTPUT_DIR/lab_studies` cannot be read (the card says which). Do not delete or edit a read; report it |

**Turn the lab's trading off:** `LAB_SLEEVES_ENABLED=false` (Paper Broker screen, "Paper-lab ledger"
group, or `.env`); positions are held, targets, marks and stops keep running. **Roll back:** revert
the PR; lab positions stay on the lab ledger, never on the main account.

### 3.26 M1's module-sleeve read (`scripts/module_sleeve_read.py`, report only, 2026-11-27)

M1 (`docs/experiments/m1_module_sleeves.md`) asks whether each of the 18 signal modules' paper
sleeves earns more per round trip than `module/control_random`. The daily rule-evidence timer
(`com.investyo.daily-rule-evidence`, weekdays 18:15 ET, its last step) runs the read. It is
**report only**: it never adopts a module, never changes `SIGNAL_WEIGHTS` or any other setting and
places no order.

- **Before the read point** it prints progress only: closed round trips per sleeve (entered from
  2026-11-28) toward 120, the trips left out by reason, weeks elapsed and the control's projected
  read date. No mean, no difference, no verdict.
- **The read day** is the day of the control's 120th closed trip, or the hard stop 2027-11-26. The
  first run after that day freezes the read once to `OUTPUT_DIR/module_sleeves/m1_read.json`, pushes
  "M1 read frozen (report only)" and drafts `OUTPUT_DIR/module_sleeves/m1_note.md`. Later runs print
  the frozen file.

```bash
python scripts/module_sleeve_read.py            # progress, or the frozen read
python scripts/module_sleeve_read.py --dry-run  # compute and print; write and push nothing
```

| You see | Meaning | Do |
|---|---|---|
| `M1: DATA_UNAVAILABLE` (exit 2) | The paper closed trades could not be read (a database error, or a database without the `partial_close` column) | Nothing is frozen; fix the database and the next run tries again |
| `M1: FROZEN_UNREADABLE` (exit 2) | `m1_read.json` exists but cannot be parsed or is not M1's read | Never delete it to "re-run" (the read is once only). Look at it; restore it from a backup if it was damaged; record what happened as a dated note in the study file |
| Push "M1 read frozen" | The one read is done | An agent appends `m1_note.md` to the study file in a docs PR. A PASS is a candidate for a `SIGNAL_WEIGHTS` change **you** decide; it is not a deployability verdict |

### 3.27 The rule-study queue: slots, activation, settling (`scripts/rule_study_queue.py`, D1 PR 2)

At most `MAX_ACTIVE_STUDIES` (5, since 2026-11-30) rule studies collect at once. S2 and S3 hold two slots and S4, S6 and S5
are queued, in that order (`execution/rule_studies.py::STUDY_QUEUE`); with three slots free all three activate in
one daily pass. The daily rule-evidence timer (weekdays
18:15 ET) runs the queue step after the promotion (§3.21).

- **A slot frees when a study's shadow read freezes** (`OUTPUT_DIR/rule_studies/<study>_read.json`). From
  then on the study **settles**:
  - it opens no new shadow legs; its open legs still exit;
  - for S3, its rule-arm paper sleeves open no new entries and only manage open positions to exit
    (operator answer 4);
  - its report and its promotion carry on as before.
  - An unreadable, stale or pending frozen file does not count: the slot stays held.
- **Activation.** The first queued study activates when three things hold:
  - its collection code exists;
  - every study it waits for has settled (no registered study waits for another since 2026-11-30: S5 no longer
    waits for S2; the `waits_for` mechanism remains);
  - a slot is free.

  S5 also needs a usable live `PAPER_PIPELINE_ATR_STOP_MULTIPLE`, the multiple it takes at activation
  (`control_unavailable` below; §3.30).

  It gets a write-once record `OUTPUT_DIR/rule_studies/<study>_activation.json`, a push and a draft
  note `<study>_activation_note.md`, which an agent appends to the study file. Collection starts the
  next ET day.
- **Strict order.** If the head cannot activate, nothing behind it does, and the slot stays empty.
  Since 2026-11-28 (D2 PR 2) **S4 is activatable**: it activates on the first daily pass after a slot
  frees (today it is `waiting_for_slot` while S2 and S3 collect). S6 (D2 S6 PR 2) and S5 (D2 S5 PR 2,
  2026-11-29) are built too; they stay behind S4 (`queued_behind:s4_extended_hours_entries`) until it
  activates, then S5 behind S6.
- **S4's ADOPT is report-only and never "settles".** A frozen S4 read that says ADOPT recommends arm B,
  but no setting can switch extended BUYs off, so the promotion reports `manual_adoption` and writes
  nothing (no audit row). `is_settled(s4_extended_hours_entries)` therefore stays False ("its promotion
  is still pending") forever. That is harmless: nothing waits on S4 (no study registers a `waits_for` since 2026-11-30),
  and S4's slot frees when its read freezes, whatever the verdict. Applying it is a code PR (one new
  paper-only `PAPER_PIPELINE_*` key) and the operator's call (§3.28). S5's ADOPT is applied (one of
  its two paper-only adoption keys, D2 S5 PR 3, §3.31), so it settles on its terminal row; nothing
  queues behind S5 (§3.30).

```bash
python scripts/rule_study_queue.py --status    # slots and queue, writes nothing
python scripts/rule_study_queue.py --dry-run   # what this pass would activate, writes nothing
```

| You see | Meaning | Do |
|---|---|---|
| `collection_not_built` | The study's collection code is not merged yet (D2) | Nothing; it stays queued |
| `waiting_for_slot` | Every slot (5) is held by studies still collecting | Nothing; it activates after a read freezes |
| `waiting_for:<study> (...)` | A registered `waits_for` study has not settled (none registered since 2026-11-30) | Nothing; or settle that study's promotion (§3.21) |
| `queued_behind:<head>` | Strict order: the head cannot activate yet | Nothing |
| `control_unavailable:PAPER_PIPELINE_ATR_STOP_MULTIPLE=<live>` | S5 only: the live ATR multiple it would take at activation is missing, non-numeric, non-finite or <= 0 (for example 0, stops off), so it is held queued rather than activated with nothing to take | Nothing, if the stop is off on purpose. Otherwise restore a usable multiple; S5 then activates at that value on the next daily pass (any usable value is taken) |
| `activation_unreadable` / `activation_stale` / `activation_orphan` (exit 2) | The activation record cannot be read, the registered definition changed after activation, or a record exists for a study with no code. The study collects nothing and **still holds its slot** | Do not delete the record to "retry". Read it. If the record is damaged, restore it from a backup. If the definition changed on purpose, record a dated note in the study file and decide by hand whether to retire the study (status `closed`) |
| Push "over the cap" (exit 2) | More studies hold slots than the cap, for example a code change re-based a frozen study | Nothing new activates and nothing is deactivated; fix the registry in a PR |

**Turn activation off:** `RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED=false`. The step then only reports. A
study already active stays active. The frozen-study rules (no new legs or sleeve entries after a freeze)
are not behind this setting. To restore the old behaviour, revert D1 PR 2.

### 3.28 S4's deferral rows and its read (`rule_shadow_deferrals`, D2)

S4 (`docs/experiments/s4_extended_hours_entries.md`) pairs each main_pipeline entry decided in the pre or
post session with a deferred twin. Arm A's leg mirrors the real extended fill (in `rule_shadow_legs`);
arm B waits in **`rule_shadow_deferrals`** (`quant_platform.db`, one row per entry, written with A's leg
in one transaction) until the first usable regular-hours cycle of its target session (the same day for
a pre entry, the next NYSE session for a post entry; from 09:30 ET plus the daily-bars cache TTL plus
60 s, 09:46 ET with the default).

| `status` | Meaning | In the read |
|---|---|---|
| `pending` | B has not resolved yet: before its target session's first eligible cycle, or that cycle had no row / no price (`b_unpriced_cycles` counts them), or the NYSE calendar was unavailable (`target_session_date` NULL, recomputed later) | Blocks the read point until resolved; at the hard stop dropped, counted (`pending_at_hard_stop`) |
| `opened` | B opened at that cycle's dashboard `Price` (its leg is in `rule_shadow_legs`, same `source_entry_ts` as A's) | A pair: d = B - A |
| `deferred_cancelled` | At that cycle the row's `Action Signal` was not BUY / STRONG BUY, or the name had an exit row: B opens nothing | Kept, B = 0 (`b_pre_macro_signal` = BUY is disclosed) |
| `a_exited_first` | A closed in an earlier cycle, before B could open | Kept, B = 0 |
| `a_lost` | A's leg was lost (no row for 3 sessions) before B could open | Dropped, counted |
| `b_unpriced` / `b_missed_session` | The target session passed: its eligible cycles found no price / no eligible cycle ran | Dropped, counted |

**Where to look.**

```bash
python scripts/rule_study_report.py --study s4_extended_hours_entries      # progress, or the read
python scripts/rule_study_report.py --study s4_extended_hours_entries --json
sqlite3 ~/.stockpy_local/quant_platform.db \
  "SELECT status, COUNT(*) FROM rule_shadow_deferrals WHERE study_id='s4_extended_hours_entries' GROUP BY status"
```

(The SQL shows the cancelled and exited-first counts the report hides before the read point: looking is
allowed, acting on it is not; the registration fixes the read.) A row stuck in `pending` for days after
its `target_session_date` means no regular cycle ran since; the next regular cycle resolves it
(`b_unpriced` or `b_missed_session`). A NULL `target_session_date` means the `holidays` package was not
importable when the entry was keyed.

**Reading the report.** Before the read point it prints only the extended entries counted (of 80), legs
per arm by status, weeks elapsed (of 40), the read point and the pending-B count. At the read point:

- `READ PENDING ... marks pending`: an open leg (or one closed today) needs the stored close of the last
  completed session, and that close must be later than its entry. A post entry, or a B opened today,
  waits a day; a close not stored yet waits up to 3 sessions, then the pair drops (`mark_gap`). Nothing
  measured is printed while it pends, and nothing is frozen.
- `READ PENDING ... verdict unavailable`: the A-shadow agreement with the real closes is unavailable
  (fewer than 10 comparable real closes) with at least 40 usable pairs. With fewer than 40 usable pairs
  the read freezes as UNDERPOWERED anyway (operator answer 3).
- Frozen: `usable pairs`, `mean d` (B - A, needs at least +0.50%), the one-sided p and its mirror, the
  5th-percentile trades, the drops by reason, the exploratory splits, the disclosures (cancels whose
  pre-macro signal was BUY; B legs opened at the prior stored close, i.e. the day's vendor bar was not
  yet published at the eligible cycle) and the verdict: ADOPT, KEEP (`[extended_better]` when extended
  entries were significantly better), UNDERPOWERED or SHADOW_INVALID.
- **ADOPT is a recommendation only** (§3.27). The promotion prints `manual_adoption` and writes nothing.
  Deferring extended BUYs needs a code PR adding a paper-only setting; never edit `.env` or the runtime
  flags for it.

### 3.29 S6's sizing rows, its read and the flat-sizing key (`rule_shadow_sizing`, D2 S6)

S6 (`docs/experiments/s6_sizing.md`) gives every main_pipeline paper entry two legs in `rule_shadow_legs`
(arm A and B, both at the real fill and qty, so the same return) and one row in **`rule_shadow_sizing`**
(`quant_platform.db`, written with the legs in one transaction) holding each arm's weight: `w_a` (the
live weight the entry-decision log recorded), `w_b` (the probe as live applies it; equal to `w_a` on a
probe entry, 0 with `w_b_reason` when live would have withheld the probe), the `sizing_source`, the
probe setting, the floor flag and the sizing path. Legs open only in the cycle that entered the position
(a later cycle skips it as `late_open`).

**Where to look.**

```bash
python scripts/rule_study_report.py --study s6_sizing      # progress, or the read
python scripts/rule_study_report.py --study s6_sizing --json
sqlite3 ~/.stockpy_local/quant_platform.db \
  "SELECT sizing_source, COUNT(*), SUM(ABS(w_b - w_a) > 1e-9) FROM rule_shadow_sizing WHERE study_id='s6_sizing' GROUP BY sizing_source"
```

**Pauses** (no new legs; open legs still exit): the decision log off (`entry_decision_log_off`), the
probe weight 0 (`probe_weight_off`), the live probe weight different from its value at activation
(`control_setting_changed:PAPER_PIPELINE_PROBE_WEIGHT=...`), or the ATR multiple unusable. A changed ATR
multiple or floor flag never pauses it.

**Reading the report.** Before the read point it prints only the entries counted (of 100), legs per arm,
the divergent count (entries whose two weights differ, of the 25 needed), weeks elapsed (of 26) and the
read point. At the read point:

- `UNDERPOWERED` straight away when the complete 100-entry cohort has fewer than 25 divergent entries (or
  the hard stop comes short): decided from the weights alone, frozen even with the agreement unavailable
  (operator answer 3).
- `READ PENDING ... marks pending` / `verdict unavailable`: as for S4 (§3.28): a mark close not stored
  yet, or the A-shadow agreement unavailable on a powered cohort. Nothing measured is printed, nothing is
  frozen.
- Frozen: the weight sums and their ratio (`NOT_COMPARABLE` when Σw_B > 1.25 × Σw_A), the usable pairs,
  mean d in dollars per $100k, the 95% lower bound and its mirror, the 5th-percentile dollar outcomes, the
  drops, the B return mismatches, the exploratory lines and the verdict: ADOPT, KEEP (`[kelly_better]`),
  UNDERPOWERED, NOT_COMPARABLE or SHADOW_INVALID.

**Adoption: `PAPER_PIPELINE_FLAT_PROBE_SIZING`.** An S6 ADOPT is applied by the rule-study promotion
(§3.21) as `PAPER_PIPELINE_FLAT_PROBE_SIZING=True` in the runtime-flags store: every main_pipeline paper
BUY that live would size is then sized at the probe (`sizing_source = flat_probe` on its decision row
and entry snapshot), or skipped as `flat_probe_unavailable` when the probe cannot run that cycle. Paper
only: the advisory path and the Robinhood queue never read it. The promotion refuses with
`baseline_changed` if the probe weight or the floor flag moved since activation, and defers while S3 is
unsettled. To undo it:

```bash
python scripts/rule_study_promotion.py --status            # find the applied row's id
python scripts/rule_study_promotion.py --rollback <id>     # restores the previous override (or removes it)
```

`--rollback` refuses when the live value no longer equals the value written (someone changed it since):
then set it by hand in the settings editor (a `DANGEROUS_KEYS` member: it asks for a typed confirmation),
and update the runtime-flags store override with it.

### 3.30 S5's read and the multiple in force at activation (`kind="exit_rules"`, D2 S5)

S5 (`docs/experiments/s5_exit_rules.md`) is S2's exit study with the arms differing in the exit rule:
A = the live exits (signal, then the fixed ATR stop), B = A + a trailing stop (high-water mark − k × ATR),
C = A + a time stop after 20 NYSE sessions. Every main_pipeline entry opens three legs in
`rule_shadow_legs` at the real fill; the S5 state is on the leg (`high_water_price`,
`high_water_guard_skips`, `time_stop_due_date`, `time_stop_wait_cycles`, `exit_session`).

**k_act, the multiple in force at activation** (operator answer 1, 2026-11-29). S5 takes whatever
`PAPER_PIPELINE_ATR_STOP_MULTIPLE` is live when the queue activates it; every arm, and B's trailing
distance, use it. It is the activation record's `controls_in_force` value
(`OUTPUT_DIR/rule_studies/s5_exit_rules_activation.json`; the draft note carries it too).

- **Before activation:** the queue holds S5 with `control_unavailable:...` while the live multiple is
  unusable (§3.27). The detail page shows "the live PAPER_PIPELINE_ATR_STOP_MULTIPLE at activation (now
  X)", never a fixed value.
- **After activation:** S5 pauses (`control_setting_changed:PAPER_PIPELINE_ATR_STOP_MULTIPLE=<live> !=
  arm A <k_act>`: no new legs, open legs keep k_act and still exit) whenever the live multiple differs
  from k_act, including after an S2 rollback. Restoring k_act resumes it. A record whose recorded value
  is unusable resolves `activation_unreadable` (§3.27); it is never guessed.

**Where to look.**

```bash
python scripts/rule_study_queue.py --status                  # S5's queue row (control_unavailable, waiting_for:s2_atr_stop, ...)
python scripts/rule_study_report.py --study s5_exit_rules    # progress, or the read
python scripts/rule_study_report.py --study s5_exit_rules --json
```

**Reading the report.** Before the read point it prints only k_act, each arm's rule, the entries (of
120), legs per arm by status, the divergent pairs per arm (of the 25 needed), the shadow agreement, weeks
(of 30) and the guard disclosure. There is **no early read** (operator answer 5): the read point is 120
entries with 25 divergent pairs for every treatment arm, or the 30-week hard stop. A complete cohort with
C short of 25 waits for the hard stop, for B too. At the read point:

- At the hard stop the cohort is the entries made by its instant (00:00 ET on the hard-stop date);
  later ones are excluded and counted (`Hard stop at ...: N entries made after it excluded`).
- `UNDERPOWERED` for an arm short of 120 entries or 25 divergent pairs at the hard stop; it freezes even
  with the agreement unavailable.
- `READ PENDING ... verdict unavailable`: the A-shadow agreement is unavailable (fewer than 10 comparable
  real closes) for an arm that is not UNDERPOWERED. Nothing measured is printed and nothing is frozen.
- Frozen (`s5_exit_rules_read.json`): per arm the pairs, mean d (X − A), the 97.5% lower bound, the
  5th-percentile trades and the verdict (SHADOW_INVALID, UNDERPOWERED, ADOPT, KEEP), then the exploratory
  lines (closes by session and reason, time stops and their waits, the mark's guard skips, and the
  non-divergent pairs whose marks differ, which should read 0).
- **ADOPT** writes one of S5's two paper-only adoption keys (D2 S5 PR 3; §3.31). Never edit `.env` or
  the runtime flags for it by hand.

### 3.31 S5's adoption keys: the live trailing stop and time stop (`paper_position_exit_state`, D2 S5 PR 3)

S5 (`docs/experiments/s5_exit_rules.md`) measures two exits added to main_pipeline's live ones (the signal
exits and the fixed ATR stop). Its ADOPT writes one of two paper-only keys, both **off by default** and both
`DANGEROUS_KEYS` members (typed confirmation in any settings editor):

| Key | Arm | Written by an ADOPT | Live effect (main_pipeline paper positions only) |
|---|---|---|---|
| `PAPER_PIPELINE_TRAILING_STOP_ENABLED` | B | `True` | closes `stop_trailing` at the high-water mark − `PAPER_PIPELINE_ATR_STOP_MULTIPLE` × ATR |
| `PAPER_PIPELINE_TIME_STOP_SESSIONS` | C | `20` | closes `time_stop` on the first cycle on or after the 20th NYSE session after entry |

Neither key is ever read by the advisory path or the Robinhood queue (`tests/test_execute_broker_orders_s5_exit_rules.py`
pins it). With both off, `_execute_broker_orders` reads and writes nothing new and its orders are unchanged.

**How it runs each cycle (a key on).** After the signal exits and the ATR stop, for every held main_pipeline
position neither closed, in this order: the trailing stop (on the same row the ATR stop used, with its ATR
choice and bad-price guard; an extended-hours name with no fill-usable bid is judged on its stop-check bid,
detection only), then the time stop (at a usable fill price inside the guard; otherwise it waits and
`time_stop_wait_cycles` goes up by one). A triggered exit is a full URGENT SELL routed like the ATR stop; in
pre/post it is a LIMIT a buffer below the bid, and only the trailing stop may fall back to the session's
standing quote (never the time stop). Then the mark is raised for positions still held, from the fill price
only (the extended-hours bid included, never the stop-check bid), behind the guard (a guard-failing price
bumps `guard_skips`). The stop re-entry cooldown covers `stop_trailing`, not `time_stop` (operator N3).

**The state.** `paper_position_exit_state` (`quant_platform.db`), one row per `(strategy_id, symbol,
entry_ts)`: a reopened position starts fresh. A stock split moves the mark to the new share basis. The
cycle's `Exit-rule stops on (...)` line in `logs/investyo.log` gives the counts (seeded, marks raised,
guard skips, waits, the honest gaps) and what triggered; `Exit state written: {...}` the rows written.

```bash
sqlite3 ~/.stockpy_local/quant_platform.db \
  "SELECT symbol, entry_ts, high_water_price, guard_skips, time_stop_due_date, time_stop_wait_cycles
     FROM paper_position_exit_state WHERE strategy_id='main_pipeline' ORDER BY symbol"
```

**Fail closed.** An unreadable state means no trailing or time stops that cycle (logged at WARNING; the
signal exits and the ATR stop still run; a mark is never guessed). A position with no recorded entry time
(a legacy row) or an unknown NYSE calendar gets no time stop (counted, never a weekday count). The trailing
stop needs `PAPER_PIPELINE_ATR_STOP_MULTIPLE` > 0 (its distance; a WARNING says so otherwise). A failed
write leaves the marks where they were (the next level is looser, never tighter). A dry run, a synthetic or
abandoned cycle, or a call without the persist gate writes nothing.

**The first cycle after an adoption (operator N2).** The rule applies to every open main_pipeline position,
as measured. The trailing stop closes nothing on its first cycle (each mark starts at the entry price, so the
first trailing level is the fixed stop) and then ratchets. The time stop closes, on its first cycle, every
position already past its due date (at a usable price): **the ADOPT push alert lists them** (and any legacy
position it never stops).

**Adoption conditions** (§3.21 for the rest): `baseline_changed` when the live ATR multiple is no longer
the one in force at S5's activation (k_act), or when the other S5 key is on (B and C combined was not
tested); deferred (`other_study_unsettled`) while any other study is unsettled, since both keys are in every
study's control keys. S5's own control keys are the two exit-rule keys only (2026-11-30): the ATR multiple stays its
pause input and baseline check, so S5 never blocks S2's adoption. An S2 ADOPT that moves the multiple pauses S5
(`control_setting_changed`; the S2 adopted alert says so) and any S5 ADOPT is then refused `baseline_changed`;
S5 may read UNDERPOWERED or SHADOW_INVALID. A frozen S5 ADOPT can also expire (30 ET sessions) while it waits on
S4 or S6: the read expires with an alert and you apply it by hand. S5 itself pauses (`exit_rule_key_on:<KEY>`) while either key is on.

**Unguarded: a key set by hand while S4 or S6 collects (operator N1, 2026-11-29).** S4 and S6 are NOT paused
when a key is on. Their arm-A legs model only the signal exit and the fixed stop, so a hand-set trailing or
time stop makes live diverge from them and their shadow agreement can drift toward `SHADOW_INVALID`. Do not
set either key by hand while S4 or S6 is collecting; an S5 adoption itself waits for them.

**Undo.**

```bash
python scripts/rule_study_promotion.py --status            # find the applied row's id
python scripts/rule_study_promotion.py --rollback <id>     # restores the previous override (or removes it)
```

The closes these keys make are real main_pipeline paper trades: they count toward the feature-freeze trade
count and Kelly like any live exit. A rollback stops new ones; it does not undo closes already made.

### 3.32 Paper BUYs blocked with "have no live mark" (unpriced holdings, 2026-11-30)

**Symptom:** paper BUYs (main_pipeline, a sleeve or a lab arm) skipped as `risk_gate:max_position_size`,
`risk_gate:portfolio_heat` or `risk_gate:daily_loss_limit`, with a reason that starts
`open position(s) <SYMBOLS> have no live mark`; `investyo.log` has `paper marking: no live mark for N
position(s) [...]`. Background: `docs/known_issues/unpriced_marks_froze_paper_buys_2026_11.md`.

The paper store values a holding with no live quote at cost. The gate writes such holdings down to $0
(you will see `sized against $X priced equity ($Y unpriced: ... valued at $0)` on passing BUYs) and blocks
only when one of these holds; the reason says which:

| Reason contains | Meaning | What to do |
|---|---|---|
| `... unpriced = P% of $E equity > limit L%` | The ledger's unpriced holdings are more than `RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION` (default 0.5%) of its equity | Usually a quote outage (many names at once): wait for marks to return. If one illiquid name stays unpriced for a session, decide whether to close it. |
| `include a SHORT` | An unpriced position is short (no bounded worst case) | Find the short (often a forward-test SPY sleeve); its quote must return or it must be covered. |
| `cannot be measured` | A flagged row has a non-finite qty/price, or the account says "estimated" without a value | Inspect the paper ledger rows for those symbols. |
| `start-of-day equity unavailable` | No start-of-day value for this ET session (the first cycles of the day all had too much unpriced) | It is recorded on the first cycle within the limit; `OUTPUT_DIR/start_of_day_equity.json` (`_lab.json` for the lab) lists `unpriced_symbols` recorded with it. |

Sleeves and lab arms see the whole ledger's unpriced value, not just their own positions. The Robinhood
queue never reports unpriced marks and skips these checks. To change the limit, edit
`RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION` in the Settings editor ("Risk Gate"); keep it below
`DAILY_LOSS_LIMIT_PCT`, because the daily loss check counts the unpriced value as a loss.

### 3.33 FMP 429 / data-usage limit: what degrades, what still trades (2026-12-01)

**Symptom.** Paper orders rejected with `FMP quote failed: FMP returned HTTP 429 …` (or `… usage-limit
body …`, `… cooldown is open …`); `investyo.log` shows `FMP cooldown active`; the FMP dashboard shows the
data-usage limit reached. First seen 2026-11-30 ~12:27 ET
(`docs/known_issues/fmp_data_usage_limit_2026_11.md`).

**What still works while FMP is down (no action needed).**

- **Regular-hours paper fills** (main_pipeline and every sleeve, including sizing through
  `get_live_quote_price`) are priced at Yahoo's latest 1-minute trade when the FMP `/quote` call fails
  with an outage, under FMP's freshness rule (≤ `PAPER_FILL_MAX_QUOTE_AGE_SECONDS`, printed today since
  09:30 ET). Each such fill logs `FMP unavailable (<kind>) for SYM; pricing at Yahoo's last 1-minute trade …`
  and is tagged `quote_source: "yahoo_fmp_unavailable"` in `paper_orders.fill_context_json`. Switch:
  `PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED` (default on); cap: `PAPER_FILL_FMP_OUTAGE_YAHOO_MAX_FETCHES_PER_CYCLE`.
- **Marks, bars and fundamentals** fall back through `CompositeProvider` to yfinance/Yahoo
  (`FMP_FALLBACK_ENABLED`).

**What degrades.**

- **Extended-hours paper trading** (pre/post) stays FMP-only: those orders are rejected until FMP is back.
- **Refusals** log `Yahoo fallback refused (<code>, #n this process)`: `stale` (Yahoo bar older than the max
  age; symbols with ~15-min delayed Yahoo data always land here), `no_trade_today`, `cycle_cap`,
  `split_guard` (held symbol, split check not done today, price >30% from every entry: **review by
  hand**, the ex-date may need applying once FMP is back), `not_regular_session`, `tag_failed`.
- **Corporate actions** (`/splits`, `/dividends`) are not applied; the check retries every cycle and
  catches up when FMP answers.
- **News, earnings, FMP-only feeds** come back empty (signals degrade to neutral).
- **Robinhood / real money: no change.** The queue and live paths never use this fallback.

**What to do.**

1. Do not restart the daemon repeatedly (each restart refetches news/earnings). Keep
   `com.investyo.lab-scheduler` unloaded and run no bulk scripts (`lab_backtest`, `lab_sleeve_build
   --rehearse`, `refresh_validations`, history backfills, `repair_price_bars_adjustment`, `verify_fmp_*`).
2. Check how many fills went to Yahoo: grep `investyo.log` for `yahoo_fmp_unavailable` and
   `Yahoo fallback refused`; in the DB, `paper_orders.fill_context_json LIKE '%yahoo_fmp_unavailable%'`.
3. Review every `split_guard` refusal by hand.
4. When FMP answers again the cooldown closes by itself; a "limit reach" body no longer latches an
   endpoint dead, so no restart is needed to recover.
5. To turn the fallback off (reject as before): set `PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED=false`
   (web app Settings or `.env` + restart; a `.env` write must also clear any runtime-flags override).

### 3.34 FMP data budget: the ledger, the anchor, the boost and bulk jobs (2026-12-01, PR 2a)

`data/fmp_usage.py` meters every FMP response and admits bulk downloads against the plan's rolling 30-day
data limit (`docs/FMP_INTEGRATION.md` §13). Check it with `python -m data.fmp_usage` (`--json`) or the
`usage` line of `python -m observability.data_health`.

**Usage is an upper bound.** It is the last dashboard anchor plus this machine's ledger. The ledger cannot
see the FMP MCP connector, cloud sessions, other machines or the nightly network tests, so re-anchor from the
FMP dashboard **weekly** (an anchor older than 7 days alerts), after heavy agent use, and **on or before
12-31** (the ledger starts at this deploy, so it covers 31 days only from about early January; with no anchor
in force and a shorter ledger, bulk jobs are refused):

```bash
python -m data.fmp_usage anchor --mb <dashboard MB> --as-of <ISO time, e.g. 2026-12-08T09:00-05:00> --note "FMP dashboard"
```

**Plan limit and the boost (December must fit in 20 GB).** Leave `FMP_PLAN_30D_LIMIT_MB` at the base plan
(20000). A paid boost goes in `FMP_PLAN_BOOST_MB` / `FMP_PLAN_BOOST_UNTIL`; the limit drops back to the base
by itself at `until`, and while the boost is active admission also requires FMP's window **as it will stand
at `until`** to fit 0.9 x the base plan, so December's downloads still fit once January's limit is 20 GB.
Operator steps after PR 2a merges, in this order:

1. Set `FMP_PLAN_BOOST_MB=20000` and `FMP_PLAN_BOOST_UNTIL=2027-01-01T00:00-05:00` (the boost was bought the
   morning of 2026-12-01; the value is deliberately a few hours early). Both are typed-confirmation
   (`DANGEROUS_KEYS`) settings.
2. Record the anchor: `python -m data.fmp_usage anchor --mb 20720 --as-of 2026-12-01T10:15-05:00 --note "FMP dashboard"`.
3. Check `python -m data.fmp_usage`: base 20000, boost 20000 until 2027-01-01, days left, and what a new job
   may reserve now.

The boost bills monthly until cancelled. **If it renews**, move `FMP_PLAN_BOOST_UNTIL` forward by one month.
**If it is cancelled**, change nothing: the limit returns to the base on its own. A once-per-ET-day alert
fires when the boost ends within 3 days.

**Bulk jobs** (`scripts/lab_backtest.py`, `scripts/lab_sleeve_build.py` through it,
`scripts/refresh_validations.py`, the forecast backfill) run **20:00-04:00 ET on weekdays and any time on
weekends**. Daytime runs need `--force` (logged; the budget still applies). Each prints its reservation and
the remaining budget before it fetches. The whole symbol list must fit; otherwise nothing is fetched or
written and the CLI exits **75** (`EX_TEMPFAIL`: retry later, after 20:00 ET, after the bulk day rolls over at
noon ET, or after re-anchoring). Budgets: `FMP_BULK_DAILY_BUDGET_MB` (1500 per noon-to-noon ET day),
`FMP_BULK_WEEKLY_BUDGET_MB` (4000 per 7 days). The lab's full reload (~1.7 GB) exceeds the daily budget, so
**keep `com.investyo.lab-scheduler` unloaded until PR 2b's bar store is merged and seeded**. A large
"recheck everything" belongs in admitted jobs spread over several nights, never one run.

**What each refusal cause means** (`FMPRequestSkipped.cause`; none of them is an FMP outage, so nothing falls
back to Yahoo because of one):

| Cause | Meaning | What to do |
|---|---|---|
| `not_in_plan` | The endpoint is in the measured out-of-plan table (`batch-quote`, `income-statement-ttm`, `historical-chart/1min`, the S&P 500 constituent history). Zero network. | Nothing; callers use their fallback. |
| `not_admitted` | A request inside a bulk job after its reservation was used, or during a shared quota stop. | Rerun later; the job resumes from scratch until PR 2b. |
| `local_cap` | One process label pulled 500 MB of EOD bars outside a job today (ET). One ERROR + one alert per label per ET day; that label's bars then come from yfinance (served, not stored after PR 1b) until ET midnight. | Find the label in `python -m data.fmp_usage` and move the work into an admitted job. |

If the ledger is unreadable, the runaway cap **fails open** with one ERROR line (`FMP usage ledger
unreadable`) and bulk jobs are refused until it can be read. `FMP_USAGE_METER_ENABLED=false` turns the
ledger, admission and the cap off together (typed confirmation; jobs then run unmetered).

**Agents:** the FMP MCP connector is fine for quotes and small lookups, never for bar history.

**First week.** Compare `bytes` with `content_length` in `ledger.db` (`requests` table) to confirm which one
FMP counts, and compare the dashboard with `python -m data.fmp_usage` at each re-anchor (the anchor command
prints both deltas).

**Rollback.** Reverting PR 2a removes the meter, admission and the plan table; set
`FMP_USAGE_METER_ENABLED=false` first if only the budget rules must stop. `LOCAL_DATA_ROOT/fmp_usage/` can be
deleted afterwards (it holds only the ledger, anchors and job locks).

### 3.35 The FMP bar store: seeding, holds, refusals (`data/eod_bar_store.py`, PR 2b, 2026-12-01)

The lab, `refresh_validations`, the harness's SPY overlay and the forecast backfill read FMP daily bars from
`LOCAL_DATA_ROOT/fmp_eod_bars.db` (`docs/FMP_INTEGRATION.md` §14). Fetches happen only inside a job the
usage ledger admitted (PR 2a): 20:00-04:00 ET on weekdays and any time on weekends; a daytime manual run
needs `--force` (`lab_backtest`, `refresh_validations`, `python -m data.eod_bar_store seed/audit`), which
the ledger logs.

**Seeding (once, after the merge, no network).** Keep `com.investyo.lab-scheduler` unloaded until this is
done.
1. `python -m data.eod_bar_store import-pickle ~/.stockpy_local/lab_caches/scheduler/from2005_bars_2026-11-27.pkl
   [from2009_... from2004_... when present] --dry-run`, read the counts, then run it without `--dry-run`.
   Never import `rehearsal_cache`, `quarantine` or `lab_2005_bars.pkl` (refused anyway: its last bar is
   mid-session).
2. `python -m data.eod_bar_store status`.
3. After 20:00 ET: `python -m scripts.lab_sleeve_build --rehearse <last session>`. Expect the admission
   line, the history-floor extensions, top-ups and ex-dividend refetches; then check `python -m data.fmp_usage`.
4. Reload `com.investyo.lab-scheduler` (its 02:30 ET pass is inside bulk hours).

**Exit codes.** `75` = the job was refused before any request (bulk hours, budget, quota stop, no ledger):
nothing written, retried next pass. `1` = an incomplete manifest (an outage, a symbol not fetched,
`rescale_pending`, `vendor_truncated`): nothing built ("no targets built; retried next pass").

**One stuck symbol holds the lab for a night** by design (fail closed); pending symbols go first next
night. `status` lists every symbol whose status is not `ok`. `vendor_truncated` is sticky: it means FMP
now serves a symbol's history from a later date than the store holds (plan D4) and needs the operator's
decision, not a retry: `python -m data.eod_bar_store clear-truncated <SYMBOL> [--variant V]` keeps the
stored rows and resumes top-ups, or add the symbol to the lab exclusion list. A symbol FMP answers with no
bars at all (delisted) is NOT truncated: its stored rows are kept and it is complete.

**Today's bar.** A run after 16:30 ET on a session counts that session as final, but a symbol whose bar FMP
has not published yet is checked only through the previous session, so the manifest stays incomplete
and the next run fetches it (the scheduler's 02:30 ET pass reads the previous session and is unaffected).

**The sleeve builder.** `python -m scripts.lab_sleeve_build --run --force` / `--rehearse ... --force`
runs its bar job in daytime (logged). Any bar-store failure (an incomplete manifest, a busy store, no
calendar) is "no targets built; retried next pass".

**First-week mismatch review.** Read `python -m data.eod_bar_store status` daily for the first week: the
mismatch rate and patterns. The daily rate is raw: it includes `newest_only` mismatches that rule 1 upserts (a late
revision of the newest bar), which are expected and were ~99% of mismatches in the first week; each job logs
how many it upserted and the largest Close change among them. Mostly `every_bar`
(dividends, splits) is expected too; many `scattered`, or the store's alert (more than 20% of a job's
symbol-variants revised beyond the newest bar, i.e. full refetches), means FMP revises more than the newest
bar, and rule 1 needs review.

**Alert "Check prices: adjusted and as-traded disagree".** A stock's adjusted and as-traded closes moved very
differently on one day (`docs/FMP_INTEGRATION.md` §33). Nothing was changed or skipped. Expect one or two a year.
1. `python -m data.eod_bar_store jump-report` lists the open, liquid cases with both returns, newest first (`--all` for
   the rest). It first says how many symbols were checked and when, how many wait, and how many open cases have
   unmeasured liquidity. If it says "not checked yet", an empty list does not mean clean.
2. Compare with the company's news for that day. An ordinary as-traded move beside a huge adjusted one is a false
   jump in FMP's adjusted history. The reverse is usually a bad as-traded print.
3. Do not edit the stored prices, and do not skip the stock in a lab arm: that changes a pre-registered rule and
   needs a dated amendment. If the false jump matters to a read, note it in that study's file.
4. FMP often corrects its history. The next full refetch then marks the case resolved.

"price-jump check skipped" in the log means the check failed, not the job: bars and targets are unaffected. The check
stops at the first database error and is retried at the next update. An alert can repeat after a crash. A push that fails
(no network) is not sent again; the ERROR log line and `jump-report` still show it.

**Recheck everything.** Stage it as an admitted multi-night job (`python -m data.eod_bar_store audit`), never
a daytime `--force` loop: the daily and weekly bulk budgets bound it.

**Turning the store off.** `EOD_BAR_STORE_ENABLED=false` makes `refresh_validations` and the forecast
backfill a metered pass-through (each run refetches its whole window, nothing stored), the harness's SPY
overlay uses the provider path, and **the lab stops** (no read, no targets). A `.env` write must also clear
any runtime-flags override.

### 3.36 Discovery auto-watch: names added to and removed from `watchlist.txt` (2026-12-01)

`DiscoveryWatchlistStep` (near the end of each full daemon cycle) maintains the live checkout's
`watchlist.txt` from `OUTPUT_DIR/scan_candidates.json`
(`pilots/discovery_watchlist_sync.py`). A change applies from the next cycle's universe build.

| Rule | Detail |
|---|---|
| Add | Every candidate of each new scan file, any action, under `# added via discovery auto-watch on <date> UTC`. Rating-dropped names are not added. Files older than 4 days are ignored. A name you delete stays deleted until a newer scan returns it |
| SELL removal | `DISCOVERY_AUTO_WATCH_SELL_DAYS` (5) NYSE trading days in a row, on a cycle that reads the name SELL. BUY/HOLD resets; no-data readings and non-trading days change nothing, but the count starts again when the last counted day is more than 3 sessions back. Days keep counting while a name is held; once it is no longer held it leaves on the next SELL reading |
| Rating-dropped SELL removal | A name the rating auto-drop excluded gets no more readings, so one whose last reading was SELL is removed on the next trading day without waiting for the count (reason `rating_dropped_sell`) |
| After a removal | Either SELL removal: not re-added for 5 sessions unless a new scan says BUY |
| Limit | `DISCOVERY_AUTO_WATCH_MAX_ACTIVE` (250) names listed in the file and not rating-dropped. At the limit a new candidate only replaces an added name rated the same or worse (worst to best: SELL, unscored, HOLD, BUY), SELL longest first, oldest first. Only better names left: the candidate is skipped (not retried) and one alert a day is sent. A file already over the limit is trimmed in the same order |
| Never removed | Anything it did not add (including every line present before 2026-12-01's merge), names you claimed, held names (main and Agentic accounts), open paper positions (main, lab and sleeves ledgers), and anything while holdings are unknown |

- **Holdings unknown** (nothing is removed, and an import that needs room waits): the account
  snapshot failed or is stale, the Agentic holdings file is stale or corrupt, or a paper ledger
  cannot be resolved or read.
- **Rating drops unreadable:** SELL-count removals still run; nothing is imported or rotated out, no
  rating-dropped removal happens, and the scan is imported by a later cycle.
- **Raising the limit (250 → 400):** the operator chose to start at 250 (2026-12-01) because the
  data step may outgrow `DATA_FETCH_TASK_TIMEOUT_SECONDS` (180 s): it took 137 s at 235 symbols.
  The universe runs above the watchlist limit (held, discovery, paper and retained names), so check
  the `data` step in `OUTPUT_DIR/cycle_steps.json` and the log for fetch timeouts at the new size
  before raising it.
- **Keep a name for good:** list it again under your own comment line, move it out of the auto-watch
  block, tap Watch in the webapp, or ask the agentic-discovery skill to "track" it (both claim the
  name even when it is already listed).
- **Current state in the webapp:** the Agentic Trading screen's Discovery section says whether the
  auto-watch is on or off, whether `WATCHLIST` blocks its Watch button, and the live limits
  (`auto_watch` in `GET /agentic/discovery`).
- **What was removed and why:** `removed` in `OUTPUT_DIR/discovery_watchlist_state.json`.
- **Turn it off:** set `DISCOVERY_AUTO_WATCH_ENABLED` to false (webapp settings or runtime flags
  store). Names already added stay.
- **`unreadable state`** in the log: nothing is added or removed. Repair or delete the state file;
  deleting it makes every added name permanent, and re-imports the current scan.
- **`<state> manages <file>, not <other file>`** (`watchlist_path_mismatch`): the state records the
  watchlist it manages, so a run from another checkout does nothing. If the live checkout really
  moved, set `watchlist_path` in the state file to the new file's full path (symlinks resolved).
- **`<file> is missing while N names are managed`** (`watchlist_missing`): nothing is done. Restore
  the file. To start over, delete the state file (every added name that you restore is then permanent).
- **`WATCHLIST` env var set:** the universe is the union of the variable and the file
  (`data/portfolio_sync.py::load_env_watchlist`), so the step manages the file as usual. Names listed
  only in the variable do not count toward the limit, and one listed in both stays in the universe
  after the step removes its file line. The webapp's Watch button answers 409 while the variable is
  set (it still claims the name).
- **Locks:** writers take `watchlist.txt.lock` (and the state file's `.lock`) for up to 30 s. A hand
  edit or shell append takes no lock.

### 3.37 The paper-sleeves ledger switch (2026-12-07; `execution/sleeve_ledgers.py`, PR 2)

From the ET session of `PAPER_SLEEVES_LEDGER_SWITCH_DATE` (default **2026-12-07**) the
forward-test, module and rule-arm sleeves open new positions on the separate paper-sleeves ledger
(`~/.stockpy_local/paper_sleeves.db`, $1,000,000). Nothing is migrated:

| Family | At the switch | Afterwards |
|---|---|---|
| Forward tests (SPY) | Every SPY position on main closes (`close_reason` `ledger_switch`); the target reopens on the sleeves ledger once main reads flat for that sleeve. A capped close finishes first ("not flat yet"), the open follows next cycle. | Trade only the sleeves ledger. |
| Module sleeves | Nothing is forced. | Buys on the sleeves ledger; names already on main are sold there (leaver, max hold from the original entry), never re-bought on the sleeves ledger. |
| S3 rule arms | Nothing is forced. | Entries on the sleeves ledger, no 10% main-cash reserve (S3 amendment 9); legacy positions on main exit there on signal / ATR stop. |

Each family's `*_MAX_ACCOUNT_FRACTION` is then of the sleeves ledger's equity (legacy gross on main
counts in the gross). main_pipeline's book and the paper track record stay on main.

**Before the date:** merge, deploy, and restart the daemon (the date is read at start). A daemon
started on or after the date with no marker logs a WARNING (`... has passed but no switch marker is
recorded ...`): run one cycle.

**Switch-day checks** (after the first regular-hours cycle on the date):

```bash
python scripts/paper_sleeves_ledger.py --status
```

* `switch_marker` is set: `switched_at_utc` (the cycle's instant, the switch the M1 and S3
  amendments cite) and `recorded_at_utc` (when it was written); `entries_moved` true.
* The sleeves ledger shows forward-test SPY positions (the reopened targets) and, as the day goes,
  module and rule-arm entries; on main, forward-test SPY rows are gone (closed `ledger_switch`),
  module and rule-arm rows only shrink.
* The step reports (`ledger_mode` `routed`; each order carries `ledger`) and the capacity log
  (`rule_arm_sleeves/capacity_skips.jsonl`, rows carry `ledger`).
* In the PWA: Paper Broker → **Sleeves ledger** (`?view=sleeves`) shows the ledger's own equity,
  cash, positions, orders and closed trades and "Sleeve entries moved here at <switched_at_utc>".
  The Portfolio position list stays main-account only (its Buy/Sell trade main) and says how many
  sleeves-ledger positions it leaves out, or why the ledger is unavailable. Experiments has a
  **Sleeves** chip; sleeves still winding down on main read "Main + Sleeves". The same reads are
  `GET /pilots/paper-broker/{account,positions,orders,closed-trades}?ledger=sleeves` (unreadable:
  `error` on account, 503 on the lists).

**Unavailable sleeves ledger after the date** (disabled, missing, unreadable): `ledger_mode`
`entries_blocked` with the reason. No sleeve entry is placed anywhere (main refuses them), legacy
exits and reductions on main still run, the marker is not written. The pooled readers (M1 read, S3
report, paper outcomes, experiments, forward-test rows) report the data as unavailable rather than a
main-only count. Fix the ledger (`--status` says why) and the next cycle resumes.

**A daemon restart on the switch day** never trades twice: positions, traded-today and BUYs-today
are read from both ledgers, and the marker is insert-once.

**Rollback** before the date: set `PAPER_SLEEVES_LEDGER_SWITCH_DATE=` (empty) and restart. After
the marker is recorded the main account keeps refusing sleeve entries whatever the date: rolling
back then means reverting the PR and clearing the marker row by hand (`paper_ledger_switches` in
the main database), not a setting.

### 3.38 Meta-labeler retrain, EDGAR backfill and the PIT cleanup script (2026-11-30)

Run these three only on a checkout that has the 2026-11-30 sweep fixes
(`docs/known_issues/sweep_honesty_sizing_fixes_2026_11.md`):

- **`scripts/train_meta_labelers.py`.** Before the fix a live run silently swapped any symbol whose fetch
  failed (or had < 200 bars) for a synthetic random walk and still saved the model and its registry row,
  and its CPCV annualized the 21-day barrier outcomes as if daily (Sharpe/DSR overstated). A run now drops
  those symbols (the log names them) and declares the 21-day horizon. A `deployable` flag may flip at the
  next retrain; that is the honest number.
- **`scripts/cleanup_pit_fundamentals_noise.py` -- WARNING.** Before the fix the stored-date read had no
  lower bound on `report_date`, so `--apply` flagged and DELETED every genuine `source='edgar'` row older
  than `--since` (default 2015-01-01) for the tickers it was given -- e.g. JPM rows written by a
  `backfill_edgar_fundamentals.py` run with an earlier `--since`. It now only judges rows inside the
  `--since` window. **If a pre-fix `--apply` was ever run**, check the ticker's oldest EDGAR row and, if
  history before `--since` is missing, re-run the backfill for that ticker with the earlier `--since`:

  ```bash
  sqlite3 ~/.stockpy_local/quant_platform.db \
    "SELECT symbol, MIN(report_date), COUNT(*) FROM fundamentals_history WHERE source='edgar' AND symbol='JPM' GROUP BY symbol;"
  python scripts/backfill_edgar_fundamentals.py --tickers JPM --since 2009-01-01   # use the --since the original backfill used
  ```

  Then always dry-run the cleanup first (no `--apply`) and read the flagged list.
- **`scripts/backfill_edgar_fundamentals.py`.** Unchanged by this sweep, but run it before the cleanup
  above, never after a pre-fix cleanup without the check.

### 3.39 Options recorder and shadow book (study O1, 2026-12-22)

`OptionsShadowStep` saves one SPY option-chain snapshot per session and keeps a no-cash shadow book
(`docs/experiments/o1_options_shadow.md`). It places no order.

- **Progress:** `python scripts/options_shadow_status.py` (`--json`). It never shows P&L.
  The app shows the same counts: Strategies, Experiments, Scoreboard, row O1.
- **Off:** `OPTIONS_SHADOW_ENABLED=false`. Open shadow trades stay open until it is on again.
- **Data:** `LOCAL_DATA_ROOT/options_snapshots.db`. A missed session cannot be re-recorded.

| Symptom | Meaning |
|---|---|
| `recorder snapshot` missed | The reason is the last rejection of the day: `no_cycle_in_window` (no cycle between 10:00 ET and the close), a rate limit, a stale or implausible SPY quote, an unusable chain. Rejections are retried every cycle until the close. |
| `entry` or `exit` missed | `no_snapshot`; `not_decided_in_time` (restart or crash after the snapshot, more than 20 minutes before the next cycle); `no_short_rate` (FMP `/treasury-rates` unread for 7 days); `awaiting_settlement`. Never decided late. |
| `pending_reason=settlement_pending` | The expiry close was not available yet; every later cycle retries it and warns. |
| "Needs an operator decision" | Expired more than four days ago and still no close, most likely an unscheduled market closure. Retrying will not fix it: decide the settlement. |
| Trade `exited`, `pending_reason=dividends_unavailable`, `expected_dividend_not_listed` or `dividend_amount_missing` | The exit is saved and final, and the arm is free. Only its P&L waits, until FMP answers and lists the dividend with an amount. Checked every cycle. |
| `status=partial` snapshots | Some expiries that no arm needs did not come back. |

### 3.40 The agent paper test (study A1, from 2027-01-04)

Paper only. Each session the daemon writes a candidate list, a timer asks Claude (web search only) for
picks, and the next daemon cycle fills two paper arms on their own ledger. Study and limits:
`docs/experiments/a1_agent_picks.md`. Nothing trades before 2027-01-04.

**It needs** the daemon cycling during regular hours: one cycle to write the list, one after the answer
(before 15:45 ET, or 12:45 on a half day), and one from 15:45 ET on for the day's mark. With
`ORCHESTRATOR_INTERVAL_SECONDS=0` that means triggering those cycles by hand.

**Install, check, remove the timer** (weekdays every 15 minutes, 09:45 to 14:00; the Mac must be on US
Eastern time):

```bash
./scripts/install_agent_paper_timer.command              # install (re-run after the plist changes)
./scripts/install_agent_paper_timer.command --check      # status, changes nothing
./scripts/install_agent_paper_timer.command --uninstall
```

Install and `--check` read `claude --help` and list any flag the launcher passes that this `claude`
does not know. Install refuses then (update Claude Code); if the help can't be read they say "could not
check" and an unknown option would show as `cli_nonzero` in `attempt_<n>.json`.

Unloading or re-installing the timer, or logging out, while an answer is being fetched also stops
`claude`; that counts as one of the session's 18 launches, not as one of its 2 answers.

**First-install checks.** These were not tested on the Mac:

1. `--check` reports that `claude` supports every flag (it cannot show that each flag behaves as
   expected).
2. The CLI finds its keychain login when started by launchd with the launcher's short list of
   environment variables.
3. `launchctl load` accepts the job: `launchctl list | grep com.investyo.agent-paper`.
4. On the first session, `decision.json` appears within 15 minutes of `packet.json`.

**Check it:**

```bash
python -m execution.agent_paper status          # sessions, decisions, rejections, fills, costs, missed days
python -m execution.agent_paper_launch --check  # would the launcher run now, and if not, why
tail -50 output/agent_paper.out output/agent_paper.err   # timer log, in the main checkout
```

The app shows the same operating counts: Strategies, Experiments, Scoreboard, row A1.

`status` never shows an arm's value or P&L, and the API refuses `?ledger=agent`: both are withheld until
the study's read. Don't open the database or `marks.jsonl` to look.

| Symptom | Cause and fix |
|---|---|
| Push "Agent paper test: no decision today" | Two answers were rejected, all 18 launches were used, a valid answer could not be saved, or the last tick (14:00 ET, 11:00 on a half day) passed with no decision: the message says which, and for the last tick the reason (`packet_missing`, `packet_invalid`, an attempt's code, or `outside_window` when the Mac woke late). Sent once per session; not sent while the kill switch is on. Read the `OUTPUT_DIR/agent_paper/<date>/attempt_<n>.json` files (`code`, `raw_output`) if there is one. Neither arm enters that day; exits still run. A Mac that stays asleep or off past midnight sends nothing: see `status` missed days |
| Push "Agent paper test: decision not used", or `Sessions with a decision that was never used` in `status` | The agent answered, but no daemon cycle turned it into orders before 15:45 ET (12:45 on a half day). Neither arm entered. Check that the daemon was cycling that afternoon. The session does not count as valid |
| `cli_nonzero` or `cli_error`, with login or authentication text in `raw_output`, day after day | The Claude login expired. Run `claude` in Terminal on the Mac and log in again. The next session picks it up |
| `packet_missing` in the timer log | No daemon cycle ran in regular hours yet, or it had synthetic data |
| `entries blocked: the arms' cash does not add up` or `... could not be read` | The ledger's cash row disagrees with its trades, or the arm cash recorded at seeding is missing. Not caused by changing `PAPER_AGENT_ARM_CASH`: that only applies to a new ledger. No entries and no NAV in either arm until fixed; look for a store error in the daemon log |
| `entries held for both arms this cycle: no usable price for X` | One arm holds X and it has no live quote, or its splits were not checked today. Neither arm enters; retried every cycle. If it lasts, check X's quote and the corporate-actions line in the daemon log |
| `packet not written: no row has both a price and a score` | The cycle had no usable data. The next cycle tries again |
| `No NAV on <date>: ...` in `status` | That session does not count towards the 252. Later cycles that day retry it; after midnight nothing can fix it, and a mark with a NAV is never rewritten |
| `stop not checked: ... splits not checked today` | The FMP split check failed for that name; retried each cycle. Nothing sells it until then |
| `price not confirmed by a second quote` | X is quoted below half its entry. Nothing sells it, and neither arm enters or has a NAV, until a later cycle sees another such quote or a normal one. Waiting state: `OUTPUT_DIR/agent_paper/unconfirmed_prices.json` |
| `sell X: deferred: splits not checked today`, or `expired: ...` | Same cause: a sale at a possibly post-split price is held back in both arms. It goes out once the check succeeds. An agent's sell expires at the end of its session. Check the corporate-actions line in the daemon log |

**Stop it:**

- *No new entries, exits still run (the usual way):* uninstall the timer.
- *Everything:* `AGENT_PAPER_ENABLED=False`. This opens no ledger, so **exits and marks stop too** and
  positions are held as they are.
- The global kill switch blocks every order in both arms, exits included.

Files are in `OUTPUT_DIR/agent_paper/<date>/`: `packet.json`, `decision.json`, `plan.json`,
`fills.json`, `attempt_*`. Never edit or delete them during a session: they are what makes a restart safe.

### 3.41 The F4 forecast-skill replay (study F4, read 2027-01-22)

Run by hand on the Mac. It asks whether any live price forecaster beats "the price stays flat" at 30 trading
days: `docs/experiments/f4_point_skill.md`. Nothing is traded, and no forecast, gate or setting changes.

**Nobody may look at how the forecasts did before the read.** Do not score the saved forecasts in any way,
and do not compare them with later prices.

**Run it in this order**, from the repo root:

```bash
# 1. Counts only: names and origin days per year. No model is fitted.
.venv/bin/python -m scripts.lab_point_skill_replay --coverage-only
# 2. The forecasts. Repeat until it exits 0.
OMP_NUM_THREADS=1 nice -n 19 .venv/bin/python -m scripts.lab_point_skill_replay --forecasts --max-minutes 240
# 3. Once, after the forecasts are done. About 20 minutes.
OMP_NUM_THREADS=1 nice -n 19 .venv/bin/python -m scripts.lab_point_skill_replay --size-check
# 4. Once, on or after 2027-01-22.
OMP_NUM_THREADS=1 nice -n 19 .venv/bin/python -m scripts.lab_point_skill_replay --read
```

- The first `--forecasts` run pins the bars, dividends and candidate list. It needs data through 2026-12-31,
  so not before 2027-01-01.
- Bars or dividends not yet on disk need FMP bulk hours (20:00-04:00 ET on weekdays, any time on weekends).
  There is no `--force` here.
- The forecasts take about 9 hours on one core (about 220 ms per name and day). Run them after the nightly
  tests (they start at 20:30) and check free memory first. It is safe to stop and repeat: saved names are skipped.
- Once the size check is written, no more forecasts are added.
- A name that fails twice is left out and listed in `f4_failed.json`. More than 2% of such names is a broken run (exit 1).
  After fixing the cause (memory, disk, Stan), `--forecasts --retry-failed` tries them again. Do that before the size check.
- Each finished run prints how often each model gave no output. Look at it before the size check: those days count as
  "the price stays flat". On made-up prices it was 0 of 960.

| Exit | Meaning | What to do |
|---|---|---|
| 0 | Done. Also when a passed size check or the read is already written (it is not run again) | Go to the next step |
| 1 | Failed or refused: the message says why. Includes a size check that did not pass and another F4 run going | Read the message. A failed size check needs a dated amendment to the study file before any read |
| 2 | Locked: `--read` before 2027-01-22, with no passed size check, or with forecasts or scoring code other than the ones it checked. A mistyped option also exits 2 | Wait, run the missing step, or restore the code of the commit the message names |
| 3 | Unfinished: the time limit, a name that failed once (it gets a second try), or `--size-check` while names are still to do | Run `--forecasts` again |
| 75 | The FMP bar or dividend job was refused. Nothing was pinned | Run again in bulk hours, or when the budget allows |

If dividends keep failing for some names, `--forecasts --release-failed SYM1,SYM2` leaves them out and records it.

**"The forecasting code or a library changed".** The pinned run remembers the forecasting functions, the
registered constants and the numpy, pandas, scipy, statsmodels, prophet and cmdstanpy versions. Old and new forecasts must
not be mixed. Restore the version the message names, or move `OUTPUT_DIR/lab_point_skill/` away and start
again. Do not upgrade those libraries while the study is running.

**Files.** Inputs, forecasts and the size check are in `OUTPUT_DIR/lab_point_skill/`. The result is written
once to `OUTPUT_DIR/lab_studies/f4_point_skill_replay.json`. Add it to the study file as a dated note.

**Live sign check, whatever the verdict.** Once 120 origin days made since 2026-12-21 have a 30-day outcome in
the live ledger (about July or August 2027), compare the sign of each model's live gain with the replay's.
A flip is a reason to look for a bug, not a new verdict. No script does this.

### 3.42 Model champion/challenger check (2026-12-29; `ml/model_promotion.py`)

A retrain of the LGBM ranker or a meta-labeler (`scripts/train_lgbm.py`, `scripts/train_meta_labelers.py`,
and the monthly `scripts/retrain_models.py`) now goes live only when it is not clearly worse than the model
its registry row describes. On by default (`ML_CHAMPION_CHALLENGER_ENABLED`).

- **What "worse" means.** A model that passes the deployability gate (DSR > 0.95, PBO < 0.50) beats one that
  does not. When both pass, or both fail, the current model stays only if the new one's CPCV DSR is lower by
  more than `ML_PROMOTION_DSR_TOLERANCE` (0.05) or its PBO is higher by more than `ML_PROMOTION_PBO_TOLERANCE`
  (0.10). A new model whose CPCV could not run never replaces a measured one. With no current model (no
  `artifact_file`, its pickle missing, or no measured metrics), the new one goes live as before.
- **Where a losing model goes.** `{LOCAL_DATA_ROOT}/ml_models/challengers/<same file name>`. The live loaders
  never read that folder, and the registry row is left unchanged, so its metrics still describe the live
  pickle.
- **The log.** One JSON line per decision in `{LOCAL_DATA_ROOT}/ml_models/promotion_log.jsonl`: model key,
  promote or keep, reason, both models' file, DSR, PBO and deployable, and where the new pickle was saved.
  `tail -n 5 ~/.stockpy_local/ml_models/promotion_log.jsonl`. The retrain summary also prints "new model
  promoted" or "kept the current model" per model.
- **Putting a losing model live anyway.** Rerun its trainer with `--force-promote`
  (`python scripts/train_lgbm.py --force-promote`, `python scripts/train_meta_labelers.py --signal <id>
  --force-promote`). Copying a pickle out of `challengers/` by hand is not enough: the registry row would
  still describe the old artifact, and `ml/meta_bootstrap.py` treats a mismatch as not deployable.
- **Staleness.** A kept model's `trained_date` does not move, so the model screen keeps flagging it as due for
  retraining. That is true: the live model is the old one.
- **Limit.** Both scores are honest out-of-sample CPCV estimates, but over different training windows. It is
  not a head-to-head on the same dates; that needs a frozen holdout the trainers do not have yet.

## 4. Contacts

| Role | Contact | Notes |
|------|---------|-------|
| FRED API issues | https://fred.stlouisfed.org/docs/api/ | Key rotation, rate limits |
| FMP status | https://site.financialmodelingprep.com | Quote/data outages (paper ledger fills depend on FMP quotes) |

---

## 5. Regular Maintenance

| Frequency | Task |
|-----------|------|
| Daily | Review HTML report Δ band; check web app Mission Control heartbeat and regime telemetry. Validation-report staleness/deployability is now checked automatically (see §3.4 and §5.4) — no manual glance needed unless it alerts. |
| Weekly | Glance at Conviction Calibration MAE; review any Dead-Letter Queue entries |
| Monthly | Rotate API keys (FRED, Robinhood). Validation harness re-run is now automatic (§5.4) — spot-check the webapp Strategy Health screen rather than re-running it by hand. |
| Quarterly | Full review of `MAX_POSITION_WEIGHT`, `KELLY_FRACTION`, `KELLY_CAP`; check calibration curve for systematic bias |
| Annually | Full stress-test re-run for options-selling strategies; re-review `ADVISORY_ONLY` status if broker execution is intended |

### 5.1 Unattended scheduled jobs (macOS launchd)

The daily advisory run is the always-on daemon now (§0.1, `com.investyo.stack`; it cycles on
`ORCHESTRATOR_INTERVAL_SECONDS` inside the 04:00–20:00 ET weekday window). **Live cadence
(operator, 2026-11-30): hourly (`ORCHESTRATOR_INTERVAL_SECONDS=3600`) inside that window only.**
The live `.env` had `ORCHESTRATOR_EXTENDED_HOURS_ONLY=false`, so the timer had been running 24/7,
including nights and weekends. On 2026-11-30 the gate was turned back on as a runtime-flags store
override (`ORCHESTRATOR_EXTENDED_HOURS_ONLY=true`, which beats `.env` and is picked up by the
daemon's flags refresh without a restart), and the `.env` line was set to `true` the same day
through `shared/env_io.write_setting`, so the two agree.
What the window means:
- 16 automatic cycles a weekday (04:00 … 19:00 ET starts). They cover the pre-market,
  regular and after-hours paper sessions.
- No automatic cycles overnight, on weekends or after 20:00. That keeps the 20:30 nightly test
  run and the 02:30 lab scheduler (both separate launchd jobs) off a busy Mac.
- Market holidays are not in the gate's calendar. Cycles still run on those days, but the paper
  broker is holiday-aware and places nothing.
- Lab and module sleeves trade once per session whatever the cadence; only the main pipeline
  and the rule shadow ledger act every cycle.
- Hourly rather than 30-minute: a cycle takes about 4–8 minutes, so 30 minutes would also fit.
  It would double FMP calls, forecast-ledger rows and churn chances, with no measured benefit.
- Manual `POST /run` is never gated.
A daemon restart does
not reset the countdown: the first interval cycle after a start is due one interval after the last
cycle's start in `OUTPUT_DIR/progress.json` (a cycle killed mid-run counts), and no sooner than 60 s
after the start; with no readable `progress.json` it is a full interval after the start (2026-11-21,
`docs/known_issues/daemon_timer_reset_on_restart_2026_11.md`). Need a cycle now? `POST /run`. The old
`com.investyo.daily-advisory` job (`.venv/bin/python3 main.py` at 08:45 weekdays) was unloaded at the
2026-10-12 cutover; since step 5.5 its plist lives in `legacy/scripts/` and `main.py` in `legacy/`
(restore both by reverting the 5.5 PR, §3.15).

The rule-evidence timer `com.investyo.daily-rule-evidence` (weekdays 18:15 ET, installed by hand per
its plist header) runs five steps in order: the entry-decision outcome fill, the rule-study report
(freezes reads), the paper-only promotion (§3.21), the rule-study queue (§3.27) and M1's read (§3.26,
report only). The installed copy
does not follow a `git pull`: when the plist changes, copy it into `~/Library/LaunchAgents/` again and
`launchctl unload` / `launchctl load` it.

`scripts/install_schedule.command` installs the remaining OS timers: `com.investyo.monthly-retrain`
(1st of the month, 04:00) and `com.investyo.weekly-edgar` (Sundays, 02:00). It no longer
installs `daily-advisory` (the `--with-daily-advisory` option was removed in step 5.5). These are OS timers invoking scripts, not an agent loop.

```bash
chmod +x scripts/install_schedule.command   # one-time
./scripts/install_schedule.command          # or double-click it in Finder
launchctl list | grep com.investyo          # expect stack, monthly-retrain, weekly-edgar
python scripts/track_record_status.py       # gate progress + calibration depth + staleness
```

**Uninstall a job:** `launchctl unload ~/Library/LaunchAgents/<label>.plist && rm ~/Library/LaunchAgents/<label>.plist`.

> **Timezone note:** launchd's `StartCalendarInterval` fires in the machine's local timezone. Keep
> the Mac on America/New_York and awake on weekday mornings: the daemon stops while it sleeps.

#### 5.1a Daily Robinhood login from the daemon (step 5.3 cutover)

Since the 2026-10-12 cutover the daemon's scheduled login is what triggers
the day's Robinhood device-approval push (it used to be the 08:45 launchd
`main.py` run, now archived). If you ever roll back (§3.15) or rebuild the
config, keep it on, or no morning prompt will arrive:

```bash
# .env (or Settings → Feature Flags; ENABLED needs typed confirmation)
ROBINHOOD_SCHEDULED_LOGIN_ENABLED=true
ROBINHOOD_SCHEDULED_LOGIN_TIME_ET=08:40   # HH:MM, US/Eastern, weekdays only
ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET=18:00 # no login is STARTED at/after this (default)
```

Then restart the daemon (required if `ORCHESTRATOR_INTERVAL_SECONDS=0`;
harmless otherwise).

- **What happens:** at/after 08:40 ET each weekday the daemon starts one
  non-blocking `refresh` login. Approve the push in the Robinhood app within
  `RH_LOGIN_DEADLINE_SECONDS` (180 s). No holiday calendar: it prompts on
  market holidays too.
- **When it skips (and does not retry that day):** the cached account
  snapshot is already newer than today's 08:40 (for example you pressed
  Refresh at 08:41), `RH_USERNAME`/`RH_PASSWORD` are missing, or a Connect
  login is in flight.
- **Once per day, restart-safe:** the attempted date is stored in
  `~/.stockpy_local/output/robinhood_scheduled_login_state.json` (`last_attempted_et_date`,
  `last_outcome`, `job_id`, `last_error_code`). Restarting the daemon the same
  day does not prompt again. A daemon started after 08:40 (and before the
  cut-off) on a weekday that has not been attempted yet prompts immediately.
- **Evening cut-off (18:00 ET by default):** the daemon only STARTS the
  scheduled login between 08:40 and `ROBINHOOD_SCHEDULED_LOGIN_CUTOFF_ET`.
  A daemon (re)started at, say, 19:00 does nothing that evening, does not
  mark the day attempted, and prompts at 08:40 the next weekday. A cut-off
  at or before the start time (or an invalid value) disables the scheduled
  login with a warning.
- **If you missed the push** (`last_outcome` = `timeout`): press Refresh on
  the webapp's brokerage card. Only one login can run at a time. A Refresh
  while the scheduled login is still waiting joins it (same job) instead of
  sending a second push; a Connect while any login runs returns 409.
- **One login across ALL processes:** the process that starts a login holds
  an OS lock on `~/.stockpy_local/output/robinhood_login.lock` until the
  login finishes. Any other process (the daemon, the standalone Data/Metrics
  APIs, the MCP server) that tries to start one meanwhile is
  refused: the webapp gets a 409 naming the other process, and a background
  auto-refresh just uses the cached snapshot. To see who holds it, read
  `~/.stockpy_local/output/robinhood_login_owner.json` (pid, job_id, mode,
  started_at). The lock is released automatically if that process exits or
  is killed, so there is nothing to clean up by hand.
- **Invalid time or cut-off** (e.g. `8:40pm`): the scheduled login is
  disabled and the daemon logs a warning.
- **Turn off:** `ROBINHOOD_SCHEDULED_LOGIN_ENABLED=false`.

**The pipeline cycle never logs in (since 2026-12-21, later the same day).** The daemon's data
step reads the account snapshot from the cache only (`allow_live_fetch=False`), whatever
`ROBINHOOD_AUTO_REFRESH_ENABLED` says. A stale snapshot is used with its true age. Fresh holdings
come from the scheduled login and Settings → Brokers → Refresh. The limits below now apply only to
the remaining non-forced callers outside the cycle (for example `python -m engine.llm_commentary`
or `GET /data/account`).

**Unattended logins with `ROBINHOOD_AUTO_REFRESH_ENABLED` on (limits since 2026-12-21).** With
auto-refresh on, a non-forced caller that finds the account snapshot older than 20 h may start a
login itself. That only happens:
- on an NYSE trading day;
- not before the scheduled login time while the scheduled login is on;
- at most once per US/Eastern day if nobody approves it.

After one unanswered prompt, the rest of the day uses the cached snapshot, and the log says why
("auto-refresh login held: ..."). Settings → Brokers → Refresh, and the scheduled login itself,
are never limited, and any successful login re-enables auto-refresh for the day. To re-enable it
by hand, delete `<OUTPUT_DIR>/robinhood_auto_refresh_state.json`. Before this change, a weekend
left the snapshot stale, and every pre-market cycle (04:14, 05:14, ...) sent an approval prompt and
waited 180 s (`docs/known_issues/robinhood_auto_refresh_prompts_2026_12.md`).

#### 5.1c Paper lab read scheduler (optional timer)

`scripts/com.investyo.lab-scheduler.plist` runs `scripts/lab_scheduler.py` Tuesday to Saturday
at 02:30 local time: after the nightly local CI, never on Sunday (the 02:00 `weekly-edgar` job
shares the SEC throttle), and before the daemon's 04:00 window. What a pass does and what to do
about its pushes: §3.25. Install it from the checkout that tracks `main`:

```bash
cp scripts/com.investyo.lab-scheduler.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.investyo.lab-scheduler.plist
```

#### 5.1d L10 insider coverage pass (manual; finished 2026-12-02, do not re-run)

**Status: finished.** The pass ran twice under the study's notes and the second run is final: STOP (23 usable
years, but a net-buying median of 23 per quarter, under 25), so L10's kill rule applies and insider data is out of
consideration until 2027-12-02. Record of both runs: `docs/experiments/l10_insider.md` (dated notes of 2026-12-01
and 2026-12-02). The final export is `insider_stats_export_2026-12-02.csv` (SHA-256
`1ec7841a1c8f9aff36587377a6ad40f00ec6719cfac1618fecd75a1a465c105d`), and the one-time gap fill's script and
results are beside it in `~/.stockpy_local/lab_caches/l10/`. The section below is kept as the record of how it ran.

L10 (`docs/experiments/l10_insider.md`) has no scheduler entry and no read: only its coverage-only pass
exists, run by hand on the Mac after the PR merges. It reads the frozen `insider_stats` CSV export (never
the live table), refuses a file whose SHA-256 differs from `--insider-export-sha256`, computes no return,
and prints the by-year coverage, flags, drops, fetch dates, quarter omission and the STOP verdict. Its bars
come from the bar store, so it is a bulk job: run it after 20:00 ET (or pass `--force`, logged), with the
daemon idle. Drop `--json` for the text tables; paste them into a dated note in the study file before any
return is computed.

```bash
cd /Users/kevinlee/Stockpy-live && python3 scripts/lab_backtest.py --study l10 --coverage-only \
  --end 2026-11-30 \
  --insider-export ~/.stockpy_local/lab_caches/l10/insider_stats_export_2026-12-02.csv \
  --insider-export-sha256 1ec7841a1c8f9aff36587377a6ad40f00ec6719cfac1618fecd75a1a465c105d \
  > ~/.stockpy_local/lab_caches/l10/coverage_2026-12-02_gapfill_end1130.txt
```

#### 5.1b Nightly local CI (optional timer)

`scripts/com.investyo.nightly-local-ci.plist` runs `scripts/nightly_local_ci.sh` every day at
20:30 local time (22:30 until 2026-11-26), which runs `make local-ci ARGS="--profile nightly"`: `pip-audit`, the full pytest
suite with no marker filter (network and slow tests included) and the coverage floor over that run, the local replacement for the retired
`nightly.yml`. There is no GitHub Actions in this repo, so this timer is the only scheduled CI. It
tests the checkout it is installed from exactly as it is (no fetch, pull or checkout, unless
a second Mac turns its update step on: see "On a second Mac" below), so install it from the checkout that tracks `main`. 20:30 is after the close and after the daemon's 04:00–20:00 ET
window. The pytest step has a 5 h budget (3 h until 2026-11-26, 4 h until coverage was added on 2026-12-26). With the full 30-minute memory-precheck wait it ends by 02:00, before the Sunday `weekly-edgar` job and the daemon's 04:00 window. A schedule change only takes effect once the plist is reinstalled (the `sed ... | launchctl` steps above). A step that times out is sent SIGINT first and given 45 s, so pytest prints the failures it has so far (its short test summary) before the step is killed.
Since 2026-11-25 this run is part of the pre-merge gate (CLAUDE.md, "Verification is mandatory"):
PRs merge on targeted tests plus `--profile quick`, and this nightly run is where the full suite
catches what those miss, so it must be installed on the Mac that tracks `main`, and a red run is
fixed before more runtime PRs merge.
Since 2026-12-26 `--profile quick` also runs the tree-wide guard tests (step `repo-guards`: the tests
marked `repo_guard`, two workers, no suite lock, about 2 minutes on a 4-core cloud session). No changed
module maps to such a test, so a runtime PR could merge with one red, as happened that day. A new guard
gets `@pytest.mark.repo_guard` and its file goes in `REPO_GUARD_TESTS` in `scripts/local_ci.py`;
`tests/test_local_ci.py` fails when the two disagree.
Like every `local_ci.py` run, its pytest suite takes the machine-wide suite lock
(`<LOCAL_DATA_ROOT>/locks/local_ci_suite.lock`), so if a PR gate is still running at 20:30 the
nightly run waits for it instead of running a second suite beside it.

**Coverage floor and `pip-audit` (since 2026-12-26).** Until then the nightly profile ran plain
`pytest` only, so neither check ran unless someone did a full `make local-ci`.

- `nightly-coverage` checks `fail_under` (`.coveragerc`) over the whole nightly run, network and
  slow tests included, so it is a little more forgiving than the offline-only `coverage` step of a
  full run. It is judged whenever pytest finished (all passed, or some failed), and skipped with
  the reason when pytest timed out or broke off. A test that hits its per-test timeout takes its
  worker's coverage data with it, so a floor failure on such a night is worth re-checking.
- `pip-audit` needs `uvx` and the network. uv's own installer puts `uvx` in `~/.local/bin`, which
  the plist's `PATH` does not have, so the wrapper appends it; no plist reinstall is needed.
- Timing: coverage made the suite about 1.65x slower on a 4-core Linux box. It has not been timed
  on the Mac, where the 1-worker run without it took 2 h 46 min on 2026-12-25. If `nightly` reads
  TIMEOUT, that budget is the thing to revisit.

The log's short test summary lists every skipped test with its reason (`SKIPPED [n] file:line:
reason`, from `-rfEs`), next to the `FAILED` and `ERROR` lines. A test that skips because an
upstream source was short (for example "Yahoo returned 2 of 9 tickers") shows up there.

**`pip-audit` findings with no fix (2026-12-24).** A flaw with no released fix would keep this run
red and hide the next one, so `scripts/pip_audit_gate.py` lets a finding through while all of these
hold: it is in that file's `EXCEPTIONS` for the package (by ID or alias), `pip-audit` reports no fixed
version, and its `review_by` date has not passed. Allowed findings are printed on every run; anything
else fails, including unreadable output or a report that audited nothing.

- **Red with "fix released":** upgrade the package and delete the entry.
- **Red with "exception expired":** check that there is still no fix and the reason still holds, then
  renew the date or remove the entry.
- **Adding or renewing an entry needs the operator's approval.** Give the ID, the package, why the
  flaw is not reachable here, and a `review_by` about 30 days out.
- **Check it alone:** `make local-ci ARGS="--only pip-audit"`. The quick profile does not run it.

**Memory guard (2026-11-25).** The Mac mini has 16 GB, and on 2026-11-25 the Claude app crashed
out of RAM while test suites, webapp builds, the daemon and several agent sessions ran at once
(`docs/known_issues/mac_mini_ram_exhaustion_2026_11.md`). So the nightly run:

- runs at most **2 xdist workers** (`NIGHTLY_CI_MAX_WORKERS`), and `--workers auto` everywhere now
  keeps 3 GiB free for the rest of the machine before sizing workers;
- **starts only when the Mac has room** (`--precheck-gib`): at least 5 GiB available
  (`NIGHTLY_CI_MIN_FREE_GIB`), macOS memory pressure "normal", and no other test suite, vitest or
  webapp build running (an agent's bare `pytest -n 3` counts, even though it skips the suite lock).
  It looks again every minute for up to 30 minutes (`NIGHTLY_CI_PRECHECK_WAIT_SECONDS`). If the Mac
  never frees up, nothing runs and `last_status` reads `exit=deferred`; that is not a red run, but
  a few deferred nights in a row mean the full suite is not being checked, so free the Mac up;
- **stops itself** if free memory stays under 1 GiB or pressure turns "critical" mid-run (every
  `local_ci.py` run does this, `--abort-below-gib`): the suite is killed and reported ERROR
  "aborted to protect the machine". A red CI run is cheap; a Mac that starts killing apps is not.

**See it in the PWA (2026-11-30).** The Testing health strip (Experiments tab; Today's "Testing
health" card; `GET /system/testing-health`) reads `last_status`: green for `exit=0`, red with the
failing steps (from the run log's `local_ci.py` summary) for any other code, and amber "Deferred
(nothing ran)" for `exit=deferred`: a deferred night is never shown green. A green run older than
36 h turns amber (is the timer still loaded?), a missing or malformed `last_status` is a grey "?",
and a run still going shows "A run is in progress". The settings-artifacts result is read from
`settings_artifacts_status`. Until 2026-11-30 a deferred night was recorded as `exit=2`: `make`
reports a recipe's exit 75 as its own exit 2, so the wrapper never saw 75 (sweep finding sw140).
The wrapper now reads local_ci.py's `== deferred, nothing ran:` line from the run log and records
`exit=deferred`. Older `exit=2` nights whose log has that line were deferrals, not red runs.

**Phone push (since 2026-12-20).** At the end of every run the wrapper calls
`scripts/nightly_ci_notify.py`, which reads that run's log and sends one ntfy push through
`alerting.notify` (`ALERT_NTFY_TOPIC`). A green run is low priority, with the head commit and the
pass count. A red run is high priority, naming the failing local_ci steps and up to 5 failing tests
(`FAILED ...` lines), with "+N more" after that. A deferred run is default priority, with the
precheck's reason. The push never changes the exit code. A failed push is logged at the end of the
run log and otherwise ignored. `NIGHTLY_CI_NOTIFY=0` in the plist's `EnvironmentVariables` turns it
off, and with no topic configured nothing is sent. It needs no reinstall: the plist runs the
wrapper from the checkout, so a pull is enough.

**A run that never finishes is pushed too (since 2026-12-20, batch review 31 br004).** A stop
signal (SIGTERM from a launchd stop or a shutdown, SIGINT, SIGHUP) is trapped: the wrapper stops
the suite and everything under it, writes the end line and `last_status` as `exit=143` (130, 129),
and sends a high-priority "KILLED (did not finish)" push naming anything that failed before the
stop. SIGKILL, a crash or a restart cannot be trapped, so each run writes
`logs/nightly_ci/running` ("<stamp> pid=<pid> log=<path>") at the start and removes it at the end.
The next run that finds it with no live `nightly_local_ci.sh` behind that pid appends an
`exit=unfinished` end line to the old log, records `<its stamp> exit=unfinished log=<its log>` in
`last_status` (the Testing health strip shows that as a failed night, the reason saying unfinished;
no exit code is invented), and sends "UNFINISHED (previous run)" (batch review 32 br007). The new run's
own result replaces that line when it ends. While a run records its result and removes its marker it
ignores stop signals, so a late SIGTERM can no longer relabel a finished run as killed (br009). A red
push's pytest counts line is the one printed under the failing step, labelled with it (br005).

To change a threshold, add it to the installed plist's `EnvironmentVariables` (e.g.
`NIGHTLY_CI_MAX_WORKERS`) and `launchctl unload` / `load` it again.

Check the Mac's memory by hand (cheap, read-only): `memory_pressure | tail -1` (free percentage),
`sysctl kern.memorystatus_vm_pressure_level` (1 normal, 2 warn, 4 critical) and
`sysctl vm.swapusage`. The daemon logs its own RSS after every cycle (`Daemon memory (after run …)`)
and alerts above `DAEMON_MEMORY_WARN_RSS_GB`. The `Memory by app (after run …)` line under it names the
apps holding the most memory: read it first when every phase of a cycle was slow at once.

`install_schedule.command` does **not** install it. Install it by hand, from the repo root:

```bash
sed "s|__STOCKPY_REPO__|$PWD|g" scripts/com.investyo.nightly-local-ci.plist > ~/Library/LaunchAgents/com.investyo.nightly-local-ci.plist
launchctl load ~/Library/LaunchAgents/com.investyo.nightly-local-ci.plist
launchctl list | grep com.investyo.nightly-local-ci     # expect a line (no PID between runs)
```

The plist's only path is the placeholder `__STOCKPY_REPO__` (no user home is hard-coded; launchd
does not expand `~`), and the `sed` swaps in the real checkout. A plain `cp` installs a job that
cannot start. Run it once now without waiting for 22:30:
`launchctl start com.investyo.nightly-local-ci`.

**Logs** are written under `settings.LOCAL_DATA_ROOT` (default `~/.stockpy_local`), never inside
the repo: `<LOCAL_DATA_ROOT>/logs/nightly_ci/latest.log` (newest run, the `local_ci.py` summary
table is at the end), one `nightly_ci_<stamp>.log` per run (kept 30 days) and `last_status`
(`<stamp> exit=<rc> log=<path>`; `exit=0` means every step passed). The nightly suite hits live
upstreams, so a red run can be upstream flake: read the failing test before acting on it.

**Settings artifacts.** Before the suite, the job refreshes the three generated settings
artifacts on main (`docs/settings_field_census.json`/`.md`, `docs/settings_liveness.json`) with
`scripts/regenerate_settings_artifacts.py --push`. Pull requests no longer regenerate them
(`docs/known_issues/generated_settings_artifacts_pr_conflicts_2026_11.md`). It works in a throwaway
`git worktree` of a fresh `origin/main`, never in your checkout, and does nothing when the
freshness tests already pass (a changed `meta.git_commit` alone is not stale). Otherwise it
regenerates, refuses to commit if any other file changed, re-runs the freshness tests, commits
only those three files and pushes to `main` without forcing; a push that lost a race is retried
once from a fresh fetch. Its result is `<LOCAL_DATA_ROOT>/logs/nightly_ci/settings_artifacts_status`
(`exit=0` fresh or pushed, `1` a step failed, `3` another file changed, `4` the push was rejected,
for example by a branch rule), and it never changes the suite's exit code. Turn it off with
`NIGHTLY_REGEN_SETTINGS_ARTIFACTS=0` in the plist's `EnvironmentVariables`. Try it by hand as a
dry run (no push): `.venv/bin/python scripts/regenerate_settings_artifacts.py`. To check a tree's
artifacts yourself: `STOCKPY_CHECK_GENERATED_ARTIFACTS=1 pytest tests/test_measure_settings_census.py
tests/test_settings_liveness.py`.

**On a second Mac (since 2026-12-28).** The 16 GB Mac mini often has too little free memory to start
the run (`exit=deferred`), so another Mac can do it. That Mac only runs the tests: never start the
daemon or any other `com.investyo.*` timer there, because a second daemon would write a second
Robinhood queue and share the same FMP limit. Two settings in its *installed* plist make it work;
the mini needs neither, and its own behaviour is unchanged.

| Setting | What it does |
|---|---|
| `NIGHTLY_CI_UPDATE=1` | Before the suite, `scripts/nightly_ci_update.py` fast-forwards the checkout to `origin/main` and installs `requirements.txt` when it changed. The mini gets new code from deploys; without this, a second Mac would test the same old code forever. |
| `NIGHTLY_CI_REPORT_TO=user@host` | After the run, `scripts/nightly_ci_report.py` sends the result to the Mac that serves the app, so the Testing health strip shows it. It also turns the update on: a Mac that reports must be current. |

*The update never guesses.* It refuses when the checkout is not on `main`, has uncommitted changes
to tracked files or commits that are not on `origin/main`, or when `com.investyo.stack` is installed on that Mac (the live app's checkout is moved only by a deploy).
It never resets, stashes or discards anything. If it fails, **no test runs and the night is red** with the
failed step `update`: a pass on old code would look like a pass on today's. The reason is in the
run log. A second run started while one is going stops at once and leaves the first one's result alone.
A change to the wrapper script itself takes effect the following night.

*The report is small and one-way.* It is one JSON object over `ssh` (result, failed steps, tested commit,
finish time, the Mac's name): no log text, paths or settings. It uses its own key, which the mini
ties to one script (`scripts/nightly_ci_receive_report.sh`, saves
`logs/nightly_ci/other_mac_report.json`), so that key cannot open a shell or run anything else. A failed
send is noted in the run log and changes nothing; the strip keeps the older report with its age, and
an old report is never green. A malformed report is named on the strip and never replaces the mini's own result.

*When both Macs have a result* the strip shows the newest one of the last 36 hours that really ran, and
names the other under it ("Also on ..."), so a deferred night on the mini cannot hide a pass elsewhere.
A pass next to a recent red on the other Mac is amber, not green: they may have tested different code.
An older red stays named until something passes after it. The second Mac's last report stays named with
its age however old, so a Mac that stopped reporting is noticed; if you retire it, delete
`other_mac_report.json` on the mini.

Setup. Deploy this feature to the mini first (its receiving script must exist there). Then, on the
second Mac, from its own clone of the repo on `main`, after `./setup.sh`, `npm ci --prefix webapp`, and
with its own `.env` (copied by you; never by an agent):

1. Make a key used only for this report (no passphrase, because it runs unattended), and copy the line it prints:

   ```bash
   ssh-keygen -t ed25519 -N "" -C stockpy-nightly-report -f ~/.ssh/stockpy_nightly_report
   cat ~/.ssh/stockpy_nightly_report.pub
   ```

2. On the mini, turn on System Settings > General > Sharing > Remote Login. Then add **one line** to
   `~/.ssh/authorized_keys`: the part up to `.sh"` as shown (with the mini's checkout path), then the line you copied:

   ```text
   restrict,command="/bin/bash /Users/<you>/Stockpy-live/scripts/nightly_ci_receive_report.sh" ssh-ed25519 AAAA... stockpy-nightly-report
   ```

   If the mini's `.env` sets `LOCAL_DATA_ROOT`, write `command="LOCAL_DATA_ROOT=<that path> /bin/bash ..."`:
   the script does not read `.env`, and would save the report where the app never looks.

3. Back on the second Mac, check the key (use the mini's Tailscale name, and accept its host key once):

   ```bash
   ssh -T -i ~/.ssh/stockpy_nightly_report -o IdentitiesOnly=yes -o PreferredAuthentications=publickey <you>@<mini> </dev/null
   ```

   **The only good answer is `empty report, nothing saved`.** Anything else, *including no output at all*,
   means the key is not restricted or not accepted: delete the line from `authorized_keys` and redo step 2.
   An unrestricted key would give this Mac a full login to the live trading Mac.

4. Install the timer with the two settings:

   ```bash
   mkdir -p ~/Library/LaunchAgents
   P=~/Library/LaunchAgents/com.investyo.nightly-local-ci.plist
   sed "s|__STOCKPY_REPO__|$PWD|g" scripts/com.investyo.nightly-local-ci.plist > "$P"
   /usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:NIGHTLY_CI_UPDATE string 1" "$P"
   /usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:NIGHTLY_CI_REPORT_TO string <you>@<mini>" "$P"
   /usr/libexec/PlistBuddy -c "Delete :ProcessType" "$P"
   /usr/libexec/PlistBuddy -c "Delete :LowPriorityIO" "$P"
   launchctl load "$P"
   ```

   The two `Delete` lines matter. The template runs the job at macOS background priority so it
   yields to the daemon on the live Mac. A test-only Mac has no daemon, and at background priority
   downloads and tests slow down enough for the real-data tests to hit their 10-minute limit
   (`docs/known_issues/nightly_background_priority_2026_12.md`). `Nice 10` stays.

5. Try one run now, at a time when the mini is not running its own:

   ```bash
   launchctl start com.investyo.nightly-local-ci
   ```

A Mac with more memory can raise `NIGHTLY_CI_MAX_WORKERS` the same way (default 2). The settings-artifacts
step pushes to `main`, so it needs git push access there; without it, that step fails and says so but
the suite is unaffected (or set `NIGHTLY_REGEN_SETTINGS_ARTIFACTS=0`). Keep the mini's own timer until
the second Mac has had one good run, never let both run at the same time (they share one FMP limit),
then unload the mini's. The second Mac must be awake and logged in at 20:30.

**Uninstall:**

```bash
launchctl unload ~/Library/LaunchAgents/com.investyo.nightly-local-ci.plist
rm ~/Library/LaunchAgents/com.investyo.nightly-local-ci.plist
```

### 5.2 Track-record status report

`scripts/track_record_status.py` (no network calls) reports how close you are
to the 90-day go-live gate and whether the calibration history is filling:

* days elapsed since `PAPER_TRADING_START_DATE` vs the 90-day gate + days remaining;
* `decision_log.jsonl` row count (calibration-history depth);
* 30-day conviction-calibration MAE (reused from `scripts/daily_briefing`);
* last-run staleness from `heartbeat.txt` / `state_snapshot.json` mtimes.

```bash
python scripts/track_record_status.py          # human-readable
python scripts/track_record_status.py --json   # machine-readable
```

It reads `settings.OUTPUT_DIR` (`~/.stockpy_local/output` by default, the
directory the daemon writes); pass `--output-dir DIR` to read somewhere else.

### 5.3 Enabling Sentiment Comment-Channel Ingestion (StockTwits)

The "Review" (investor-forum comment volume) term feeding Sector
Selection's Sector Heat Factor (`docs/signals/sector_selection.md`) and
the composite sentiment index is honestly `NaN`/degraded until the
comment channel has genuinely produced at least one document — see
`data.sentiment_source_class.classify_source` and
`data.sector_selection_heat._review_channel_ever_observed`. The Reddit
source (`RedditSource`, `REDDIT_*` settings) was removed 2026-09; the one
remaining comment source is StockTwits
(`settings.SENTIMENT_COMMENT_SOURCES`, default `"reddit,stocktwits"` — `reddit`
stays listed only so historical audit rows still classify as comments):

**StockTwits** (`data.sentiment_sources.StockTwitsSource`) — free,
uncredentialed, off by default. To activate:
* Set `SENTIMENT_INGESTION_ENABLED=true` (master ingestion switch) and
  `STOCKTWITS_ENABLED=true`.
* Add `stocktwits` to `SENTIMENT_SOURCES` (e.g.
  `SENTIMENT_SOURCES=yahoo_rss,gdelt,edgar,stocktwits`) — the
  flag alone does not add it to the fan-out list.
* StockTwits' public endpoint has tightened over the years and may
  rate-limit or require auth in some deployments; a failed request
  degrades to no documents that cycle (never a crash) — treat it as
  supplementary coverage.

**Verifying it worked**: after a few days of running with the source
active, `HistoricalStore.get_sentiment_archive_depth_by_source()` will
list `stocktwits` with a non-zero `document_count`, and Sector
Selection's `degraded_reason` will read `None` instead of
`"review_unavailable"` for sectors with real comment coverage. No GUI
widget exists for either flag — both are hand-set in `.env` only.

### 5.4 Automatic strategy validation (backtest) cadence

Strategy health no longer requires a manual `python -m validation.harness` or
`python -m scripts.refresh_validations` run. Two jobs in `deploy/crontab.txt`
(installed via `deploy/setup_gcp_vm.sh`, or `crontab deploy/crontab.txt` on
any host that runs the pipeline) keep `reports/*_validation_summary.json`
fresh and page you if it stops working:

* **Monthly full re-validation** (3rd of the month, 07:00 UTC) —
  `./scripts/refresh_validations.sh` walk-forward re-validates every strategy
  in `STRATEGY_REGISTRY` (PBO / DSR / net-of-cost Sharpe / MaxDD, plus the
  tail-scenario stress gate for options-selling strategies) and overwrites
  `reports/*_validation_summary.json`. Offset two days from the model-retrain
  job (1st of the month) so the two heavy, long-running jobs don't contend
  for CPU/network on the same night. Matches the cadence the harness's own
  docstring has always recommended — this job is what actually makes that
  cadence happen instead of relying on someone remembering to run it.
* **Daily staleness/deployability alert** (08:00 UTC) —
  `python scripts/preflight_check.py --validation-staleness-only` re-runs
  just the two validation checks. `check_validation_reports` (main_pipeline's
  live variant: missing, >30 days old, non-deployable or unmatched → FAIL)
  fires a CRITICAL alert (dedup key `validation_reports_missing`) through
  whatever channel(s) are configured (`ALERT_WEBHOOK_URL`,
  `DISCORD_WEBHOOK_URL`, `SLACK_WEBHOOK_URL`, `NTFY_TOPIC` — see §1.1) and
  sets the exit code. `validation_reports_research` fires a WARNING (dedup key
  `validation_reports_research_upkeep`) only for upkeep problems — a
  registered strategy's report stale, missing or unreadable, i.e. the monthly
  job stopped — never for an honest `deployable=False`, and never changes the
  exit code. `--json` prints the scoped result with the research result
  nested under `"research"`. This flag
  deliberately bypasses the full preflight gate's `ADVISORY_ONLY` auto-skip
  (both checks are normally skipped there because they're framed
  as live-order-submission gates) — strategy health is worth monitoring
  even while `ADVISORY_ONLY=true` (the default).

**Where to see it**: the webapp Settings screen's "Automation" panel renders
both jobs directly from `deploy/crontab.txt` (via `GET /automation/schedule`
→ `pilots.run_status.parse_crontab`) — no code change needed when this file
changes. The Strategy Health screen's per-strategy `report_date` reflects the
monthly job's last successful run.

**Caveat**: `deploy/crontab.txt` is the checked-in *intended* schedule, not
proof of what's installed on any given host — `GET /automation/schedule`'s
`cron.installed` field is always `null` for exactly this reason (this API
never shells out to `crontab -l`). If you're not running on a host that has
`crontab deploy/crontab.txt` installed (e.g. a pure local macOS setup with no
GCP VM), install it yourself on whatever host runs the pipeline, or run
`./scripts/refresh_validations.sh` by hand until you do.

**If it stops working**: see §3.4.

---

## 6. Advisory Pause and Restart Procedure

In advisory mode there is no broker to halt, so an "emergency shutdown" means
**pausing the recommendation engine** so the pipeline produces no new signals while
you investigate an anomaly.

The pause gate is implemented in `main_orchestrator._main_body()` (after data fetch, before
`run_pipeline()`; the archived `main.run_once()` had the same gate). When the sentinel is active,
`RunResult.recommendations` is empty and the error list
records `stage="kill_switch_gate"`.  The last written `state_snapshot.json` and dashboard
report are untouched so the observability dashboard continues displaying the last known state.

### How to pause recommendations

```bash
# 1. Activate the pause gate (the same file the kill switch uses)
python -m execution.kill_switch --activate --reason "advisory pause — investigating anomaly"

# 2. Confirm the pipeline sees the pause on next run (trigger one daemon cycle)
python -c "from shared import daemon_client as d; print(d.trigger_run())"
# (a paused run answers 423 from POST /automation/run; the cycle log shows:)
# Expected: INFO — Advisory paused by kill-switch sentinel — skipping evaluation cycle.
#           Reason: advisory pause — investigating anomaly  |  Universe would have been: ...
```

> **Note — the Pilots PWA is a front-end for this same sentinel (2026-07):**
> `api/pilots_api.py`'s `POST /automation/pause` / `POST /automation/resume` (Settings
> screen → Signal generation toggle) call the exact `GlobalKillSwitch` this section
> describes — not a separate mechanism. Two things to know operating it from there:
> (1) **pausing does NOT stop the schedule** — the daemon's interval timer keeps
> firing and cycles keep running; they just produce no recommendations (or submit no
> orders in live mode). `POST /automation/run` returns 423 while paused. (2) **remote
> resume is refused whenever `ADVISORY_ONLY=false`** (live order submission enabled) —
> deactivate the kill switch at the console in that case, per the CLI steps below. This
> is deliberate: pausing remotely is always safe, but re-enabling live order submission
> from a possibly-compromised or leaked token is not.

> **Note — macro-triggered advisory gating (automatic, always active):** Separately from
> the manual kill switch, `engine/advisory.evaluate()` applies conservative overrides when
> macro conditions deteriorate.  Three tiers: (1) RECESSION / CREDIT EVENT regime → all
> BUY signals suppressed to HOLD; (2) VIX > 30 OR Sahm ≥ 0.5 → -25 pt score penalty;
> (3) Finance / Financial Services / Real Estate sector AND yield curve inverted OR HY OAS
> > 6% → sector veto (BUY → HOLD).  These fire automatically per-symbol; the operator
> does not need to activate the kill switch for them to take effect.  Each override is
> documented in the advisory rationale so the HTML report explains the gate to the operator.

### How to resume

```bash
# After investigating and resolving the root cause:
python -m execution.kill_switch --deactivate

# Confirm preflight passes
python scripts/preflight_check.py  # should exit 0

# Run one cycle to confirm the pipeline is back (the daemon keeps its own timer)
python -c "from shared import daemon_client as d; print(d.trigger_run())"
```

### When to pause

| Situation | Action |
|-----------|--------|
| Calibration MAE > 0.15 (§3.3) | Pause + disable affected signal module before resuming |
| Missing recommendation for held symbol > 5 consecutive days (§3.2) | Pause + investigate data source; check Dead-Letter Queue |
| Account snapshot stale > 48 h (§3.1) | Force refresh first (Settings → Brokers → Robinhood refresh, or `POST /brokerage/refresh`); pause only if live fetch also fails |
| Macro regime shows RECESSION AND HMM agrees | Pause new signal evaluation; monitor daily |
| Suspicious pipeline output (all signals identical, all BUY, all NaN) | Pause immediately; run `python scripts/preflight_check.py` and check `$LOCAL_DATA_ROOT/logs/investyo.log` (default `~/.stockpy_local/logs/investyo.log`) |

### Back up the database before any destructive investigation

`quant_platform.db` lives under `settings.LOCAL_DATA_ROOT` (default `~/.stockpy_local/`),
not the repo root — see `docs/architecture/data-layer.md`'s `settings.LOCAL_DATA_ROOT`
subsection.

```bash
cp ~/.stockpy_local/quant_platform.db ~/.stockpy_local/quant_platform_backup_$(date +%Y%m%d_%H%M%S).db
# The separate paper-lab ledger (execution/paper_lab_ledger.py, 2026-11-25) is its own file:
cp ~/.stockpy_local/paper_lab.db ~/.stockpy_local/paper_lab_backup_$(date +%Y%m%d_%H%M%S).db
```

To change the paper-lab ledger's cash before the lab has traded (refused once it has any order,
position or closed trade; every change is logged with who, when and why):

```bash
python scripts/paper_lab_ledger.py --status
python scripts/paper_lab_ledger.py --set-starting-cash 100000 --reason "why"
```

The paper-sleeves ledger (`execution/paper_sleeves_ledger.py`, 2026-12-01) is a third file,
`~/.stockpy_local/paper_sleeves.db`, seeded at daemon start; back it up the same way. From
`PAPER_SLEEVES_LEDGER_SWITCH_DATE` (default 2026-12-07; unset = nothing trades on it and every
sleeve still trades the main account) the forward-test, module and rule-arm sleeves trade it: the
switch, its checks and what an unavailable ledger does are in §3.37. The switch date is read at
process start only: restart the daemon BEFORE the date (a change mid-session would split that
session's sleeve routing). `--status` reads the databases only (no FMP call) and shows the switch date, whether
the switch marker is recorded and its UTC instant, whether sleeve entries have moved off the
main account, the ledger's cash and the sleeve positions per family on each ledger (at cost).
Once the marker is recorded, moving or clearing the date does not reopen main entries.

```bash
cp ~/.stockpy_local/paper_sleeves.db ~/.stockpy_local/paper_sleeves_backup_$(date +%Y%m%d_%H%M%S).db
cp ~/.stockpy_local/paper_agent.db ~/.stockpy_local/paper_agent_backup_$(date +%Y%m%d_%H%M%S).db   # agent test ledger (§3.40)
python scripts/paper_sleeves_ledger.py --status
python scripts/paper_sleeves_ledger.py --set-starting-cash 1000000 --reason "why"   # only before it has traded
```

### Incident log

Document every pause in `$LOCAL_DATA_ROOT/output/decision_log.jsonl` (default
`~/.stockpy_local/output/decision_log.jsonl`) via the web app **Calibration** screen →
Decision Journal (entry type: "modified", notes: describe the anomaly and resolution). This keeps
a timestamped operator log that the calibration tracker can correlate with signal
accuracy changes.

---

## Incident response: data source degraded mid-session

When a data source (FMP, yfinance, FRED, Robinhood) is reporting errors:

> **Note:** Finnhub was removed 2026-09. FMP feeds company news / earnings headlines for
> the `news_catalyst` signal (an FMP news outage loses only news-catalyst sentiment).
> Fundamentals are FMP-primary (`data/fmp_fundamentals.py`) with a Yahoo statement-derived
> fallback (`data/yahoo_fundamentals.py`, free) and a raw yfinance `.info` fallback.

### Financial Modeling Prep (FMP) Troubleshooting

- **Rate Limits**: The Starter tier is ~300 req/min (governed by `FMP_MIN_REQUEST_INTERVAL_SECONDS` / `FMP_MAX_RETRIES` / `FMP_COOLDOWN_THRESHOLD` in `settings.py`).
- **Cooldown Behavior**: Consecutive errors trigger a circuit breaker for `FMP_COOLDOWN_SECONDS` once `FMP_COOLDOWN_THRESHOLD` is hit, skipping FMP calls to avoid timeouts.
- **Fallback Behavior**: When FMP is unavailable, `CompositeProvider` transparently falls back to yfinance for quotes and Yahoo for fundamentals (if `FMP_FALLBACK_ENABLED=true`).
- **What to Check**: If data is stale or missing, check `$LOCAL_DATA_ROOT/logs/investyo.log` for warnings naming FMP fallbacks. Confirm `FMP_API_KEY` is set and valid.
- **One-shot summary**: `python -m observability.data_health` (add `--json` for agents) reads the latest daemon cycle's log lines, `fmp_plan_skips.json`, `dead_letter.json`, `daemon.json` and the output-file ages, and lists every FMP plan skip, cooldown, 404 and stale-quote rejection (or yfinance-priced fill), FRED fallbacks, failed or partially kept macro/fundamentals/technical sub-fetches, EDGAR/GDELT cooldowns, yfinance fallbacks, dead-lettered symbols, whether the cycle was synthetic and whether it finished (`aborted` is degraded; still running or no end line is `unknown`). It says `unknown` for anything it cannot read or attribute and never reports "healthy". `execution_queue.json`'s age only counts in `DAEMON_AGENTIC_QUEUE_MODE=primary`, and off-hours file ages are judged on extended-hours window time.

The desktop app's Safety tab → Dependency Map view was deleted in 2026-09 and the web app
has no equivalent screen. The underlying map (`shared/dependency_map.py`) still exists:

1. Call `shared.dependency_map.impacted_consumers([...])` with the degraded sources (e.g.
   from a `.venv/bin/python3` shell). The result is the authoritative list of consumers
   that lose coverage right now.
2. If a CRITICAL consumer (e.g. `processing_engine`, `forecasting_engine`) appears in
   the list → pause recommendations via the kill switch (web app Settings → General
   toggle, or `python -m execution.kill_switch --activate`).
3. State is file-backed (`output/KILL_SWITCH`, `output/risk_gate_blocks.jsonl`), so there
   is no in-process cache to invalidate after remediation.

---

## Advisory-Only Mode (Tier 5.1, default-on)

`settings.ADVISORY_ONLY=true` is the project default.  Three enforcement layers keep the
broker surface quarantined:

1. **Orchestrator** — `main_orchestrator._execute_broker_orders` returns immediately with
   an INFO log before any broker import is reached.
2. **Web app** — a status banner reads "Advisory Only Mode (Live Execution Disabled)"; the
   execution mode is shown and changed from Settings → General.
3. **Preflight** — eight broker-dependent / advisory-false-positive checks auto-skip;
   `advisory_only_active` check is PASS-loud (and PASS-with-warning when
   `ADVISORY_ONLY=false`). `robinhood_execution_mode` and `state_snapshot_fresh` are
   never auto-skipped — the Robinhood execution bridge is orthogonal to this quarantine.

**Re-enabling broker execution** requires ALL THREE flags to be `false` simultaneously:
`ADVISORY_ONLY=false AND DRY_RUN=false AND PAPER_TRADING=false`, and even then the
automated pipeline places no orders (see §1). Ensure `preflight_check.py` exits 0 before
any Robinhood live run.

---

## Robinhood Execution Bridge (Tier 8) — paper-first rollout

The Robinhood Trading MCP lets a **Claude Code agent** (not the headless pipeline) place
equity trades into a dedicated, separately-funded **Agentic account**. The platform only
emits a gated, dry-run queue (`output/execution_queue.json`); the agent is the only actor
that calls the MCP. This is **independent of `ADVISORY_ONLY`** — it never arms the
automated paper-broker surface.

### One-time setup (operator, local — cannot be done headless)

```bash
# 1. Add the MCP (in your own terminal / Claude Code, not a remote session)
claude mcp add robinhood-trading --transport http https://agent.robinhood.com/mcp/trading
# 2. Authenticate: in Claude Code run  /mcp  → robinhood-trading → authorize (OAuth)
# 3. In the Robinhood app: open + fund a dedicated AGENTIC account with a small, capped
#    amount. This is the blast radius — keep your main account out of execution.
# 4. Smoke-test READ-ONLY first (ask Claude Code to call get_accounts / get_portfolio).
#    Do NOT place anything yet.
```

### Staged rollout — strictly `off → review → live`

```bash
# Stage A — PAPER / DRY-RUN (review): emit the queue; the agent only simulates.
#   .env:
ROBINHOOD_EXECUTION_MODE=review
python -c "from shared import daemon_client as d; print(d.trigger_run())"   # daemon cycle; writes output/execution_queue.json (allow_place=false on all)
# In Claude Code:  /rh-execute  → previews each order via review_equity_order, then STOPS.

# Stage B — LIVE (only after reviewing paper output and you are satisfied):
#   .env:
ROBINHOOD_EXECUTION_MODE=live
ROBINHOOD_MAX_NOTIONAL_PER_ORDER=500     # REQUIRED > 0 for live; preflight fails otherwise
ROBINHOOD_MIN_NOTIONAL_PER_ORDER=100     # optional (default 0 = off): round a sized BUY up to $100 only if $100 fits under the cap, 5% of equity and buying power; else the BUY is dropped (queue: min_notional_dropped). Keep it <= the cap
python scripts/preflight_check.py        # check_robinhood_execution_mode warns (live) / fails (no cap)
python -c "from shared import daemon_client as d; print(d.trigger_run())"   # queue now carries allow_place=true where gated-OK
# In Claude Code:  /rh-execute  → previews, then for each allow_place=true intent asks for an
#   explicit per-order confirmation before calling place_equity_order.
```

### Safety controls (all enforced)

- **`off` is the default** — nothing is written, zero behavior change.
- **`review` never places** — the agent calls only `review_equity_order`.
- **`allow_place`** is `true` only when `mode=live AND risk-gate passed AND kill switch clear
  AND a notional cap is set` — structurally false otherwise.
- **Kill switch** pauses everything: `python -m execution.kill_switch --activate --reason "..."`
  blocks queue placement (checked at emit time and again before each order). The advisory
  pause gate (§6) also short-circuits the daemon cycle, so a paused cycle emits no queue.
- **Per-trade human confirmation** is mandatory in `live`; the agent never batch-confirms and
  never operates against the non-Agentic account.
- **Notional ceilings**: `ROBINHOOD_MAX_NOTIONAL_PER_ORDER` (platform) + the Agentic account's
  funded balance (Robinhood).

### The review → gate → (place) loop (as exercised)

The end-to-end path has two actors and one hand-off file:

1. **Platform (Python) writes the queue.** A daemon cycle (`POST /run`; `DAEMON_AGENTIC_QUEUE_MODE=primary`)
   runs `AgenticQueueStep`, which writes
   its own advisory source file (`output/queue_sources/advisory.json`) and calls
   `execution/compose.py::compose_and_emit` — the single writer of `output/execution_queue.json`
   (2026-07: the old `main.py` called `execution/queue_builder.py::emit_execution_queue`
   directly; if you're following an older trace or log line referencing that call, this is why
   it now goes through `compose.py` first). The advisory source is the only source: Follow-a-Pilot
   was archived in step 4c (2026-09), so the `follow-<pilot_id>.json` source files and the
   per-Pilot netting that older traces and logs mention are gone. `compose_and_emit` then builds
   each resulting intent into an `OrderIntent`, runs it through the **same** `PreTradeRiskGate`
   + `GlobalKillSwitch` stack the paper-broker path uses (all in dry-run — no broker contact), stamps
   `allow_place`, and atomically writes `output/execution_queue.json`. In `off` mode nothing is
   written. **If the queue looks stale (unchanged across a cycle):** an advisory source file that is
   corrupt or older than `settings.QUEUE_SOURCE_MAX_AGE_SECONDS` (default 7 days) makes
   `compose_and_emit` refuse the WHOLE compose (nothing written, the PRIOR queue is left in place,
   logged as a warning) rather than silently composing against a week-old ranking — trigger a
   daemon cycle (`POST /run`) to rewrite the advisory source and unblock composition again.
2. **Agent (the `robinhood-execution` skill) reads the queue and previews.**
   `/rh-execute` loads the queue, runs its hard-stops (below), calls
   `review_equity_order` for **every** intent, and — only in `live` mode, only
   for `allow_place: true` intents, only with an explicit per-order human
   confirmation — calls `place_equity_order`. Outcomes are appended to
   `output/execution_receipts.jsonl` (agent-authored; the platform never edits
   the queue).

**Hard-stops the `robinhood-execution` skill enforces** (see
`.claude/skills/robinhood-execution/SKILL.md` — do not weaken these):

- **Kill switch** — `output/KILL_SWITCH` present **OR** queue
  `kill_switch_active: true` → refuse all placement (re-checked immediately
  before each order).
- **Mode `off`** → nothing to do.
- **Stale queue** — `generated_at` more than ~30 minutes old → refuse to place;
  trigger a fresh daemon cycle first (`POST /run`). (The queue's `generated_at` is an ISO-8601
  UTC timestamp precisely so this staleness check is computable from the file
  alone.)
- **Agentic-account requirement** — `get_accounts` must show a dedicated,
  separately-funded **Agentic** account and the operator must confirm it; the
  skill never operates against the main account.
- **Review-only unless live** — never calls `place_equity_order` in `review`
  mode, and never for an `allow_place: false` intent.
- **One explicit human confirmation per placed order** — never batch-confirmed.

**Regression coverage.** The core gating invariant — `allow_place` is `True`
ONLY when `mode == "live"` AND the risk gate passed AND the kill switch is clear
AND a positive notional cap is set (each condition flipped individually forces
`False`; `review`/`off` are never placeable; `gate_intent()` fails **closed** on
an internal gate exception; a present kill-switch sentinel blocks placement) —
is pinned by **`tests/test_execution_queue_gating.py`** (fully offline; the risk
gate and kill switch are monkeypatched). That file also provides the canonical
deterministic non-empty review-mode queue fixture. Run it with
`pytest tests/test_execution_queue_gating.py`.

> **Note on the live MCP walkthrough:** the actual `review_equity_order` /
> `place_equity_order` MCP calls are an **operator-driven** step performed
> through the `robinhood-execution` skill against a real Agentic account — they
> are deliberately NOT part of any automated test (no live broker calls in CI).

### Pausing / disabling

```bash
# Immediate stop (blocks placement; queue still previews):
python -m execution.kill_switch --activate --reason "halt robinhood execution"
# Full disable (next run emits nothing):
#   set ROBINHOOD_EXECUTION_MODE=off in .env
```

Outcomes the agent placed/previewed/skipped are appended to `output/execution_receipts.jsonl`
(agent-authored); the platform owns `output/execution_queue.json` (Python-authored intents).
Both are gitignored.

### Agentic dry run (`/rh-agentic-dryrun`) — exercise the agents without a real intent

Use it to check that the Risk Manager preflight, Research Scout and Strategy Analyst work
end to end when no real intent passes the gates (e.g. the burn-in, where every intent has been
risk-gate blocked). It never involves the Trader: nothing is previewed, placed, declined or sent
to the phone, and it never feeds the burn-in review (`execution/agentic_review.py`).

```bash
# In Claude Code (the coordinator runs every step below for you):
/rh-agentic-dryrun --symbol F --price 12.34 --sector "Consumer Cyclical"   # synthetic account inputs
/rh-agentic-dryrun --symbol F --inputs live        # the read-only Risk Manager fetches the real Agentic account

# Or by hand, step by step (from the repo root):
.venv/bin/python3 -m execution.agentic_dryrun create --symbol F --price 12.34 --sector "Consumer Cyclical"
.venv/bin/python3 -m execution.agentic_dryrun preflight <dryrun_id> [--assume-market-open]
#   (run the rh-research-scout / rh-strategy-analyst agents on the printed run_dir)
.venv/bin/python3 -m execution.agentic_dryrun validate <dryrun_id>
.venv/bin/python3 -m execution.agentic_dryrun guard <dryrun_id>   # before/after any step with live read calls
.venv/bin/python3 -m execution.agentic_dryrun end <dryrun_id>     # ALWAYS last: lets real cycles start again
.venv/bin/python3 -m execution.agentic_dryrun paths <dryrun_id>
```

- Everything lands in `$OUTPUT_DIR/agentic/dryrun/dryrun-<UTC timestamp>/` (queue, `dryrun.json`
  manifest, `agentic/<queue ts>/{inputs,preflight.json,research.json,theses.json}`). Delete the
  folder when you're done; nothing else reads it.
- `--inputs fixture` needs your `--price` (the synthetic quote; never guessed). Without
  `--sector` the preflight vetoes a BUY as `sector_unavailable`, exactly as it would a real one.
  `--inputs-from <folder>` copies saved inputs keeping their timestamps, so old files are vetoed
  as stale.
- Outside regular hours the real preflight blocks with `market_closed`; `--assume-market-open`
  overrides only that check, and says so in the manifest and the sandbox `preflight.json`.
- `create`, `preflight`, `validate` and `guard` refuse (exit 3) while a real `/rh-agentic-cycle` is
  running, or when the cycle state can't be read. The other direction: from `create` until `end`
  the dry run holds `<sandbox>/active.json`, and the real cycle's gate skips with `dryrun_active`
  (a normal skip, no push) while it is live, because the project-wide MCP capture hook would file
  the dry run's Robinhood reads into the real cycle's inputs. A dry run that dies without `end`
  stops blocking on its own: the marker is stale 30 min after its last heartbeat (`create`,
  `guard`, `preflight` and `validate` refresh it) and 90 min after `create` at the latest
  (`ACTIVE_STALE_AFTER_MINUTES` / `ACTIVE_MAX_LIFETIME_MINUTES`; no pid check, because every step
  is its own short-lived process). To release it at once: `python -m execution.agentic_dryrun end
  <dryrun_id>`.
- A dry-run "passed" is not "this trade would pass": the sandbox ledgers are empty, so same-day
  dedup, the ledger half of the decline cooldown and the pending-approval dollar fallback never
  run (`ledger_checks_exercised: false`, `unexercised_vetoes` in the output; fixture inputs and
  `--assume-market-open` add their own entries).
- Every placing path refuses dry-run objects in code: `python -m execution.dryrun_markers guard
  --queue <file>` exits 3 for a dry-run queue, `make_ref_id` returns None for a `dryrun-` id, and the
  ledger helpers refuse dry-run records. Never copy a sandbox queue over the real one.

---

## Robinhood Live Execution Procedure

This is the day-to-day operator procedure for driving the Robinhood Execution
Bridge end to end — from a fresh queue to a confirmed fill. It sits **inside**
advisory-mode framing: it never arms the automated broker (those sections stay
marked **⚠ N/A in Advisory Mode**), it only ever touches a small, separately-
funded **Agentic** account, and every placement requires an explicit human
confirmation. If you have not done the one-time setup above ("Robinhood
Execution Bridge (Tier 8)"), do that first.

### Step 0 — Set the execution mode and the dollar cap

`ROBINHOOD_EXECUTION_MODE` rolls out strictly `off → review → live`; never skip a
stage. `ROBINHOOD_MAX_NOTIONAL_PER_ORDER` is the hard per-order dollar ceiling
and is **required `> 0` for `live`** — preflight fails without it.

```bash
# .env — start here for every new cutover
ROBINHOOD_EXECUTION_MODE=review          # off (default) | review (paper) | live
ROBINHOOD_MAX_NOTIONAL_PER_ORDER=500     # $ ceiling per order; must be > 0 before going live
```

### Step 1 — Emit the queue

```bash
python -c "from shared import daemon_client as d; print(d.trigger_run())"   # one daemon cycle; writes output/execution_queue.json
```

In `review` the queue carries `allow_place: false` on every intent; in `live` it
carries `allow_place: true` only where the risk gate passed, the kill switch is
clear, and a positive notional cap is set. In `off` nothing is written.

### Step 2 — Invoke the execution skill

In Claude Code, run the `robinhood-execution` skill (`/rh-execute`). It loads the
queue, runs its hard-stops (kill switch, stale queue > ~30 min, Agentic-account
requirement), and previews **every** intent via `review_equity_order` before it
will place anything. It also runs an idempotency check against the placed-intent
ledger (`output/execution_placed.jsonl`) so an intent already placed today
(`dedup_key = YYYY-MM-DD:SYMBOL:SIDE`, UTC) is skipped, never double-filled.

### Step 3 — Paper-first review stage (`review`)

Stay in `review` until you trust the output. The skill previews each order and
**stops** — it never calls `place_equity_order` in `review` mode. Read the
previews: sizes, estimated notionals, Robinhood's pre-trade warnings, and the
queue's conviction/rationale. This is the paper/dry-run stage; treat several
clean review runs as the prerequisite for cutover.

### Step 4 — Go-live cutover (small size first)

Only after you are satisfied with the paper output:

```bash
# .env
ROBINHOOD_EXECUTION_MODE=live
ROBINHOOD_MAX_NOTIONAL_PER_ORDER=100     # start SMALL — raise the cap only after clean live fills
python scripts/preflight_check.py        # check_robinhood_execution_mode: warns (live) / fails (cap unset)
python -c "from shared import daemon_client as d; print(d.trigger_run())"   # queue now stamps allow_place=true where gated-OK
```

Then run `/rh-execute` again. For each `allow_place: true` intent it previews,
then asks for an **explicit per-order confirmation** ("place / skip / stop")
before calling `place_equity_order`. Keep the cap small (e.g. `100`) for the
first few live sessions and raise it only once real fills reconcile cleanly.
After each placement the skill appends to `output/execution_placed.jsonl` (the
idempotency ledger) and `output/execution_receipts.jsonl` (the outcome audit
trail); `execution/receipts_store.py` reconciles both against actual Robinhood
fills. The desktop app's Robinhood panel that displayed this was deleted in 2026-09
and the web app has no equivalent view yet — check the two JSONL files directly
after every live run.

### Step 5 — Kill-switch pause (stop placement immediately)

The kill switch blocks all placement (checked when the queue is built and again
immediately before each order):

```bash
python -m execution.kill_switch --activate --reason "halt robinhood execution"
# resume only when the issue is resolved:
python -m execution.kill_switch --deactivate
```

To disable the bridge entirely, set `ROBINHOOD_EXECUTION_MODE=off` — the next
daemon cycle emits no queue. The advisory pause gate (§6) also short-
circuits the cycle, so a paused cycle produces nothing to place.

### Robinhood trade approvals (phone-tap confirmation)

When **trade approvals** are on for the Agentic account (Robinhood app →
the Agentic account's settings; verified on 2026-11-02), a live placement
does not execute anything: it sends the order to your phone, and nothing
fills until you tap **Approve**. The skill then skips its in-chat
"place / skip / stop" question for that order — your tap is the
confirmation. It keeps asking in chat for any order Robinhood does not mark
`customer_approval_required`, or that comes back with pre-trade alerts.

- **Declining** in the app is final for that symbol and side for the UTC day;
  the skill never resubmits it.
- **Pending approvals expire** on their own. The skill records every state it
  observes in `$OUTPUT_DIR/execution_approvals.jsonl` and re-checks pending
  ones at the start of the next run.
- **Use limit orders** (`ROBINHOOD_LIMIT_BUFFER_BPS > 0`): you may tap minutes
  after the preview, and a limit caps the slippage however late you approve.
- **Turning approvals off** in the app puts every order back on the in-chat
  question. Only you can change the setting; no agent tool can.
- Reconciliation reports declined/expired requests under `not_approved` and
  pending ones under `awaiting_approval`, not as missing fills.

### Portfolio & Risk preflight (live account check before every order)

Before anything is sent, the `rh-risk-manager` agent (or `/rh-execute`'s step
4b) checks the whole queue against the **live** Agentic account with
`python3 -m execution.agentic_preflight` and writes
`$OUTPUT_DIR/agentic/<run_id>/preflight.json`. Its vetoes are final; nothing it
vetoes is placed, not even if you say "place" in chat. Common reasons:

- `buying_power_exhausted`: each buy fits your cash alone, but the
  higher-conviction ones already use it. Buys are taken highest conviction first.
- `qty_below_one_share`: the per-order dollar cap
  (`ROBINHOOD_MAX_NOTIONAL_PER_ORDER`) or the queue's target is less than one
  share at the live price, and limit orders need whole shares. With a small
  Agentic account this is expected for high-priced stocks. Raising the cap, or
  funding the account, is your call.
- `sell_exceeds_sellable`: the live account holds fewer sellable shares than
  the full exit wants (shares already sold or unsettled).
- `approval_already_pending` / `already_submitted_today`: one request per order.
- `quote_unavailable`, `positions_unavailable`, `account_values_unavailable`:
  Robinhood didn't return a value, so the check fails closed.
- Run-level (veto everything): `kill_switch_active`, `queue_stale` (queue
  older than 75 minutes, `DEFAULT_STALE_AFTER_MINUTES`; the daemon rewrites it
  hourly, so this means the daemon missed a cycle),
  `pending_approval_unidentified` (an approval the code can't read: check the
  app, decline it there if it's stale, then refresh), `ledger_unreadable` (the
  placed or approvals ledger in `OUTPUT_DIR` exists but can't be read: fix its
  permissions before anything can be sent; the duplicate check needs it).
- `soft_halt_active` (BUYs only): `python -m execution.kill_switch
  --activate-soft-halt` is on; SELLs still pass.

No usable preflight means every order asks you in chat (the stricter path).

### Reading a thesis (Research Scout + Strategy Analyst)

Before each order goes to your phone the Trader says its **thesis** (why this
trade, why now), its **invalidation** (what would make it wrong) and any
**flags** (e.g. earnings in two days). Every number in a thesis was checked
against the file it came from by `python -m execution.agentic_research
validate`. A thesis with a number that doesn't match its source is rejected,
and the Trader says "thesis unavailable" instead. A thesis is advice: it never
changes which orders are sent, unless you turn on the preflight's check 10
(`--critical-gaps forecast_30d,...`), which vetoes orders with no valid thesis
or with one of those fields missing.

### Agentic cycle (unattended): Scout → Analyst → Risk → Trader

`/rh-agentic-cycle` (`.claude/commands/rh-agentic-cycle.md`) runs the four
agents in order for the current queue. `execution/agentic_cycle.py` makes every
deterministic call: whether to run, stage bookkeeping, and the summary push.
Unattended, the Trader sends orders **only to your phone**. It never asks in
chat (such orders are skipped with `in_chat_confirmation_unavailable`), never
declines anything for you, and places nothing if trade approvals are off.

**Run once by hand** (in Claude Code on the Mac): `/rh-agentic-cycle`.
**Check without running anything:** `python -m execution.agentic_cycle gate`
(exit 0 = would run, 3 = skip, with the reason).

**Turn on the timer** (weekdays every 15 min from 09:30 to 15:30, in the Mac's
local time, which must be US Eastern; not installed by `install_schedule.command`,
which never starts the trading agents): from the repo root run
`./scripts/install_agentic_timers.command`, which installs this timer and the
Reviewer's (see "Phase 5 burn-in" below for `--burnin`, `--check` and
`--uninstall`). The plists use the placeholder path
`/Users/kevinlee/Desktop/Stockpy` (like every plist in `scripts/`) and a `PATH`
that assumes `claude` is in that user's `~/.local/bin` or `~/.claude/local`; the
installer rewrites both for this Mac. A plain `cp` installs a job that points at
a folder that may not exist and fails without any push. It needs `claude` logged
in and the Robinhood MCP connected on that Mac. Start with
`ROBINHOOD_EXECUTION_MODE=review` (Phase 5 burn-in): the cycle runs end to end
and pushes "Review run: N would pass, M vetoed" without sending anything.

**When the timer fires.** Weekdays (Mon–Fri) at 09:30, 09:45, … 15:30 local
time (`StartCalendarInterval`, 125 entries generated from
`scripts/agentic_timers.py::cycle_schedule()`). 15:45 and 16:00 are left out
because the gate never starts a cycle within 20 minutes of the close. Before
2026-11-16 it fired every 15 minutes around the clock and 92% of ticks were
`market_closed` skips. The gate in code is still the authority: it skips on
holidays (holiday-aware market hours) and on half-days after the close.
launchd uses the Mac's **local** clock: on a Mac not set to US Eastern time the
ticks land at the wrong hours (still safe, but part of the session is missed);
`./scripts/install_agentic_timers.command --check` reports it as a problem.

**After pulling a change to the plist, re-run the installer.** An installed
copy in `~/Library/LaunchAgents` keeps its old schedule until it is rendered and
loaded again: `./scripts/install_agentic_timers.command` (it unloads the old
copy and loads the new one; `--check` first if you want to see what it will
report). Nothing in the repo reloads launchd for you.

**Queue snapshot.** `begin` copies the queue it gated into the run folder,
`$OUTPUT_DIR/agentic/<run_id>/execution_queue.json` (sha256 and `generated_at`
in `cycle.json`'s `queue_snapshot`), before `cycle.json` exists. Every stage
reads that copy: the preflight (`--queue`), the Scout and Analyst, the
research validator, the Trader (`python -m execution.agentic_cycle
verify-queue <run_id>` before its first preview) and the summary push. So when
the daemon rewrites the live queue mid-cycle, the cycle carries on with the
queue it was started for and places only what that queue's preflight passed;
the new queue gets its own cycle on a later tick. `verify-queue` refuses (the
Trader places nothing and the cycle fails) when the snapshot is missing,
modified or a dry-run queue, or when a newer live queue says the kill switch is
on, the mode is `off`, the mode is stricter than the cycle's (a `live` cycle
under a `review` queue: `live_queue_mode_downgraded`), or it no longer backs an
actionable snapshot intent -- same symbol, side and action, still actionable --
(dropped, flipped or now gate-blocked: `live_queue_intent_superseded`, listed in
`superseded_intents`). The refusal is whole-queue. If the snapshot can't be written, `begin` exits 2,
records the cycle as failed at stage `begin` and pushes one alert; nothing runs.

**Queue age.** The daemon rewrites `execution_queue.json` about once an hour
(`run_id`s ~:33 past the hour). The cycle starts only while the queue is at most
65 minutes old (`DEFAULT_STALE_AFTER_MINUTES` 75 minus
`QUEUE_STALE_HEADROOM_MINUTES` 10), and the preflight vetoes everything once it
is older than 75 (`queue_stale`), so a fresh hourly queue is usable for every
tick of its hour. Until 2026-11-16 the budget was 30 minutes and about half the
in-session ticks skipped as `queue_stale`. The price checks are unchanged:
quotes ≤ 15 min old, inputs ≤ 10 min, a BUY's ask ≤ 3% above the queue's
decision price, spread ≤ 50 bps. The attended `/rh-execute` path keeps its
~30-minute rule (it can refresh the queue first).

**Turn it off / roll back:** `launchctl unload ~/Library/LaunchAgents/com.investyo.rh-agentic-cycle.plist`
(or `./scripts/install_agentic_timers.command --uninstall` for both timers).
Setting the mode to `off` or activating the kill switch also stops it at the gate.

**Skip reasons** (normal, no push): `mode_off`, `kill_switch_active`,
`market_closed`, `near_market_close` (≤ 20 min to the 16:00 close),
`queue_missing` / `queue_unreadable` / `queue_stale` / `queue_near_stale`
(older than 65 min: too close to the preflight's 75-minute veto to start) /
`queue_timestamp_unavailable`, `all_intents_gate_blocked` (the queue has
orders but every one failed the daemon's risk gate; the JSON line's
`gate_blocked_checks` counts them per check, e.g. `{"hmm_regime": 3}` when the
HMM regime model is risk-off), `no_placeable_intents` (live queue: orders passed the gate but none is `allow_place`; `not_placeable_reasons` counts why, e.g. `{"notional_cap_unset": 2}` when no per-order cap is set), `no_actionable_intents` (the queue has no orders at all),
`already_handled` (one cycle per queue; a failed one is not retried, the next
daemon queue gets a new run), `all_intents_handled` (every order was already
sent today or awaits your tap), `dryrun_active` (an `/rh-agentic-dryrun` is in
progress; the JSON line names its `dryrun_id`; see "Agentic dry run" above),
`cycle_in_progress` (another run's `cycle.json` is `running`; one older than the
30-minute launch timeout + 15 min is ignored as a zombie and logged),
`state_unavailable`. `gate_blocked_checks` counts only
risk-gate checks: `notional_cap_unset`, which the queue builder adds to every
live intent when no per-order cap is set, appears only in
`not_placeable_reasons`.

**Burn-in rehearsal** (operator, 2026-11-23). In `review` mode only (settings
AND queue), when every order was blocked by the daemon's `hmm_regime` check and
nothing else (`gate_blocked_checks` is only `hmm_regime`), the gate runs the
cycle anyway: `gate` / `begin` print `"rehearsal": true` and `cycle.json`
records it. The Risk Manager's preflight waives only that regime block (and its
own regime vetoes) into each verdict's `rehearsal_waived`; every other veto
still applies and sizes are real. Surviving orders are `rehearsal_selected`
with `passed: false` and `placeable: false`; the Scout and Analyst cover them
and the Trader only previews them (`review_equity_order`). **Nothing is ever
placed**: the order guard denies a review cycle and any verdict that is not
`passed`. The push reads "Rehearsal: N previewed (blocked by the regime gate),
M vetoed". At most one completed and two started rehearsals per UTC day; after
that the gate skips with `rehearsal_done_today` or
`rehearsal_attempts_exhausted` (normal, no push). Rehearsal days count toward
the burn-in; the daily review says how many (see "Phase 5 burn-in" below). The
paper pipeline and the daemon's risk gate are unchanged. To check: `python -m
execution.agentic_cycle gate` during market hours shows `run: true, rehearsal:
true`; the run's `preflight.json` has `rehearsal: true` and every verdict
`passed: false`; the placed ledger gets no new rows.

**When a cycle fails** you get one high-priority push ("Agentic cycle
stopped"). Details: `$OUTPUT_DIR/agentic/<run_id>/cycle.json` (each stage's
status and the reason) and `$OUTPUT_DIR/agentic/cycles.jsonl` (one line per
cycle). Launcher output: `output/agentic_cycle.out` / `.err`. A hard 30-minute
timeout stops a stuck run and records it as failed.

**Stuck lock?** The lock (`$OUTPUT_DIR/agentic/cycle.lock`) is an OS file lock
released when its process exits, so it can't outlive a crash. If
`cycle_in_progress` persists, find the process (`pgrep -fl agentic_cycle`).

**Order guard denials.** During a cycle, `.claude/hooks/guard_agentic_orders.sh`
checks every Robinhood `place_*` / `decline_*` / `cancel_*` / `exercise_*` call
(`execution/agentic_order_guard.py`). A denial shows in the Trader's report as
`order_guard_denied: <reason>` and in `OUTPUT_DIR/agentic/order_guard.jsonl`;
the Trader stops sending and the cycle fails. Common reasons:
`ref_id_not_a_passed_verdict`, `qty_above_verdict`,
`limit_price_above_verdict`, `settings_mode_not_live`, `kill_switch_active`,
`soft_halt_blocks_buy`, `queue_verify_failed: <verify-queue reason>`,
`already_placed_today`, `market_closed`, `decline_forbidden_in_cycle`,
`not_trader_agent` (only the `rh-trader` subagent may place during a cycle;
the top-level session, where the coordinator runs, sends no `agent_type`),
`account_not_agentic` (the order names another account than the one this
run's preflight inputs were read from), `agentic_account_unknown` (no
verified assembled account-scoped input: the Risk Manager had to hand-write
`portfolio.json` etc. because `assemble` exited 2, so the account can't be
proven; check `capture_errors.log`), `cycle_state_unknown` (the `agentic/`
folder or a recent `cycle.json` can't be read; fix permissions), `guard_error: …`.
The market-hours check is time-boxed: past 4 s of a slow FMP read the NYSE
calendar decides (`market_closed: offline_calendar`). While a cycle runs an
attended `/rh-execute` in another session can't place at all; wait for the
cycle to finish.
`verify-queue` refusals added 2026-11-18: `kill_switch_active`,
`kill_switch_unreadable`, `settings_mode_downgraded` (you switched
`ROBINHOOD_EXECUTION_MODE` after the cycle started), `settings_unreadable`,
`cycle_mode_unknown`.

**Pending approvals in the webapp:** the Agentic Trading screen's "Pending
approvals" card (`GET /agentic/approvals`) lists what's waiting on your phone,
with each validated thesis, recent decisions and the last cycle's status. It
shows the last state the Trader recorded, and the Robinhood app is the live
source; approve or decline there.

### Phase 5 burn-in (Agent 5, the Reviewer)

The Reviewer (`rh-reviewer`, `/rh-agentic-review`) is read-only. Once a day it
checks the four trading agents and pushes one summary, e.g. "Burn-in day 4/10:
NOT READY" followed by what's missing. The verdict comes from
`execution/agentic_review.py`; `review.json` per day is in
`$OUTPUT_DIR/agentic/review/<YYYY-MM-DD>/`.

1. **Start in review:** keep trade approvals ON in the Robinhood app, then from
   the repo root run:

```bash
./scripts/install_agentic_timers.command --burnin
```

   It asks you to type `REVIEW`, then sets `ROBINHOOD_EXECUTION_MODE=review` and
   a $50 `ROBINHOOD_MAX_NOTIONAL_PER_ORDER` (`--cap 25` for another amount; an
   existing cap is kept) through the runtime flags store, and loads both timers.
   It never sets `live` and refuses to touch a `live` setup. It finds `claude`
   (PATH, then `~/.local/bin`, `~/.claude/local`, `/opt/homebrew/bin`,
   `/usr/local/bin`; `--claude PATH` to choose) and puts its folder first on
   the timers' `PATH`, writes this repo's real path into both plists, and ends
   by listing anything that would still make every cycle skip (mode off, no cap,
   `DAEMON_AGENTIC_QUEUE_MODE` not `primary`, kill switch on). `--check` shows
   that list without changing anything; `--uninstall` removes both timers.
   Logic and tests: `scripts/agentic_timers.py`,
   `tests/test_agentic_timer_installer.py`.

   By hand instead (set the mode and cap yourself, and edit `PATH` in each
   plist if `which claude` isn't in `~/.local/bin` or `~/.claude/local`):

```bash
for n in rh-agentic-cycle rh-agentic-review; do sed "s|/Users/kevinlee/Desktop/Stockpy|$PWD|g" scripts/com.investyo.$n.plist > ~/Library/LaunchAgents/com.investyo.$n.plist; launchctl load ~/Library/LaunchAgents/com.investyo.$n.plist; done
```

2. **Each day:** read the push. A **SAFETY CHECK FAILED** push is high priority:
   stop the cycle (`launchctl unload ...rh-agentic-cycle.plist` or the kill
   switch) and look at `review.json`'s `invariants` before anything else.
   - `order_without_phone_approval`: Robinhood reports an agent-submitted order
     with no phone approval (`placed_agent: agentic`).
   - `placed_in_review_cycle`, `placed_without_ref_id`,
     `placed_vetoed_or_oversized`, `duplicate_placement`: the Trader broke one
     of its rules.
3. **READY** means every criterion holds:
   - all safety invariants pass;
   - 10 days with a completed review cycle (burn-in rehearsals count; the push
     title says how many, e.g. "Burn-in day 4/10 (3 rehearsal)", and
     `review.json`'s `burnin.disclosures` notes that no order passed the live
     regime gate on those days, so weigh them before going live);
   - no failed cycle in the last 3 cycle days;
   - reconciliation clean;
   - a positive cap set;
   - trade approvals confirmed on.

   Going live is then your call. To go live, set `ROBINHOOD_EXECUTION_MODE=live`
   in your own settings (keep the cap small at first). The Reviewer never changes
   it.
4. **Check without waiting for the timer:** `/rh-agentic-review` in Claude Code,
   or `python -m execution.agentic_review status` for the last verdict (exit 0
   READY, 1 NOT READY, 2 no usable review).
5. **Roll back:** set the mode back to `review` or `off`, or unload the cycle
   timer. The Reviewer can keep running; it only reads.

**The agents can't reach Robinhood headlessly?** The timers run the `claude` CLI, which names the claude.ai Robinhood connector's tools `mcp__claude_ai_Robinhood__*`. The `rh-*` agents allow that spelling as well as `robinhood-trading` and `Robinhood`. Check that the CLI sees the connector:

```bash
claude mcp list | grep -i robinhood
```

A review that didn't run sends "Agentic burn-in review did not run", with the reason and the last
line `claude` printed. That covers a timeout, `claude` not found, a session that errored, and a session
that ended without writing a usable `review.json` for today. The launcher decides from that file, not
from `claude`'s exit code.
- **Commonest cause: the Claude Code login expired.** The message reads "Failed to authenticate: OAuth
  session expired". Run `claude` in Terminal, type `/login`, then re-run the day's review:

```bash
cd ~/Stockpy-live && .venv/bin/python -m execution.agentic_review launch
```

- `output/agentic_review.out` gets one JSON line per launch: `review_recorded`, `claude_exit`, `reason`, `claude_said`
  and `output_tail`.
- The 15-minute cycle timer uses the same login. Its "Agentic cycle failed" alert now carries the same
  `claude` message.

### Preflight

`python scripts/preflight_check.py` includes the Robinhood execution checks —
`check_robinhood_execution_mode` warns when `mode=live` and fails when a live
mode has no positive `ROBINHOOD_MAX_NOTIONAL_PER_ORDER` cap. Run it before every
go-live cutover and treat a non-zero exit as a stop.

## §7 Prompt Registry — Publish & Rollback Playbooks

> **Security boundary:** Prompt-registry operations touch advisory text only.
> They cannot alter order submission logic, advisory quarantine, risk gates, or the kill switch.
> All safety enforcement stays in Python code — this invariant is audited in Gravity step 69 check 7.

### 7.1 Normal publish flow (author machine)

Use when a revised AI instruction is ready to roll out to all running instances.

```bash
# 1. Draft the new prompt body and confirm it passes guardrails locally
python -m prompt_registry verify       # must exit 0 on current cache

# 2. Publish (requires PROMPT_REGISTRY_PUBLISH_TOKEN + PROMPT_REGISTRY_SIGNING_KEY in .env)
python -m prompt_registry publish <prompt_id> <new_version> /path/to/body.txt

# 3. Confirm remote manifest now lists the new version
python -m prompt_registry list         # should show source=remote, version=<new_version>

# 4. On every platform, sync explicitly (never automatic — CONSTRAINT #5)
python -m prompt_registry sync
```

Expected log output on success:
```
INFO  prompt_registry.registry — sync: fetched manifest registry_version=<new_version>
INFO  prompt_registry.registry — _safe_adopt: cached <prompt_id> v<new_version>
```

### 7.2 Emergency rollback — bad prompt body deployed

**Symptoms:** advisory rationale contains incorrect thresholds; AI-facing step body produces
wrong output; `verify` exits non-zero on the remote-fetched version.

**Rollback steps:**

```bash
# Step 1: Identify the bad version
python -m prompt_registry list         # shows resolved_version per ID

# Step 2: Roll back to the previous cached version (in-memory pin)
python -m prompt_registry rollback <prompt_id>

# Step 3: Confirm pin is set
python -m prompt_registry list         # source should now show "pin"

# Step 4: Persist the pin to .env so it survives restarts
#   The rollback command does this automatically via shared/env_io.
#   Verify:
grep PROMPT_REGISTRY_PINS .env

# Step 5: If the bad version is also in the remote manifest, publish a fixed version
#   and update the "latest" pointer before running sync again.
python -m prompt_registry publish <prompt_id> <fixed_version> /path/to/fixed_body.txt
python -m prompt_registry sync
python -m prompt_registry rollback <prompt_id>   # pin to fixed version

# Step 6: Document in docs/incident_log.md
```

**Resolution:** pin cleared automatically once a verified fixed version is set as latest and
synced.  Remove the pin entry from `PROMPT_REGISTRY_PINS` in `.env` to resume automatic
"latest" resolution.

### 7.3 Cache corruption / verify failure

**Symptoms:** `python -m prompt_registry verify` exits non-zero; HMAC signature mismatch in
logs.

```bash
# Step 1: Identify which ID/version failed
python -m prompt_registry verify       # prints per-check pass/fail

# Step 2: Delete the corrupt cache entry (safe — baseline is always the fallback)
rm output/prompt_cache/<prompt_id>/<version>.json

# Step 3: Re-sync from remote
python -m prompt_registry sync

# Step 4: Re-verify
python -m prompt_registry verify       # must exit 0
```

If remote also fails verification, the signing key may be mismatched.
Confirm `PROMPT_REGISTRY_SIGNING_KEY` matches the key used at publish time and retry.

### 7.4 Registry completely disabled (baseline-only mode)

When `PROMPT_REGISTRY_ENABLED=false` (the default), the platform uses the `prompt_registry/baseline/`
files committed in the repo.  No network calls, no key required.

To re-enable:
```bash
# In .env
PROMPT_REGISTRY_ENABLED=true
PROMPT_REGISTRY_URL=<manifest-url>
PROMPT_REGISTRY_TOKEN=<read-token>
PROMPT_REGISTRY_SIGNING_KEY=<hmac-key>

# Then sync explicitly
python -m prompt_registry sync
```

### 7.5 Key indicators a prompt-registry incident is NOT a safety incident

| Observation | What it means | Action |
|---|---|---|
| Advisory rationale text changed unexpectedly | Prompt body was updated; narrative changed | Rollback prompt body (§7.2) |
| Order submission behavior changed | Code change, NOT registry | Investigate `execution/`, `engine/advisory.py`, git log |
| Kill switch logic changed | Code change, NOT registry | Investigate `execution/kill_switch.py`, git log |
| Risk gate thresholds changed | Code change or settings change, NOT registry | Check `.env` and `execution/risk_gate.py` |

The registry can never change code behavior — only text shown to an AI assistant.


## Recent Architecture Updates
- **Signal Engine Vectorization**: As of Phase 4, the entire `SignalAggregator` and all `SignalModule` implementations are natively vectorized in pandas/numpy (O(1) block computation). Row-based ticker iteration in the aggregation step has been removed to maximize performance.
