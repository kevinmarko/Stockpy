# useApi: keep content mounted on refetch, never show the previous entity — walkthrough

Follow-up to kevinmarko/Stockpy#1269 (StrategyMatrix, commit `9a0d7d9`), applied to the 16 remaining
Pilots PWA screens that gated content on `!loading && !error && data`.

## The bug

`useApi` sets `loading=true` on every `reload()` (each `useAutoPoll` tick, a post-Save refresh) while
`data` still holds the previous response. A `!loading && …` gate therefore unmounted the whole content
block for the refetch. The `<Loading>` skeleton only rendered for `!data`, so nothing replaced it, and
the block came back as new DOM nodes. The screen blanked on every poll tick and lost focus, scroll and
uncontrolled input, and tests that held a node across a reload flaked.

## Why the StrategyMatrix one-liner is not enough

Switching the gate to `!error && data` is safe only when `deps = []`. Many screens pass `useApi` a dep
that selects the entity (`[symbol]`, `[horizon]`, `[id]`, `[target, n]`, `[active]`, `[file?.name]`).
For those, `data` still holds the previous symbol's response until the new fetch settles, so a
`data`-only gate would show AAPL's numbers under "NVDA" during the request. That breaks CONSTRAINT #4: a
value that looks real but isn't for what's shown.

Clearing `data` on every deps change is not right either. Several callers use deps as refresh tokens
(`[refreshToken]` in `RlhfReviewQueue`, `PendingApprovalsSection`, `AgenticTrading`), and those would
start blanking on every refresh.

## The fix (shared, in `useApi`)

- `useApi` stores the settled result as `{ data, deps }`: the response plus the deps of the request that
  produced it.
- New field **`currentData`**: `data` when those deps equal the current deps (same length, every element
  `Object.is`, which is React's own deps rule), else `null`. It is **derived during render**, not cleared
  in an effect. An effect runs after paint, so an effect-based clear would still show one frame of the old
  entity.
- **`loading`** is also derived: true when the settled response belongs to other deps, so the skeleton
  shows on the same render as the switch, not one frame later.
- `data` keeps its documented contract (last settled response), and every existing behavior is
  unchanged: offline-cache `stale`/`cachedAt`, cancellation of superseded requests (a late response for
  the old deps is still dropped), and error/status handling. All existing `useApi` tests pass untouched.

## Screens

Gate everywhere: content under `!error && data`, skeleton under `loading && !data`, error unchanged.

| Kind | Screens / components | Change |
|---|---|---|
| `deps = []` (reload/poll only) | AIControlCenter, Attribution, Calibration's `EdgeByStrategySection`, Commands, DataExplorer `MacroSection`, ForecastViewer universe table, Models, PipelineDashboard `DeadLetterQueueSection`, PromptRegistry list, ReportLibrary manifest, SettingsBrokers, SignalBreakdown `GlobalImportancePanel`, StrategyHealth (3 sections), StrategyReportCard (+ `ForwardTestPanel`) | gate only |
| entity deps | Calibration `[horizon]`, ForecastViewer `LedgerCard [symbol]` and `ChartCard` bars `[symbol, lookbackDays]`, PromptRegistry body `[id]`, ReportLibrary briefings `[active]` and NotebookLM `[file?.name]`, SectorSelection `[target, n]`, SentimentDynamics `[symbol]` and the sentiment-vs-VIX chart's sentiment series, SignalBreakdown `[symbol]`, DataExplorer bars/fundamentals `[symbol]` | gate + `currentData` (destructured as `currentData: data`, so every use in the component is entity-checked) |

Extra effect: ReportLibrary's sections no longer remount after "Generate" (`onReload`), so the
selected briefing is kept.

## Verification

- `npm run --prefix webapp typecheck`: clean (`cockpitTestFixtures.ts` got the new field).
- `npx vitest run` (full webapp suite): **174 files / 2249 tests passed** with the new tests (173 / 2243
  before they were added). One earlier full run had a single timeout in
  `SignalBreakdownMiniWidget.test.tsx` (`findByTestId` 1 s default). That component wasn't edited, it
  passed 3/3 in isolation, and it passed on the next full run: load flakiness, not this change.
- New tests: `src/hooks/useApi.test.tsx` (4 `currentData` cases: kept across reload, nulled on the
  first render after a deps change, a superseded response never becomes current, a stale cache counts
  as current) and `src/screens/useApiRefetchMount.screens.test.tsx` (StrategyHealth poll tick and
  SignalBreakdown symbol switch, each with the refetch held as a deferred promise).
- Mutation checks: with StrategyHealth reverted to main, the polled test **fails**. With SignalBreakdown
  on the naive `!error && data` gate (no `currentData`), the symbol test **fails** (`BUY` still on screen
  for NVDA).
- Browser (`npm run dev`, mock mode, Playwright; onboarding marked complete so its overlay, which also
  contains "Trend Follower", isn't what gets measured; nodes are looked up inside `.screen`):
  - `/strategies/health`, poll reload triggered via the hidden→visible catch-up: 1 real
    `getStrategyHealth` call, the tracked node was **never removed**, no skeleton flash.
  - `/signals` AAPL → MSFT: 16 frames with the old breakdown hidden, **every one showing the skeleton**
    (0 blank frames, 0 frames of old data), then the new breakdown.
  - `/signals` poll reload: node never removed.
  - No console errors.

## Docs

`docs/architecture/webapp-and-gui.md` (`useApi` refetch contract paragraph), and the `new-pwa-screen`
skill (`.claude/` and `.agents/` copies) now say how to gate.
