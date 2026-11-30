# Webapp sweep fixes (group C), 2026-11-30

Six verified findings from the code-review sweep, all in `webapp/`. Branch `sweep-fixes-webapp`.
Each has a vitest test that fails on the old code.

## sw291 Live Trade Approvals closed on failure (fixed)
- **Root cause:** `handleConfirm` in `screens/LiveTradeApprovals.tsx` read `mutation.error` after
  `await mutation.run(...)`. That value is the render-time snapshot, so a failed approve/reject
  closed the modal silently, and a stale error kept it open after a later success.
- **Fix:** close and reload only when `run()` returns a value (it resolves `undefined` on failure,
  as `PaperBroker.tsx` `handleReset` does); both mutations are reset when the modal opens.
- **Tests:** `LiveTradeApprovals.test.tsx` (failed approve stays open with the error; reopen clears it).

## sw292 Attention strip "All clear" while thresholds loaded (fixed)
- **Root cause:** `Observability.tsx` returned `[]` when `/thresholds` was loading or had failed,
  though `deriveAttentionItems` never reads thresholds. The strip showed "All clear" over real items.
- **Fix:** gate only on `data`; thresholds dropped from the memo deps.
- **Test:** `ObservabilityAttentionThresholds.test.tsx` (loader resolves null, items still listed).

## sw101 Quick Trade ticket fabricated a $10 quote (fixed)
- **Root cause:** `defaultPrice = spotPrice || 10.0` seeded estimates and `limitPrice=10`, and the
  limit price was never reseeded when the real quote arrived.
- **Fix:** a null/invalid `spotPrice` is unavailable: share count and totals show "—", the submit
  button is disabled until the operator types a limit price, and the limit price is seeded only
  from the first real quote (a typed value is never overwritten).
- **Tests:** `EquityOrderTicket.test.tsx` (null quote; seed once).

## sw049 Retrospective Journal fetch storm (fixed)
- **Root cause:** one `GET /retrospective/trade/{id}` per closed trade (up to 50 at once); failed ids
  were never recorded and were refetched whenever the list changed.
- **Fix:** frontend only. A queue with 4 concurrent requests; every id is attempted once per mount
  (in-flight, done and failed all count); a failed id stays "unknown" provenance.
- **Test:** `RetrospectiveJournalFetchCap.test.tsx` (max 4 active, each id once, one rejecting id).

## sw212 Symbol Detail unmounted on every poll (fixed)
- **Root cause:** the skeleton rendered on `loading` alone; `useApi.reload` sets `loading=true`, so
  each auto-poll replaced the page and dropped on-demand AI results held by child cards.
- **Fix:** skeleton on `loading && !data`; the error/not-found branch on `!data`.
- **Test:** `SymbolDetailPollKeepsPage.test.tsx` (poll reload in flight, page stays).

## sw102 Kill-switch status poll bypassed safetyTelemetryEnabled (fixed)
- **Root cause:** `ExecutionModeProvider` polled via `useAutoPoll(..., "portfolio")`, a category that
  is off by default and gated by market session and tab visibility.
- **Fix:** `usePoll(reload, 30_000, safetyTelemetryEnabled)` in the provider. `TopStatusBar` had its
  own identical poll of the same reload; it is removed so the status is polled once.
- **Tests:** `ExecutionModeContext.test.tsx` (polls by default; stops when the toggle is off);
  `TopStatusBar.test.tsx` poll tests still pass.

Defaults changed: none (the poll cadence is unchanged at 30 s).
