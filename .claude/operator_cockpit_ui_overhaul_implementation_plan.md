# Operator Cockpit & UI Overhaul — Implementation Plan

Branch: `callingallships/modest-bell-m2yzcc` (session-assigned). One PR per phase, merged after
local verification, branch restarted from `origin/main` between phases.
Freeze status: operator approved A+B, then C, then D on 2026-11-18 (new home layout,
`GET /readiness`, nav reorganization and the Phase D read routes). Nothing here changes trading
behavior: every backend addition is a read-only route on the fail-open read tier, except the
already-existing `PUT /interval` (command tier, unchanged) that Phase D only wires into the UI.

Source: four survey reports (2026-11-18): endpoint gap, nav/stale audit, no-UI capabilities, and
operator workflow fit.

## Guiding rules (apply to every phase)
- CONSTRAINT #4: every new tile renders "unavailable — <reason>" for a missing value, never `0`,
  `—`-as-zero, or a placeholder. Mock fixtures include at least one degraded/unavailable shape.
- CONSTRAINT #6: new routes never raise or 500. Each sub-read degrades on its own (graduated
  degrade, not all-or-nothing).
- Single source of truth: `/readiness` reuses `scripts/feature_freeze_status.py` and
  `scripts/track_record_status.py` functions. It never re-implements the count, the exclusions or
  the gate.
- `client.ts` and `mock.ts` stay in parity (typecheck gate + `api-parity-reviewer` agent).
- Help: every new or renamed screen gets a `TAB_HELP` entry. Thresholds come from live
  `/thresholds` or the payload, never literals.

---

## Phase 1 — A (truth pass) + B (operator cockpit home)  → PR 1

### A. Truth pass (agent: A-cleanup, Sonnet)
1. Stale copy and fixtures:
   - rename the "Options & Market Analytics" auto-refresh category to "Market data & analytics"
     (`SettingsData.tsx:1071-1073`, `AutoRefreshContext.tsx`), with a migration of the
     localStorage key so a saved preference survives;
   - `ForecastBackfillScreen.tsx:138` subtitle;
   - the CNN-LSTM mentions in `help/helpContent.ts:102,198` and in the mock forecast-model
     fixtures, after checking against the live backend's actual model list;
   - the mock `daily_report.html` report fixture;
   - the mock "Options Desk" settings domain and `OPTIONS_RISK_FREE_RATE` row, after checking
     whether live `/settings/reference` still emits them;
   - user-visible "Streamlit" strings (`UniverseCoverage.tsx:25`).
2. Missing `TAB_HELP` entries: `pilots-manager`, `strategy-report-card`, `forecast-backfill`,
   `settings-strategy`, `settings-ai`.
3. Shared `Loading`/`ErrorState`/`EmptyState` for PilotsManager and the settings sub-screens that
   have none.
4. Move the Liquidate/Rebalance buttons off the home screen to Portfolio, behind the same modal.
   Nothing is deleted.
- Nav/hub consistency is deliberately NOT done here. Phase C replaces the taxonomy, so fixing it
  twice would be wasted work.

