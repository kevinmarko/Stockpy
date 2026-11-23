# Webapp refetch blanking — walkthrough

Follow-up to kevinmarko/Stockpy#1269 / #1287 (Strategy Matrix). This change applies the same fix
to every other screen that had the problem, without the trap a one-line copy would have walked into.

## Problem

`useApi` sets `loading=true` on every fetch, including a `reload()` or an auto-poll tick, while
`data` still holds the last good response. Sixteen screens rendered their content under
`!loading && !error && data`, so every refresh removed the content (leaving nothing, or a
skeleton) and then remounted it as new DOM. On polled screens (DataExplorer, Models,
SentimentDynamics, SignalBreakdown, StrategyHealth, StrategyReportCard) this happened on every
tick: focus, scroll and half-typed input were lost, and tests that held a node across a reload
could flake the way StrategyMatrix's did.

## Why not the one-liner from #1269

StrategyMatrix's fix (`!error && data`) was safe there only because its `useApi` deps are `[]`.
Several of these screens refetch on a **deps change**: `[symbol]` (DataExplorer bars and
fundamentals, SentimentDynamics, SignalBreakdown), `[horizon]` (Calibration), `[id]`
(PromptRegistry), `[target, n]` (SectorSelection). With a `data`-only gate, switching from AAPL to
NVDA would show AAPL's fundamentals under the "NVDA" heading until the new fetch landed. That is
a value presented for the wrong entity (CONSTRAINT #4).

## Fix

- `hooks/useApi.ts` records the `deps` each `data` was fetched for (`dataDeps`, set on success
  and on the offline-cache fallback, cleared on a hard error). It returns
  `refreshing = loading && data !== null && sameDeps(dataDeps, deps)`, with an element-wise
  `Object.is` compare. A deps element rebuilt every render (an object literal) never compares
  equal, so it falls back to the old behavior: safe, not wrong.
- Screen pattern: skeleton `loading && !refreshing`; content `(!loading || refreshing) && !error && data`;
  the error branch is unchanged (`useApi` clears `error` when a fetch starts and `data` on a hard error).
- Non-standard sites: Calibration `EdgeByStrategySection` (early return), SentimentDynamics VIX
  chart (two hooks: a refresh only when every loading hook is refreshing), SettingsBrokers
  (`refreshing` passed into `BrokerageSection`), DataExplorer and ForecastViewer hook objects
  (`bars.refreshing`, `view.refreshing`). PipelineDashboard's control-status block already used
  `loading && !data` and was left alone. ForecastViewer's chart `bars` refetch only on a deps
  change and were left alone.
- `cockpitTestFixtures.ts` builds `AsyncState` by hand and gained `refreshing: false`.

## Verification

| Check | Result |
|---|---|
| `npm run --prefix webapp typecheck` | clean |
| `npm run --prefix webapp -s test -- --run` | 174 files, 2250/2250 |
| `npm run --prefix webapp build` | pass |
| `hooks/useApi.test.tsx` (new: reload is refreshing and keeps data; deps change is not; hard error clears both) | pass |
| `screens/DataExplorer.refetch.test.tsx` poll-tick test against the **old** DataExplorer | fails (table unmounts), as intended |
| Same file, symbol-switch test against a **naive** `data`-only gate | fails (AAPL values shown under NVDA), as intended |
| Browser (vite mock, Playwright): all 17 affected routes | headings render, no stuck skeleton, 0 console errors; DataExplorer switch to NVDA renders NVDA's data |

Not observed in this container: a live backend. Behavior is client-side (no API shape change).

## Noticed, not fixed here

On DataExplorer, choosing a symbol from Recommended stocks updates the panels but the Symbol box
still shows the previous ticker (`SymbolInput`'s `initial` is only read on mount). This predates
the change.
