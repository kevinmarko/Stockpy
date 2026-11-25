# Pilots PWA loading performance — measurements (2026-11-25)

Branch `perf-webapp-loading`. All numbers measured in this run on the operator's Mac
(vite 8.3.8 / rolldown, `npx vite build` in `webapp/`).

## 1. Baseline build (before any change)

| Chunk | Raw | Gzip |
|---|---:|---:|
| `index-*.js` (all app code + most npm deps) | 1,997.75 kB | 540.57 kB |
| `vendor-charts-*.js` (recharts + d3) | 475.61 kB | 131.32 kB |
| `vendor-react-*.js` | 233.38 kB | 76.13 kB |
| `workbox-window.prod.es5-*.js` | 5.65 kB | 2.20 kB |
| `rolldown-runtime-*.js` | 0.72 kB | 0.42 kB |
| `index-*.css` | 28.43 kB | 6.74 kB |
| `index.html` | 1.48 kB | 0.72 kB |

PWA precache: 16 entries, 2,705.70 KiB.

**Initial route bundle** = every JS chunk above (no dynamic `import()` anywhere; all 55 screens
are imported eagerly in `App.tsx`): ~2,712 kB raw / ~751 kB gzip of JS before the first paint.

### What is inside `index-*.js` (rendered bytes, pre-minify, from a temporary rolldown analysis plugin)

Total rendered 3,597 kB, of which app source 2,465 kB. Largest pieces:

- `src/api/mock.ts` — 418 kB (the offline mock API; shipped in every build because `api` is chosen
  at runtime from `config.useMock`, see §4)
- `src/help/helpContent.ts` 65 kB; screens `RuleTests` 59 kB, `Observability` 55 kB,
  `SymbolDetail` 53 kB, `SettingsData` 45 kB, `RetrospectiveJournal` 43 kB, `AgenticTrading` 41 kB,
  `PaperBroker` 40 kB, `UniverseTransparency` 35 kB, …
- npm: `motion-dom` 198 kB + `framer-motion` 81 kB (used only by `CreateDataApp`,
  `GenericSettingsEditor`, `TunableGroupCard`), `@tanstack/table-core` 142 kB + `virtual-core` 39 kB
  (`DataTable`, `RecommendedStocks`, `StrategyInsights`), `react-select` 118 kB (`TagInput`),
  markdown stack (`micromark*`, `mdast-*`, `hast-*`, `property-information`) ~200 kB
  (`AIChatInterface` only), `vaul` 55 kB (`Modal`), `lucide-react` 35 kB.

Heavy libraries on the first route (`/` → `Home` → `Dashboard`): recharts is genuinely used there
(`AccountPerformanceChart`, `PortfolioPieChart`); framer-motion, react-select, tanstack-table and
the markdown stack are not needed by the Dashboard but were in the entry chunk anyway.

## 2. API calls on first load (from the code)

App shell (every route): `GET /commands` (App), `GET /llm/status` (useSettingsAttention),
`GET /observability/summary?range=1M&horizon=30` (TopStatusBar), `GET /automation/status`
(ExecutionModeContext), `listJobs` (JobStatusContext), `GET /data/ai/models` (AIChatInterface).

`/` (Dashboard): `GET /portfolio`, `GET /portfolio/equity-curve?range=…`, `GET /alerts?limit=50`
(ActivityFeed), and via `useCockpitData`: `/automation/status`, `/observability/summary`,
`/readiness`, `/decisions`, `/agentic/status`, `/agentic/approvals`.

Duplicates: `/observability/summary` (TopStatusBar + cockpit) and `/automation/status`
(ExecutionModeContext + cockpit) are requested twice with identical paths, but `client.ts::http`
already shares identical in-flight GETs (`inflightGets`), so concurrent mounts produce one request.
**No duplicate-fetch change needed.**

## 3. Backend timing (FastAPI TestClient, offline, fixtures)

`api.pilots_api` with `LOCAL_DATA_ROOT`/`OUTPUT_DIR` pointed at a scratch dir holding
`tests/fixtures/state_snapshot.json`, socket connects to non-loopback hosts blocked, loopback
client. 4 calls each:

