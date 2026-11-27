# Paper Broker order list: per-order fill context — walkthrough (2026-11-27)

Follow-up to kevinmarko/Stockpy#1512 (`.claude/paper_fill_context_persistence_walkthrough.md`), which
stores each paper fill's context in `paper_orders.fill_context_json`. This change shows that context
on every row of the Paper Broker order list.

This is a read path plus an existing screen. No new capability, no new setting and no default change.

## What changed

| File | Change |
|---|---|
| `data/paper_account_store.py` | `get_full_orders` adds `fill_context`: the stored JSON parsed, with non-finite numbers set to null. It is None when the order has no context or the ledger has no column. **Fix:** the column is now `deferred`, and `_has_fill_context_column` decides when to load it (see below). |
| `pilots/fill_impact.py` | `order_fill_summary(fill_context, filled_qty)` builds one order's view. `impact_bps` is set only when measured; otherwise `impact_reason` explains why. It also returns `adv_participation`, `adv_shares`, the cap (`cap_qty`, `cap_basis`, `cap_budget`, `capped`), `liquidity_tier` and `notes`. |
| `pilots/paper_broker.py::get_orders` | Each order gets `fill` and loses the raw `fill_context`, so the raw context stays server-side. Both the main ledger and `?ledger=lab` are covered. |
| `pilots/paper_portfolio.py` | Orders in the position detail get the same `fill`, so the API has one order shape. |
| `webapp/src/api/types.ts`, `api/mock.ts` | Adds `PaperOrderFill` and `PaperBrokerOrder.fill?`. Mock fixtures: the extended-hours fills are recorded but at the touch (no impact), the capped THIN exit is measured (89.44 bps, 5% of ADV), and the reject has `null`. |
| `components/paper/FillDetail.tsx` (new) | The cell text and tooltip, plus a detail block: impact, share of ADV, ADV, participation cap and whether it cut the order short, tier and notes. `fmtAdvShare` prints `<0.01%` for a real but tiny share, never `0.00%`. |
| `screens/PaperBroker.tsx` | Adds an **Impact** column showing bps and % of ADV, or "—" with the reason as a tooltip. The row toggle is now **Details** and shows the quote plus the fill detail. |
| `components/paper/LabLedgerPanel.tsx` | Adds an Impact column. |

## Bug found and fixed: read-only reads on an unmigrated ledger

#1512 added `PaperOrder.fill_context_json` as an ordinary column, so every ORM `PaperOrder` query
selected it.

A **read-only** store does not migrate. If it opened a ledger no writer had migrated yet,
`get_full_orders` and `get_orders` failed with `no such column: paper_orders.fill_context_json`. This
was reproduced before the fix. It can happen to the Pilots API when it reads before the daemon
restarts on the new code, or to the lab ledger.

The fix:

- The column is `deferred`, the same pattern as `entry_fees` and `partial_close`.
- `get_full_orders` undefers it only after a probe on the session's own connection finds it.
- Only a positive probe is cached, so a read-only store sees the column once a writer has migrated
  the ledger.

## Verification

- **Backend:** `tests/test_paper_fill_context_persistence.py` has 19 tests, including the read-only
  legacy ledger, `order_fill_summary`, and `get_orders` returning `fill` without the raw context.
  The paper broker, portfolio, sessions and allowlist suites still pass.
- **Live route:** a real `FMPPaperBroker` partial fill (15,000 ordered, capped to 10,000 at 5% of
  200k ADV, 4% daily vol) read back through `GET /pilots/paper-broker/orders`.
  - It returns `fill.impact_bps = 89.44`, which is 0.04·√0.05·10⁴, with `capped: true` and `adv_participation: 0.05`.
  - The keys match `PaperOrderFill` exactly.
- **Browser (headless Chromium, mock data):**
  - The Impact column shows "89.4 bps / 5.00% ADV".
  - The touch fills show "—" with "not charged: fill at the displayed touch" and "<0.01% ADV".
  - Details opens the fill block.
  - No console errors.
- **Gate:** the targeted tests and `local_ci --profile quick`, reported in the PR.
