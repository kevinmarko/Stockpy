# Symbol box out of sync after an outside symbol change — walkthrough

## Bug

`components/SymbolInput.tsx` seeds its text from `initial` once (`useState(initial)`), so a later
change to `initial` is ignored. Two screens change `symbol` from outside the box:

- **DataExplorer**: picking a ticker in Recommended stocks set `symbol` (panels switched to NVDA)
  but the Symbol box kept showing "AAPL".
- **SignalBreakdown**: the `?symbol=` handoff from Today's Radar runs in a mount effect, after the
  box has mounted with the default, so `/signals?symbol=NVDA` showed NVDA's breakdown under a box
  reading "AAPL".

## Fix

`key={symbol}` on both `SymbolInput`s, so the input remounts with the new value when the symbol
changes from outside. This is the existing pattern in `ForecastViewer.tsx` (`key={symbol ?? ""}`)
and `PaperBroker.tsx` (`key={quickTradeSymbol}`). `SymbolInput` itself is unchanged (8 call sites).
SentimentDynamics and SectorSelection only change their symbol through the box, so they don't
need it.

## Verification

| Check | Result |
|---|---|
| New tests (DataExplorer pick → box reads NVDA; SignalBreakdown `?symbol=NVDA` → box reads NVDA) | fail before the fix (box "AAPL"), pass after |
| `npm run --prefix webapp typecheck` / full suite / build | clean / 2253 pass / pass |
| Browser (vite mock): DataExplorer pick NVDA → box NVDA; type MSFT + Load (also after a pick) → MSFT; `/signals?symbol=NVDA` → box NVDA | as expected, 0 console errors |

## Noted, not changed

- Pressing Enter in the DataExplorer Symbol box doesn't load the symbol while the suggestion list
  is open (Load does). Same on `main` before this change.
- One full-suite run had a single intermittent failure in a SentimentMiniChart /
  SignalBreakdownMiniWidget test ("renders the header and module bar chart on the happy path…");
  both files pass alone and the full suite passed twice more. Untouched by this change.
