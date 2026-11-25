---
name: webapp-test-flake-fix
description: >-
  Diagnose and fix an intermittent / load-dependent vitest failure in webapp/
  (passes alone, fails in `make local-ci` or the full suite): "Found multiple
  elements with the text", a count that is 1 on a fast run and 3 on a slow
  one, or a form/state assertion that flips under CPU load. Use when a webapp
  test flakes, when asked to "scope queries to the cards", or before adding a
  test for a screen that embeds a child panel which fetches its own data.
  Covers the mock-client 260 ms delay root cause, how to reproduce it
  deterministically, the data-testid + immediate-stub fix, the verification
  protocol (slow probe, shuffle, CPU burners), and when the flake is really a
  production bug.
---

<!--
  Ported from this repo's Claude Code sibling skill (`.claude/skills/webapp-test-flake-fix/SKILL.md`)
  to Antigravity's skill format. Frontmatter and body content are carried over verbatim --
  Antigravity's own `google-antigravity-sdk` skill uses
  the same minimal `name` + `description` frontmatter shape Claude's SKILL.md already
  used here, so no restructuring was required for this port beyond this note.
-->

# Fixing a load-dependent webapp test flake

Four flakes in a row (#1352 StrategyMatrix, #1353 StrategyHealth, #1360
SettingsManager, plus the earlier ones) had two root causes. Neither is
solved by retries or longer timeouts.

## 1. Find the class

**Class A: unstubbed child fetch (the common one).** A screen embeds a
component that calls `api.*` itself. The test never stubs that call, so it
reaches the mock client (`webapp/src/api/mock.ts`, `async function delay(v,
ms = 260)`), which resolves after a real 260 ms timer with rows that reuse the
same names/badges the screen already shows. Any unscoped `getByText` /
`findByText` / count assertion that runs more than 260 ms after render sees the
duplicates. On a fast machine the test finishes first and passes.
- #1352: `StrategyMatrix` embeds `DynamicWeightsPanel` (`getDynamicWeights`);
  its rows repeat module names (`macro_regime`, `regime_multiplier`).
- #1353: `StrategyHealth` embeds `ValidationTrend` (`getValidationTrend`);
  its table adds Deployable badges, so a `toBe(1)` count became 3.

**Class B: a real production race the mock normally hides (#1360).** Under
load a refetch's loading render commits and remounts a form, dropping dirty
state. Real users always hit it (a real refetch is a network call). Proof it is
class B: delaying the second fetch by ~150 ms reproduces it every run. Fix the
component, not the test.

## 2. Reproduce deterministically BEFORE fixing

Do not trust "it passed on rerun". Write a scratch test (delete it after; name
it with a task slug, not `scratch.test.tsx`) that waits 400 ms after the screen
loads, then repeats the failing query. It must fail every run. For class B,
delay the second `getX` mock by 150 ms.

```
cd webapp && npx vitest run src/screens/StrategyMatrix.test.tsx
```

## 3. Fix

Class A (test-side, no visual change):
1. Add `data-testid="<screen>-<kind>-<id>"` to the repeated element's root
   (`<section>`), e.g. `strategy-module-<name>` on `ModuleCard` in
   `webapp/src/screens/StrategyMatrix.tsx`, `strategy-health-card-<pilot_id>`
   on `HealthCard` in `webapp/src/screens/StrategyHealth.tsx`.
2. In the test, look elements up by that testid (`moduleCard` / `findModuleCard`
   helpers) and `within(card)` for badges; never `getByText(name).closest(...)`.
3. In `beforeEach`, `vi.spyOn(api, "getX").mockResolvedValue(mockX())` for
   every child fetch, using the real mock data so the duplicate names are
   present immediately. Result: an unscoped query now fails on EVERY run, so
   the test can never go green by luck again.
4. Pin the premise: e.g. `expect(await screen.findAllByText("macro_regime"))
   .toHaveLength(2)`, so a fixture change cannot silently weaken the guard.
5. Keep every original assertion unchanged.

Class B: fix the component (e.g. `webapp/src/components/GenericSettingsEditor.tsx`
now reloads only when `Object.keys(res.written).length > 0` and carries
rejected edits across the remount via `carriedEdits`). Add regression tests with
a deliberately slow refetch that fail on the old component, one for each case
(rejected-only, mixed). Write the incident up in `docs/known_issues/<slug>_YYYY_MM.md`
and add a row to `docs/known_issues/README.md`, plus a
`.claude/<slug>_walkthrough.md` (CLAUDE.md naming rule).

## 4. Verify (record the numbers in the PR)

```
cd webapp
npx vitest run <file>                       # plain
npx vitest run <file> --sequence.shuffle    # repeat 20-25x with random seeds
npm run typecheck                           # tsc --noEmit
```

- Slow probe: temporarily add a ~320 ms wait before each `find*`/`waitFor`
  and run the file; it must pass with the fix and fail on `main`.
- CPU-burner run: start ~8 busy loops (`yes > /dev/null &` x8), run the file
  ~12 times, then kill them.
- Browser check for any production change: `npm run dev` (mock mode), open the
  screen, console clean (see `/verify-webapp`).
- Finish with `make local-ci` and paste the table (webapp-test, webapp-build
  steps included).

## Gotchas

- **Do not make the mock `delay()` 0 ms under vitest**: it only moves the race,
  did not catch the #1353 case, and breaks `SymbolDetail.test.tsx` which
  asserts the in-flight state (#1353 review rejected this).
- **Do not make unstubbed mock calls throw**: 36 render-test files rely on the
  mock data on purpose.
- Before declaring done, grep sibling tests of other screens that embed
  self-fetching panels (the #1353 review swept 67 render-test files with
  reachable unstubbed calls; this is how the second flake was found).
- Scoping with `within(...)` is the fix; `getAllByText(...)[0]` is not.
- The `data-testid` addition is a production-file edit: the
  `webapp_typecheck.sh` PostToolUse hook runs on it, and the PR says "no visual
  change".
- A failing `make local-ci` on an untouched `origin/main` tree still means a
  flake; confirm that before blaming your change (#1352 failed 3x on clean main).