### B1. Backend: readiness + queue mode (agent: B-backend, Opus)
- New `pilots/readiness.py`, dependency-light (lazy imports inside functions; nothing heavy at
  module import; the AST guard in `tests/test_pilots_strategy_matrix.py`'s style applies):
  - `freeze_status()`: calls `feature_freeze_status.summarize` + `pipeline_owned` +
    `collect_quality` exactly as `main()` does (read-only store, DB marks, no network). It returns
    the same dict as `--json` plus `available: bool` and `reason`. Any failure gives
    `{available: false, reason}`.
  - `track_record()`: returns `track_record_status.build_status(settings.OUTPUT_DIR)`, wrapped the
    same way.
  - `readiness()`: `{generated_at, freeze, track_record}`, where each block degrades independently.
- `GET /readiness` in `api/pilots_api.py`, read tier, never 500s.
- `GET /agentic/status` gains an additive `queue_mode` field (`settings.DAEMON_AGENTIC_QUEUE_MODE`,
  `off|shadow|primary`).
- Tests: `tests/test_pilots_readiness.py`:
  - count and exclusion parity with the script on a seeded temp DB;
  - DB-missing gives `available:false` with no raise;
  - the quality-block failure does not affect the gate;
  - the route returns 200 when both sources fail;
  - `queue_mode` is present.
  - Uses the existing root-conftest DB isolation (`_isolate_paper_and_transactions_db_in_tests`).
- Webapp: `ReadinessResponse` type, `api.getReadiness()` live + mock, with mock fixtures for both
  frozen (n=7/30) and unavailable states. `AgenticStatus.queue_mode`.

### B2. Frontend: operator widgets + cockpit home (agent: B-frontend, Opus)
- New widget components in `webapp/src/components/cockpit/`:
  - `SystemHealthWidget`: daemon alive/idle/running and last run (`/automation/status`), kill
    switch, heartbeat (respecting `heartbeat_note`; null is not "down"), queue mode, queue age and
    staleness (`/agentic/status`). It shows an explicit **all-clear** only when every input is
    known and healthy. An unknown input shows "unknown", never green.
  - `NeedsAttentionWidget`: the attention items themselves (`deriveAttentionItems`, not only a
    count), plus pending/unconfirmed phone approvals (`/agentic/approvals`), plus a stale queue,
    plus daemon offline, plus kill switch active. Each row links to its screen.
  - `TodayDecisionsWidget`: today's decisions (`getDecisions`) and queue intents, grouped
    new / vetoed / placed. Uses the ET date boundary, matching how the backend computes "today".
  - `FreezeProgressWidget`: N/min (target) closed main_pipeline trades, excluded trades with
    reasons, win rate and P&L (labelled low-sample when n < 10), and the burn-in day count from
    `/agentic/approvals.burnin`. Track-record gate days.
- Register all four in `widgetRegistry.tsx` / `CustomViewWidgets` (with a `loadFromStorage`
  migration that defaults the new keys to false for saved views), so they are usable in custom
  views.
- `Dashboard.tsx` becomes the **Today** cockpit: these four widgets on top. The existing portfolio
  summary, equity curve and activity feed stay below (they were not removed). Top Pilots and the
  compare flow move to the Pilots marketplace, which already has its own.
- "Set as home": `customViews.ts` gains `homeSlug` (persisted, synced like views). `/` renders
  that custom view when it is set and still exists, otherwise the Today cockpit. Toggled from
  `CustomView.tsx`, and it is reversible.
- Tests: a vitest file per widget covering healthy, degraded/unknown and empty; Dashboard
  integration; the home-slug fallback when the view is deleted.

### Phase 1 verification
`npm run --prefix webapp typecheck`, `npx vitest run`, `pytest tests/test_pilots_readiness.py
tests/test_pilots_api.py`, `make local-ci ARGS="--profile quick"`, then `/verify-webapp` in mock
mode (Playwright screenshots of `/` at desktop and phone width, with the console free of errors),
then the `api-parity-reviewer` agent.

---

## Phase 2 — C (workflow navigation)  → PR 2
Agents: C-nav (Opus, cross-cutting routing/state) and C-tests (Sonnet).
- Sections: **Today** (`/`), **Trade**, **Strategies**, **Research**, **System**. The new map:
  - Trade: Agent, Live Trade Approvals, Paper Broker, Trade History, Retrospective, Attribution,
    Commands, Portfolio.
  - Strategies (new hub `/strategies`, tabbed): Health, Report Card, Insights, Matrix, Calibration.
  - Research: Pilots (with Pilots Manager folded in as a tab), Compare, Models/Forecasts (tabbed;
    Backfill is a tab), Signals, Sentiment, Sectors, Search Attention, Data Explorer, Symbol
    Screener.
  - System: Mission Control, Pipeline, Console, Universe, Reports, Create Data App, Help,
    Settings.
- Navigation becomes one data source: hub pages render from `NAV_ITEMS` filtered by section, so
  the nav and the hubs can never disagree again (this fixes the taxonomy drift structurally).
- Every old path keeps working via `<Navigate replace>` redirects. Deep links and bookmarks
  survive.
- Settings rail lists every settings destination (grouped), so none of them is card-only.
- Mobile: primary bar = Today, Trade, Strategies, Research, More (System). Consistent lucide icons.
  No duplicate icons.
- Tests: route redirect table test; "every NAV_ITEMS entry appears on its hub"; "every settings
  route is in the rail"; mobile nav reachability.

## Phase 3 — D (surface hidden capabilities)  → PR 3 (D1) and PR 4 (D2)
- **D1, wire existing routes** (agent: D-wire, Sonnet):
  - `/data/account` becomes the Robinhood account snapshot with an as-of age on Portfolio;
  - `/pilots/{id}/trades` becomes the trade trail on PilotDetail;
  - `/metrics/models/comparison` becomes a Models comparison tab that shows the stand-in flags;
  - `/metrics/signals/registry` becomes the signal weights table on Signals;
  - `PUT /interval` becomes a "live cadence (until restart)" control on Pipeline, command tier,
    with confirmation;
  - `/thresholds` becomes a visible "Gates & limits" panel on Strategies;
  - `/system/cron-status` goes on Mission Control.
- **D2, new read-only routes** (agent: D-routes, Opus), each wrapping the function the MCP tool
  already calls (`investyo_mcp_server.py`). No new math.
  - `GET /risk/var-es` + a Portfolio risk card;
  - `GET /models/drift` + a Models drift tab;
  - `GET /data-integrity` (PIT coverage + last lookahead/PIT audit result; no on-demand probe) +
    a Mission Control card;
  - `GET /regime/detail` (HMM state, probabilities, veto rationale) + the regime card;
  - `GET /agentic/holdings` (`execution/agentic_holdings.py`, with the 96 h staleness surfaced) +
    an Agent tab;
  - `GET /readiness/preflight` (structured `preflight_check --json` from the last run's file; it
    runs nothing) + a checklist on the freeze widget.
- Each D2 route gets a test file and degraded mock fixtures. A full `make local-ci` before merge.

## Documentation step (part of every phase)
- `docs/architecture/webapp-and-gui.md`: cockpit widgets, home slug, new nav map (Phase 2).
- `docs/architecture/observability-and-apis.md`: `/readiness`, `queue_mode`, the D2 routes.
- `docs/HOW_TO_GUIDE.md`: a "Today cockpit" section (plus `shared/help_content.py` anchors if
  referenced).
- `docs/architecture/testing.md`: new test files.
- `docs/RUNBOOK.md` §3.16: note that freeze progress is visible on Today (the CLI stays
  canonical).
- CLAUDE.md is touched only if a rule or command changes (none expected).
- Walkthrough and task files: `.claude/operator_cockpit_ui_overhaul_{task,walkthrough}.md`.

## Agent roster (max 7; Opus only for complex work)
| # | Agent | Phase | Model |
|---|---|---|---|
| 1 | A-cleanup | 1 | Sonnet |
| 2 | B-backend (readiness route) | 1 | Opus |
| 3 | B-frontend (cockpit widgets/home) | 1 | Opus |
| 4 | C-nav (taxonomy + hubs + redirects) | 2 | Opus |
| 5 | C-tests / D-wire | 2–3 | Sonnet |
| 6 | D-routes (new read routes) | 3 | Opus |
| 7 | Reviewer (api-parity-reviewer + honesty-auditor) | each phase | Sonnet |
| — | Fable advisor: plan review and hard design calls | as needed | Fable |

## Revisions after advisor (Fable) review — these override the sections above
1. **`track_record_status.py:66` runs `bootstrap()` at import.**
   - Outside pytest, that would `sys.exit` into a venv re-exec of the API server
     (`_bootstrap.py:122`).
   - Move the call under `__main__`, following the `daily_briefing.py` pattern, before any API
     process imports the module.
   - Readiness uses only `compute_gate_status(_read_paper_trading_start_date())`, not
     `build_status()`. `build_status()` pulls evaluation_engine and a writable `TransactionsStore`
     through calibration.
2. **A missing `paper_closed_trades` table must be reported as unavailable.**
   - A readonly store returns `[]` when the table is missing (`paper_account_store.py:2303`).
   - `readiness.py` checks for the table itself and returns `available:false`. It never reports
     `0/30`.
3. **Freeze logic gets one shared entry point.**
   - Extract `collect_status(min_trades, live_quotes=False)` in `feature_freeze_status.py`.
     `main()` and `readiness` both call it.
   - The CLI output must stay byte-identical, and its existing tests stay green.
4. **AST guard.** Add a `readiness` allowlist block in `tests/test_pilots_strategy_matrix.py`, in
   the same pattern as `scoring`.
5. **The queue-mode field is named `daemon_queue_mode`, not `queue_mode`.**
   - `mode` and `queue.mode` already exist on the payload.
   - It is documented as this API process's setting; a running daemon may differ.
6. **`SystemHealthWidget` treats a missing queue file as unknown.** When `queue.generated_at ===
   null`, the queue state is unknown, not healthy.
7. **`TodayDecisionsWidget` uses the data's real categories.**
   - It groups `/decisions` by real `action_taken` (`acted|passed|modified`).
   - Vetoed and placed counts come only from queue-intent status.
   - The day boundary is UTC, labelled "today (UTC)", to match `shared/agentic_approvals.py`.
8. **Custom-view storage.**
   - No storage migration is needed: `sanitizeWidgets` already defaults missing keys.
   - Update both `ALL_WIDGET_KEYS` lists and the tests that assert 8 keys.
   - `homeSlug` gets its own key, `stockpy.custom-views.home:v1`, with its own storage listener.
     Sync is cross-tab only.
9. **Share fetches.** One `useCockpitData` hook polls `/automation/status`, `/agentic/status` and
   `/agentic/approvals` once for all widgets.
10. **Sequencing.**
    - Step 1, in parallel: A-cleanup (webapp copy, help and stale mock fixtures; NOT Dashboard)
      and B-backend (Python only).
    - Step 2: the lead lands the types/client/mock contract.
    - Step 3: B-frontend (widgets, Dashboard, homeSlug, and the Liquidate/Rebalance move), which
      never edits `types.ts`, `client.ts` or `mock.ts`.
11. **Phase C splits into two PRs.**
    - C1: data-driven hubs, sections and the redirect table.
    - C2: tab folds (the Strategies hub, Pilots Manager, Backfill).
12. **Phase D.**
    - `PUT /interval` is in the operator's approved scope ("C and D"). It stays command-tier with
      typed confirmation.
    - `/risk/var-es` and `/models/drift` ship only if they read persisted artifacts. If they would
      compute on request, defer them and record why.
    - `/regime/detail` folds into an existing regime payload if one exists.
    - Check each D2 wrapper's import weight against `tests/test_pilots_api.py:1981`.

## Phase D feasibility findings (2026-11-18 research pass) — override Phase 3 above
- **Fixed now (bug, in PR 1):** `GET /data/account` called `fetch_account_snapshot(force=False)`
  without `allow_live_fetch=False`. With `ROBINHOOD_AUTO_REFRESH_ENABLED` and a stale snapshot,
  a page read could start a device-approval login. It now uses the cache only, and a regression
  test pins this.
- **D1 changes:**
  - DROP `/metrics/models/comparison`: it is a stub returning
    `{"data": [], "is_synthetic": true}`.
  - DROP `PUT /interval`: it needs `ORCHESTRATOR_DAEMON_TOKEN` on the Control API origin, and the
    webapp already uses `PUT /automation/schedule/interval`.
  - `/system/cron-status` is already wired via `client.ts:656`. Only render it if it isn't
    rendered yet.
  - KEEP `/data/account` (now login-safe), `/pilots/{id}/trades` and `/metrics/signals/registry`.
    The registry is on the metrics origin (8604); it degrades honestly when that API isn't
    running.
- **D2 decisions:**
  - `/risk/var-es`: SHIP-WITH-CACHE using `HistoricalStore(readonly=True)`, never the fetching
    path, with a short TTL.
  - Model drift: FOLD. It is already in `/observability/summary`.`forecast_skill_by_symbol`
    (`decay_pct`, `decay_reason`), so only render it (Models tab).
  - Regime detail: FOLD. It is already in `/observability/summary`.`regime`
    (`hmm_risk_on_probability`, etc.), so render what's missing on the regime card.
  - PIT coverage: SHIP `GET /validation/pit-coverage` (readonly `GROUP BY`).
  - PIT audit: SHIP `GET /validation/pit-audit?symbol=&date=` (an offline single-row read).
  - Lookahead check: DEFER. It inserts and deletes a fake row in the live DB, so it cannot be a
    GET.
  - Agentic holdings: SHIP `GET /agentic/holdings`, reading the JSON with `fetched_at`,
    `age_hours` and `stale` (96 h).
  - Structured preflight: DEFER. No run persists `--json`; the job log is text and truncated per
    run. Revisit only if the daemon persists a JSON result.
- The import guard (`tests/test_pilots_api.py:1938`) forbids only engine modules
  (`processing_engine`, `strategy_engine`, …), even when imported lazily. pandas, scipy and
  `validation.*` are allowed.

## Risks
- Parallel agents editing `types.ts`, `client.ts` and `mock.ts`. Mitigation: B-backend owns those
  files in Phase 1. B-frontend codes against the contract in this plan and rebases on it. A-cleanup
  touches only the mock fixture lines listed.
- A "today" boundary mismatch (UTC vs ET). Use the backend's own timestamps and the ET date
  consistently, and say which in the UI.
- The home slug pointing at a deleted view. Fall back to the cockpit (tested).
