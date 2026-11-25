# Webapp usability review — findings (2026-11-25)

Branch `webapp-usability-review`. Scope: the existing Pilots PWA screens (`webapp/src/screens`,
`webapp/src/components`). Only small, UI-only problems were fixed here, one screen per commit,
each with a vitest/RTL test shown failing before the fix. Routing, lazy imports and the vite
config were not touched (the `perf-webapp-loading` work owns them). No API shape changed, so
`client.ts` / `mock.ts` parity is unaffected.

## How the review was done

A pattern sweep over all 116 screen files and the shared components, then a read of each hit in
context:

| Check | How | Result |
|---|---|---|
| Null shown as a real value or colour | `?? 0` / `\|\| 0` next to display or colour logic | 5 defects, all fixed (below) |
| Destructive action with no confirm | `onClick` handlers named delete/remove/reset/clear/cancel | 2 fixed, 1 noted |
| Mobile overflow | `<table>` with no `overflowX: auto` wrapper | 1 defect, fixed |
| Hard-coded tunables / counts in help or intro text | numbers in `helpContent.ts` and screen intros | 1 fixed, 1 noted (needs API) |
| Icon-only buttons without an accessible name | icon-only `<button>/<Button>` with no `aria-label` | none found |
| Mutating buttons with no pending state | screens calling create/put/post/update APIs | all checked screens already pass `pending`/`disabled` |
| Timestamps without their age | raw `*_at` / `*_ts` rendering | none found: screens already use `timeAgo` |
| Loading / empty / error states | spot-checked the screens above | present on all checked screens |

## Fixed

| # | Screen | Problem | Fix | Commit subject |
|---|---|---|---|---|
| 1 | Paper Broker, Closed trades | `realized_pnl_pct` null (degenerate entry) was coloured `(null ?? 0) >= 0` → green, a "gain" | neutral `textMuted` when null | Paper Broker: an unmeasured closed-trade P&L % is neutral |
| 2 | Portfolio | an unpriced position's card wore the green "gain" tint; a realized trade with null P&L was green; null average return got the `pos` tone | neutral card / colour / no tone when null | Portfolio: unknown P&L and avg return are neutral |
| 3 | Strategy Report Card, forward-test sleeves | `wins ?? 0` rendered "3 (0 won)" when the ledger could not count wins: a fabricated 0 (CONSTRAINT #4) | "3 (— won)" | Strategy Report Card: an unmeasured sleeve win count shows '—' |
| 4 | Mission Control, Strategy P&L | null `realized_pnl` row was green | neutral when null | Mission Control: an unmeasured strategy P&L is neutral |
| 5 | Create Data App list | trash icon deleted a hand-built Data App at once, with no undo | `window.confirm` naming the view (same pattern as `UniverseManager`'s Clear all) | Data Apps: confirm before deleting a saved view |
| 6 | Data App view (`/app/:slug`) | same one-tap delete | same confirm | Data App view: confirm before deleting it |
| 7 | Live Trade Approvals | the 9-column table sat in an `overflow: hidden` box, so on a phone the Approve / Reject column was clipped off and unreachable | `overflowX: auto` (corners still clip) | Live Trade Approvals: the table scrolls on phones |
| 8 | Settings Reference (+ its help text) | intro and `TAB_HELP` said "13 functional domains", a hard-coded count; `total` fell back to `0` | count from `data.domains.length`; help text no longer states a number; `total` falls back to "—" | Settings Reference: count domains from the response |

## Noted, not fixed here (not small or not UI-only)

1. **Macro kill-switch help text understates the gate** (`help/helpContent.ts`, "macro kill switch"
   glossary entry). It says the gate fires at "Sahm ≥ 0.5, VIX > 30, or HY OAS > 6%". When the rules
   regime is RECESSION and the HMM agrees, it fires earlier, at the tunables
   `KILLSWITCH_VIX_THRESHOLD_AGREED` (25) and `KILLSWITCH_SAHM_THRESHOLD_AGREED` (0.30). CLAUDE.md
   requires tunables in help text to come from `GET /thresholds`, which does not expose these two yet.
   Fix: add them to `/thresholds` (`api/pilots_api.py`, `types.ts`, `client.ts`, `mock.ts`) and template
   the help string. That is an API change, so it belongs in its own PR.
2. **Forecast backfill "Cancel" has no confirm** (`ForecastBackfillScreen.tsx`). Cancelling a long
   backfill throws away its progress. Lower risk than a delete (the job can be started again), so left
   as is; worth a confirm if operators report mis-taps.
3. **Attribution "Reset to GICS 11 default"** clears a hand-typed Brinson matrix with no confirm. The
   input is a scratch calculator, not saved state, so it was left alone.

## Verification

Per commit: the new test fails on the unfixed file and the whole screen test file passes with the fix
(checked by reverting only the source file). Whole branch: `npm run typecheck` clean, full
`npm test`, and `make local-ci ARGS="--profile quick"`; results are in the PR.
