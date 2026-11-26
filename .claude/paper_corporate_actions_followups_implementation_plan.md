# Paper corporate actions follow-ups — implementation plan

Branch `paper-corporate-actions-followups` (from `origin/main` @ `b8f2f890`), after #1457 merged.
Operator ask (2026-11-26): fix the open items listed after #1457.

1. **No `entry_ts` / closed-since holdings.** Read "held at the prior close" from the order
   history: today's qty (0 when closed) walked back through later FILLED/PARTIALLY_FILLED orders
   and applied splits. Candidates = open positions ∪ strategies with fills since the ex-date.
   Watchlist adds unknown-entry positions anchored at their first order, and closed trades from
   the last 45 days. A position with no `entry_ts` and no orders stays skipped (never guessed).
2. **Old-basis closes after a late split.** Forward-replay the holding on the new basis; re-book
   each post-ex close's `entry_price` / `realized_pnl` / `realized_pnl_pct`; reinstate split
   shares the ledger closed on the pre-split count. Bridged (Kelly) rows: paper ledger only, flagged.
3. **Google Trends test.** Already fixed on main by #1476 — verified passing 3× under `-n 8`.
4. **Not covered list.** Checked the live FMP splits calendar: it also lists stock dividends,
   bonus issues, ADR changes and spin-offs. Apply share-count changes, never a spin-off (it was
   being applied as a split — bug), flag blank types. Borrow fees (no FMP/Yahoo data), options,
   mergers/symbol changes: documented as not modelled.

Docs: known issue write-up + README row, execution.md, data-layer.md, HOW_TO_GUIDE §11.
Verify: corporate-actions + store/broker importer tests, `local_ci --profile quick`.
