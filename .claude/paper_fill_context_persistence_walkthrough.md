# Paper fill-context persistence — walkthrough (2026-11-27)

Plan: `.claude/paper_fill_context_persistence_implementation_plan.md`.
Follow-up listed in the UI rewire (#1490): "persist fill_context so impact bps show up".

## The gap

`FMPPaperBroker._volume_plan` measures every paper equity fill:

- the participation cap,
- ADV,
- the square-root impact (`impact_bps`, `impact_dollars`),
- notes.

It returned all of that as `OrderResult.fill_context` and then threw it away: `paper_orders` had
nowhere to keep it. So the Diagnostics bench `fill_realism` card and the Experiments sleeve drawer
both printed "Impact and ADV participation are not recorded per order yet."

## What changed

| File | Change |
|---|---|
| `data/paper_account_store.py` | New nullable `PaperOrder.fill_context_json`. `apply_fill(..., *, fill_context_json=None)` stores it on the filled or partial row only; reject rows never carry it, and a FILLED retry is still a store no-op, so the first context stays. The legacy `paper_orders` migration now adds each missing column on its own (see below). |
| `execution/fmp_paper_broker.py` | `_fill_context_json()` writes strict JSON: non-finite numbers become null, notes are cut past 8 KB, and it never raises (on failure it logs and the fill goes ahead). The result is forwarded to `apply_fill` only when there is one, the same pattern as `experiment_arm`/`order_kind`. |
| `pilots/fill_impact.py` (new, stdlib only) | `summarize_fill_impact(rows)` returns notional-weighted impact bps, median bps, median and max ADV participation (`filled_qty / adv_shares`), the counts (`orders`/`recorded`/`impact_measured`) and a reason. |
| `shared/research_diagnostics.py` | `fill_realism` gets the headlines "Impact (notional-weighted)" (bps) and "ADV participation (median)" (fraction). The detail gets `impact_bps`, `impact_bps_median`, `adv_participation(_max)`, `impact_measured`/`impact_recorded`, `impact_reason`, and per-strategy `impact_bps`. A ledger with no column yet renders with `NO_COLUMN_REASON`. |
| `pilots/experiments.py` | `_impact(engine, sid)` is a sibling of `_partial_fills`. It runs everywhere `_partial_fills` does, including the no-peek branch, because impact is an execution cost, not an outcome. Shadow legs give "shadow legs place no orders". |
| `webapp/src/api/{types,mock}.ts`, `SleeveDetailDrawer.tsx` | `impact` gains `bps_median`, `adv_participation`, `measured`, `orders`. The drawer shows "3.2 bps (notional-weighted, 41 of 62 orders measured)" and a new "ADV participation" row. The mocks cover measured, unrecorded and unavailable sleeves, and a measured bench card. |

### Honesty rules (CONSTRAINT #4)

- Only a finite `impact_bps` ≥ 0 counts as measured.
- These are reasons, never 0 bps:
  - a row with no stored context ("orders filled before fill contexts were stored are not recorded");
  - an extended-hours fill at the touch ("not charged: fill at the displayed touch");
  - ADV unknown;
  - impact modelling switched off.
- A measured order with unknown notional is kept in the median but left out of the weighted mean, and the reason says so.

### Latent bug fixed on the way

`_ensure_account_exists` added `strategy_id`, `pilot_id`, `experiment_arm`, `leg_group_id` and
`order_kind` inside one `try`. Once `strategy_id` existed, its `ALTER` raised and the four after it
were never attempted. A ledger that already had `strategy_id` but predated `order_kind` would never
have gained `order_kind`. Each column is now added only when it is missing, and
`test_migration_adds_every_missing_paper_orders_column` pins this.

## Behaviour

- Fills, costs, cash, sizing and gates are unchanged, and no setting or default changed.
- Paper ledgers only: main and lab, since they share the class.
- Real money and the Robinhood queue are untouched.

## Verification

- **New and changed tests:**
  - `tests/test_paper_fill_context_persistence.py` (15 tests);
  - the `fill_realism` cases in `tests/test_research_diagnostics.py`;
  - the drawer impact case in `tests/test_pilots_experiments.py`;
  - the pinned `apply_fill` keyword set in `tests/test_paper_trade_entry_exit_context.py`.
- **Live-shape check:** a temp ledger and the real `FMPPaperBroker` (quote and liquidity stubbed),
  then the real readers.
  - AAPL 500 sh: 3.16 bps. MSFT 4,000 sh: 8.94 bps.
  - Bench and drawer both report **8.30 bps notional-weighted**, which matches the hand calculation
    (3.16·$75k + 8.94·$600k) / $675k.
  - ADV participation median: 0.1125%.
- **Browser (headless Chromium, mock):** the drawer shows "3.2 bps (notional-weighted, 41 of 62
  orders measured)" and "0.41% of ADV (median order)". `main_pipeline` shows the unrecorded reason.
  The bench card shows 2.90 bps / 0.4%. No console errors.
- **Gate:** targeted tests, the full offline suite and `make local-ci --profile quick`. Results are in the PR.

## Not done / follow-ups

- The Paper Broker order list (`/pilots/paper-broker/orders`) does not show the per-order context.
  That would be a new column on an existing screen if wanted.
- Rows from before this change stay NULL. There is no backfill, because the context cannot be rebuilt
  honestly after the fact.
