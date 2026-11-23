# Symbol box Enter + mini-widget symbol sync (flaky test) — walkthrough

Two follow-ups from the Symbol-box sync fix (kevinmarko/Stockpy#1293).

## 1. Enter in the Symbol box was sometimes ignored

**Earlier guess was wrong.** The open suggestion list wasn't the cause. `SymbolInput` left Enter
(with nothing highlighted) to the browser's *implicit form submission*. Per HTML, implicit
submission is a silent no-op when the form's default submit button is disabled. `<Button>`
(`components/ui.tsx`) sets `disabled={disabled || pending}`, and screens pass their `useApi`
`loading` as `pending`. So Enter was dropped on every load: the first load, a symbol switch, and
each auto-refresh tick. That's why it looked random.

**Fix:**
- `components/SymbolInput.tsx`: Enter with nothing highlighted is handled in `onKeyDown`
  (`preventDefault` + `commit(value)`), so it no longer depends on the button's disabled state.
  `requireExactMatch` is still enforced inside `commit()`. The Load button is unchanged: it still
  shows a spinner and is disabled while `pending`.
- `screens/PaperBroker.tsx`: `pending` there guarded a quote lookup that can't be cancelled, and the
  exact-match auto-submit already bypassed it. `handleQuickTradeSubmit` is now **last-request-wins**
  (a sequence ref; only the newest submit writes state), so a slow lookup for the previous ticker
  can't overwrite the newer one. useApi screens need nothing extra, because `useApi` already ignores
  superseded responses.

**Tests:**
- `SymbolInput.test.tsx`: Enter while `pending` submits. Fails before the fix (0 calls).
- `PaperBroker.test.tsx`: a slow ZZZZ quote resolving after YYYY doesn't replace YYYY's ticket.
  Fails on the old handler.

## 2. Intermittent `SignalBreakdownMiniWidget` failure — a real one-render UI mismatch

**Repro:** the test file alone failed **10/40** runs (`findByTestId` returned a node that was already
detached when `toBeInTheDocument` ran).

**Cause:** `SignalBreakdownMiniWidget`, `SentimentMiniChart` and `SymbolSignalOverlayChart` start on a
fallback symbol (AAPL) and fixed the selection up in a `useEffect` once the portfolio landed. In the
render between, the `<select>`'s options were already `[NVDA]`. A select whose value isn't among its
options shows option 0, so it read **NVDA while the panel showed AAPL's data**. The test's
`waitFor(select === "NVDA")` passed on that render and grabbed the AAPL widget, and then the effect
switched symbols and `useApi` hid the old data.

**Fix:** the shown/fetched symbol is derived during render
(`symbol = symbols.includes(chosen) ? chosen : symbols[0]`), and the fix-up effect is removed, in all
three components. SymbolSignalOverlayChart's separate `defaultTicker` effect is unchanged
(`defaultTicker` is always unioned into `symbols`).

**Tests:** a `<Profiler onRender>` check in `SignalBreakdownMiniWidget.test.tsx` records the DOM at
every commit and asserts the select and the data's symbol never disagree. Against the old component
it fails every time with `select=NVDA data=AAPL`. (A MutationObserver version didn't work: its
callbacks run as microtasks, after `act()` has already run the fix-up effect, so it passed on the old
code too, and it was replaced.) After the fix the file passed **0/40** failures, and
SentimentMiniChart + SymbolSignalOverlayChart passed 0/20.

## Verification

| Check | Result |
|---|---|
| `npm run --prefix webapp typecheck` | clean |
| `npm run --prefix webapp -s test -- --run` (3 full runs) | 2256/2256 each |
| `npm run --prefix webapp build` | pass |
| Browser (vite mock, Playwright) | DataExplorer: Enter during a symbol-switch load loads the typed ticker (JPM); PaperBroker Quick Trade: Enter opens the ticket; Strategy Insights overlay renders. 0 console errors |