| Endpoint | Status | First call | Warm median | Bytes |
|---|---|---:|---:|---:|
| `/portfolio` | 404 (no portfolio in fixtures) | 7.0 ms | 1.0 ms | 64 |
| `/portfolio/equity-curve?range=1M` | 200 | 1.4 ms | 1.2 ms | 49 |
| `/alerts?limit=50` | 200 | 1.1 ms | 0.8 ms | 84 |
| `/observability/summary?range=1M&horizon=30` | 200 | 38.9 ms | 1.6 ms | 3,231 |
| `/decisions` | 200 | 3.3 ms | 1.0 ms | 2 |
| `/commands` | 200 | 2.0 ms | 1.4 ms | 36,378 |
| `/automation/status` | 200 | 14.0 ms | 2.7 ms | 781 |
| `/llm/status` | 200 | 17.9 ms | 1.0 ms | 3,777 |
| `/agentic/status` | 200 | 1.0 ms | 0.9 ms | 428 |
| `/agentic/approvals` | 200 | 31.0 ms | 1.0 ms | 215 |
| `/readiness` | 200 | 4.0 ms | 1.2 ms | 384 |

(`import api.pilots_api` itself: 1.35–2.1 s.) First-call costs are one-time lazy imports; warm
calls are ≤3 ms. On fixture-sized data **no read helper is obviously slow**, so no backend change
was made. Caveat: fixtures are small; a helper that scales with live table size would not show up
here — that needs a timing pass against the live DB (read-only), not done in this run.

## 4. Changes and after-numbers

"Initial-route JS" = the entry chunk plus every chunk it statically imports (transitively), from
rolldown's chunk graph; gzip in this column is `gzip -9` of the emitted files (vite's reporter
gzip differs by ~1%). Baseline row is vite's reporter sum, because before splitting every chunk
was initial.

| Step (commit) | Initial-route JS raw | gzip | Entry chunk raw |
|---|---:|---:|---:|
| Baseline | ~2,712 kB | ~751 kB | 1,997.75 kB |
| Route-level code splitting + lazy shell overlays + lazy CustomView in Home | 1,341 kB | 396 kB | 277 kB |
| `mock.ts` loaded only in mock mode | 1,036 kB | 309 kB | 276 kB |
| Dashboard charts lazy + rolldown `codeSplitting` groups (React out of vendor-charts) | **537 kB** | **172 kB** | 261 kB |

Final `npm run build` (largest chunks): `vendor-charts` 464.69 kB / 127.86 kB gz (no longer
initial), `mock` 310.85 / 90.93 (mock mode only, fetched on the first API call), `index` (entry)
260.74 / 83.04, `vendor-react` 225.81 / 72.26, `AIChatInterface` 178.64 / 53.65 (after first
paint), `TabbedScreens` 174.60 / 42.23. The ">500 kB chunk" warning is gone. PWA precache: 116
entries, 2,755.34 KiB (was 16 / 2,705.70: same bytes, more files, so total download for a full
precache is unchanged; what changed is what blocks first paint).

Verification each step: `npm run --prefix webapp typecheck` clean; `vitest run` 185 files /
2,421 tests passed; `npm run build` clean. No backend file changed, so no pytest was needed.
Browser check (console + visual) is left to the operator's session as instructed.

Mock mode cost: in mock mode the first API call now waits for the 91 kB-gz `mock` chunk (one
extra request); live builds never fetch it.

## 5. Looked at, not changed

- **Duplicate fetches:** none to remove: `client.ts::http` already shares identical in-flight GETs.
- **Backend read helpers:** none obviously slow. Re-timed with a scratch copy of the live
  384 kB `state_snapshot.json` (+ `execution_queue.json`): warm medians `/portfolio` 8.4 ms,
  `/portfolio/equity-curve` 18.8 ms, `/alerts` 5.2 ms, `/observability/summary` 5.0 ms,
  `/automation/status` 16.6 ms (first call 325 ms), all others ≤ 4.1 ms. `pilots/scoring.py::load_snapshot`
  is already cached on `(mtime_ns, size, inode)` and the observability summary on a snapshot key.
  cProfile: `/automation/status` time is `shared/daemon_client.get_status`/`get_latest_run`
  round trips to the Control API (live status, must stay fresh; this timing run's socket guard
  allowed loopback, so those read-only GETs reached the running daemon); equity-curve is a
  0.4 ms `account_snapshot_history` DB read plus FastAPI overhead.
- **`Modal` (vaul + radix, ~130 kB rendered, est. ~35 kB gz) in the entry chunk:** used by
  `BottomNavigation` (More sheet) and `TopStatusBar`, including the kill-switch confirmation
  modal. Deferring it would put a lazy chunk load in front of a safety control's UI; left for the
  operator to decide.
- `help/helpContent.ts` (65 kB) stays in the entry: the Dashboard's `TabGuide` needs it.
