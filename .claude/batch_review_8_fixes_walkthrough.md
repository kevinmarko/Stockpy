# Batch review #8: walkthrough (2026-11-27)

Scope: #1512, #1513, #1514, #1515 and #1520. The review was done by a fresh read-only agent, which
reproduced each finding. Each was reproduced again here before it was fixed.

| # | Sev | Finding | Fix |
|---|---|---|---|
| 1 | important (pre-existing; #1513's phantom path inherits it) | After a missed reverse split the ledger oversold, `_rebase_dividends_for_split` walked back through booked order rows that still carry the phantom shares, so a later dividend was entitled on 50 or 100 shares instead of the real 10 (5-10x the cash). | `_replay_split` returns the real quantity path (`qty_path`). On an oversell, the rebase reads the held qty from it. When the qty is unknowable (fills after the end), an accrued dividend is set to `skipped`, logged at ERROR, never paid on a guess. |
| 2 | nit (#1512/#1520) | A real but tiny ADV share printed "0.00%" in the sleeve drawer and "0.0%" on the Diagnostics bench. | The drawer uses `fmtAdvShare`. The bench's fraction formatter prints `<0.1%` / `>-0.1%` for a nonzero value that would round to zero. |
| 3 | nit (#1512) | The experiment-detail error fallback returned the old two-key `impact` shape. | It returns the same six keys as `_impact_shell`. |
| 4 | nit (#1512/#1520) | The no-fill-context reason blamed "orders filled before contexts were stored" even for today's manual Quick Trade fills. | The reason, and the order-detail text, name manual orders too. |

**Defaults changed:** none. **Real-money effect:** none. **Paper effect:** only when a late reverse split
lands after a dividend on a holding the ledger oversold. The live ledger had 0 applied split rows at the
2026-11-26 check.

**Verification:**
- New `tests/test_paper_split_dividend_real_qty.py` (7): all 7 fail on `origin/main`.
- Vitest: bench `fmtValue` tiny-fraction cases. The DiagnosticsBench, SleeveDetailDrawer and PaperBroker tests: 65 passed.
- Targeted Python (paper, round-trip readers, model-trade policy, freeze status, transactions store, pilots API, experiments, research diagnostics): 1,654 passed.
- `npm run typecheck`: clean.
- Browser (mock mode, Chromium): Diagnostics bench and Experiments drawer render with 0 console errors. The drawer's ADV cell reads "0.41% of ADV (median order)".
- Quick gate: in the PR body.
