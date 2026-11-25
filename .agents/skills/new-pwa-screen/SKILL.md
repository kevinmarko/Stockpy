---
name: new-pwa-screen
description: Add a new screen to the Stockpy Pilots PWA (webapp/). Use when asked to add, port, or build a screen/tab/page in the webapp -- covers the fixed order of edits (types -> client + mock -> screen -> route -> test), the mock/live parity gate, mobile nav-reachability traps, and honesty-fixture requirements this codebase has repeatedly gotten wrong on the first pass.
---

<!--
  Ported from this repo's Claude Code sibling skill (`.claude/skills/new-pwa-screen/SKILL.md`)
  to Antigravity's skill format. Frontmatter and body content are carried over verbatim --
  Antigravity's own `google-antigravity-sdk` skill uses
  the same minimal `name` + `description` frontmatter shape Claude's SKILL.md already
  used here, so no restructuring was required for this port beyond this note.
-->

# Adding a screen to the Pilots PWA

This encodes the exact sequence used to add the Options Analytics and Strategy
Matrix screens (see `webapp/src/screens/StrategyMatrix.tsx` and
`PaperBroker.tsx` for current worked examples; the Options Analytics screen,
`OptionsMatrix.tsx`, was archived with the options desk), including the two
traps that bit those PRs before they were caught.

## Fixed order (don't skip or reorder)

1. **`webapp/src/api/types.ts`** — define/extend the response type. Declare
   every field a screen will render **explicitly**; don't rely on a
   `[key: string]: unknown` index signature to carry a field you actually use
   — it types as `unknown` and won't render/map without a cast. Add `null` to
   any field the backend can legitimately omit (CONSTRAINT #4 — never a
   fabricated default).

2. **`webapp/src/api/client.ts` (`liveApi`)** — add the method. Every
   `http()` call MUST carry an **explicit generic** (`http<Foo>(...)`, never
   bare `http(...)`) — a missing generic silently widens the shared
   `liveApi`/`mockApi` contract (see step 6).

3. **`webapp/src/api/mock.ts` (`mockApi`)** — add the matching method, AND
   build an **honest fixture**. A fixture that only emits clean, fully
   populated happy-path rows cannot exercise a single null-handling or
   empty-state code path — write at least one fixture row/case per honesty
   branch (null field, empty list, error/cold-start `reason`, integrity
   failure, whatever the domain's failure modes are). This is not optional
   polish; it's the only thing that will catch a screen mishandling `null`
   before a user does.

4. **`webapp/src/screens/Foo.tsx`** — build the screen. Reuse before
   building: `Modal` (focus-trapped dialog — never hand-roll one, a prior
   hand-rolled dialog shipped a real a11y bug), `Toggle`, `Input`, `Button`,
   `Loading`, `EmptyState`, `ErrorState` (branches on `status===404` for an
   honest cold-start message), `StaleDataNotice`, `useApi`, `useMutation`.
   Gate `useApi` content on `!error && data` with the skeleton under
   `loading && !data` — never `!loading && !error && data`, which unmounts the
   block on every `reload()`/poll tick. When `deps` pick the entity
   (`[symbol]`, `[id]`, `[horizon]`), destructure `currentData: data` so a
   switch never shows the previous entity's numbers while the new fetch runs.
   Only reach for `usePoll` if the screen's data genuinely changes without a
   user action (most screens don't — don't poll a status that only changes
   once a day).

5. **`webapp/src/App.tsx`** — add the `<Route>`. Then decide nav placement
   (see below) — do not skip this: a route with no way to reach it is a
   second flavor of the "endpoint with no caller" bug.

6. **`webapp/src/screens/Foo.test.tsx`** — co-located test file. Cover the
   honesty branches from step 3's fixture, not just the happy path: null
   field renders "—" not "0"/"NaN"; empty-with-reason renders the reason;
   error/cold-start (404) renders the honest empty state. If the screen embeds
   child panels that fetch on their own (e.g. `DynamicWeightsPanel` inside
   `StrategyMatrix`), stub those `api` calls in a `beforeEach` — unstubbed, they
   hit the mock client's real ~260 ms `delay()` and an unscoped
   `getByText(name)` finds duplicates only on a slow run. Look cards up by a
   `data-testid` instead (the load-dependent flake fixed in #1352 and #1353).

## Nav placement — one NAV_ITEMS entry, everything else follows

`webapp/src/navigation.tsx`'s `NAV_ITEMS` is the single source for the
desktop Sidebar, the mobile bottom bar's More sheet, the section hubs
(`screens/SectionHub.tsx` renders its cards from `NAV_ITEMS` filtered by
section) and the command palette. Adding a screen means ONE entry with:

- `section`: `today` | `trade` | `strategies` | `research` | `system` |
  `settings`. Pick by what the operator is doing: acting on money (trade),
  judging a strategy (strategies), looking before acting (research), the
  platform itself (system).
- `ico`: a lucide icon no other entry uses (`src/navigation.test.ts` fails on a
  duplicate or an inline SVG).
- `description`: one line, no numbers — it is the hub card copy.
- `match`: must make this the ONLY active item on its own path (tested).

The mobile bar is fixed (Today, Trade, Strategies, Research, More); a new
screen is reachable on mobile through its hub and the More sheet
automatically — never reorder the bar to force it. Settings/config/write
screens are a child route under `/settings` instead, and must be added to
`SETTINGS_RAIL` in `screens/SettingsLayout.tsx` (a test parses `App.tsx` and
fails on a settings route missing from the rail). If a screen's path ever
moves, keep the old one working with an entry in `LEGACY_REDIRECTS` (its
redirect keeps the query string and hash).

A screen that belongs on an existing tabbed screen (Strategies, Pilots,
Forecasts) is a tab, not a new nav item: add it to that screen's tab table in
`navigation.tsx` (a Strategies tab is a Strategies `NAV_ITEMS` entry; Pilots and
Forecasts use `PILOTS_TABS` / `FORECAST_TABS`) and its panel in
`screens/TabbedScreens.tsx`. Tabs are URL-driven and only the active one
mounts; see `components/RoutedTabs.tsx`.

## Verification gates (all four, every time)

```bash
cd webapp
npm run typecheck   # THE mock/live parity gate (see api-parity-reviewer agent)
npm test             # co-located tests, including your new honesty-branch cases
npm run build        # production build; catches anything typecheck's --noEmit misses
```

Then, if the change is visually observable, drive it in the browser preview
against the mock (fast, exercises every honesty branch you wrote fixtures
for) and — when feasible — against a live backend (`VITE_USE_MOCK=false`) to
confirm the real endpoint's shape actually matches what you typed in step 1.
