# Persist paper `fill_context` so impact bps show up

## Context

`FMPPaperBroker._volume_plan` already measures, for every paper equity fill, the
participation-cap and square-root market-impact inputs: `impact_bps`, `impact_dollars`,
ADV, `participation`, `cap_basis`, notes and more. It returns them as
`OrderResult.fill_context` (`execution/fmp_paper_broker.py` ~L623-743). Nothing ever
writes that dict down. `paper_orders` has no column for it, so it is gone once the cycle
ends.

Two readers that #1490 added therefore show a hard-coded gap,
`IMPACT_REASON = "Impact and ADV participation are not recorded per order yet."`:

- `shared/research_diagnostics.py::build_fill_realism`, the Diagnostics bench card. Its
  "Impact" headline is `None`, and `detail.impact_bps` and `adv_participation` are `None`.
- `pilots/experiments.py::_detail_shell`, the Experiments sleeve drawer.
  `impact: {bps: None, reason: IMPACT_REASON}`.

**Goal:**

1. Store the broker's `fill_context` on each filled or partially filled `paper_orders` row.
2. Have both readers report impact (bps) and ADV participation, measured from those rows.
3. Keep honest gaps: orders recorded before this change, extended-hours fills at the touch
   (no impact charged), and ADV unknown are each a reason, never a 0.

This is a paper-ledger telemetry write. Fills, costs, cash and sizing do not change, and
no defaults change.

## Changes

### 1. Store: `data/paper_account_store.py`
- `PaperOrder.fill_context_json = Column(Text, nullable=True)`.
- **Migration** in `_ensure_account_exists`: add the column only if it is missing, after
  checking with `inspect(conn).get_columns("paper_orders")`.
  - Also split the existing chained `ALTER`s (`strategy_id` through `order_kind`) so each
    one runs only when its own column is missing.
  - Today, once `strategy_id` exists, the first `ALTER` raises and the four after it
    (`order_kind` included) are silently skipped. That is a latent bug in the same block,
    and the fix is cheap.
  - The lab ledger uses the same class (`execution/paper_lab_ledger.py`), so it gets the
    migration too.
- `apply_fill(..., *, fill_context_json: Optional[str] = None)` is keyword-only with a
  default of None, so every existing caller is unchanged.
  - It is forwarded to `_insert_order` **only on the success path** (~L2264). Reject rows
    carry no fill context.
- `_insert_order(..., fill_context_json=None)` sets it on insert. On update it sets it only
  when given, and never on the terminal-overwrite refusal path. A retry of a FILLED order
  is already a no-op, so the first context wins.
- The order listing dict (~L4487) gains nothing. This plan keeps the order-list API
  unchanged.

### 2. Broker: `execution/fmp_paper_broker.py`
- New module helper `_fill_context_json(fc) -> Optional[str]`.
  - Recursively turns non-finite floats into `None`, then runs `json.dumps(sort_keys=True,
    default=str, allow_nan=False)`.
  - Size guard: if the result is over 8 KB, `notes` is cut to its first entries and a
    truncation note is added.
  - Any exception returns `None` and logs a warning. Telemetry never blocks a fill, which
    is the same pattern as `context_kwargs`.
- In the `apply_fill` call: `**({"fill_context_json": fc_json} if fc_json else {})`. This is
  the same "forward only when set" pattern as `arm_kwargs`/`kind_kwargs`, so test fakes
  and other stores are unaffected.

### 3. One stdlib aggregator: new `pilots/fill_impact.py`
This module passes the pilots dependency-light allowlist on its base set (`json`, `math`,
`typing`).

`summarize_fill_impact(rows)` takes rows of `(fill_context_json, filled_qty,
filled_avg_price)` and returns:

```
{orders, recorded, impact_measured,
 impact_bps_weighted,      # notional-weighted mean bps = Σ(bps·notional)/Σ notional, measured orders only
 impact_bps_median,
 adv_participation_median, adv_participation_max,   # filled_qty / adv_shares from the context, ADV known only
 participation_measured,
 reason}                   # None when impact_measured > 0
```

**Reason precedence** (all honest, never 0):

| Situation | Reason |
|---|---|
| No orders | "no filled orders" |
| `recorded == 0` | "none of the N orders recorded fill context (orders before this change were not recorded)" |
| Recorded but none measured | the most common `impact_note`, e.g. "not charged: fill at the displayed touch (spread_paid)", or "impact not modelled (PAPER_FILL_MARKET_IMPACT_ENABLED off)" when the key is absent |

- A context that cannot be parsed counts as not recorded.
- `impact_bps` is used only if it is finite and ≥ 0.

### 4. Readers
- **`shared/research_diagnostics.py::build_fill_realism`**
  - A second query over the same window and statuses selects `fill_context_json,
    filled_qty, filled_avg_price, strategy_id`.
  - It runs only when `inspect(...).get_columns("paper_orders")` includes the column.
    Otherwise every row counts as unrecorded, so an old read-only DB still renders.
  - The "Impact" headline becomes `impact_bps_weighted` (bps). A new "ADV participation
    (median)" headline is a fraction.
  - `detail` gets `impact_bps`, `impact_bps_median`, `adv_participation`, `impact_measured`,
    `impact_recorded` and `impact_reason`, plus per-strategy `impact_bps` in `by_strategy`.
  - The sample text says which orders count: regular-hours fills with impact modelled.
  - The constant `IMPACT_REASON` is removed.
- **`pilots/experiments.py`**: new `_impact(engine, sid)`, a sibling of `_partial_fills`
  with the same column guard and `strategy_id` filter.
  - It is called wherever `_partial_fills` is called, including the no-peek branch.
    Impact bps are execution realism, not an outcome, the same as partial fills.
  - Returns `{bps, bps_median, adv_participation, measured, orders, reason}`.
  - The shell keeps `bps: None` with a "detail unavailable" reason.

### 5. Webapp
- `webapp/src/api/types.ts`: extend the sleeve-detail `impact` type and the fill_realism
  detail type with the new fields, `number | null` plus `reason`.
- `webapp/src/api/mock.ts`, honest fixtures:
  - one sleeve with measured impact, for example `3.2 bps, 41 of 80 orders`;
  - one with `bps: null`, reason "none of the 12 orders recorded fill context…";
  - the fill_realism card with a measured headline.
- `SleeveDetailDrawer.tsx`: "Impact" shows `3.2 bps (41 of 80 orders measured)`, plus an
  "ADV participation" row (median, %). Otherwise it shows `— reason`, as it does today.
- The Diagnostics bench renders headlines generically, so it needs no code change. Check
  that by eye.

### 6. Docs and artifacts
- `docs/architecture/execution.md`, "What it reports": the context is now persisted to
  `paper_orders.fill_context_json` (filled and partial rows only, from this change on;
  older rows NULL).
- `docs/architecture/data-layer.md`: the paper_orders column.
- `docs/architecture/testing.md`: the new test file.
- `.claude/paper_fill_context_persistence_{implementation_plan,task,walkthrough}.md`.
- CLAUDE.md is unchanged, because no rule changes.

## Tests
- **New `tests/test_paper_fill_context_persistence.py`:**
  - `apply_fill` stores the JSON, and a reject row stores none.
  - A FILLED retry keeps the first context.
  - Migration on a legacy `paper_orders` table that lacks `order_kind` and
    `fill_context_json` adds both. This pins the split-`ALTER` fix.
  - The broker end to end, using the `tests/test_paper_volume_aware_fills.py` fixtures: a
    regular-hours fill persists `impact_bps` equal to `OrderResult.fill_context["impact_bps"]`.
  - A NaN in the context is stored as null.
  - Serialization failure: the fill still succeeds with NULL context.
  - `summarize_fill_impact`:
    - notional weighting;
    - median;
    - each reason branch;
    - unparseable JSON;
    - negative or NaN bps ignored.
- **Update** `tests/test_research_diagnostics.py` (the L600-610 fill_realism case): cover a
  measured headline, the no-column fallback, and the unrecorded reason.
- **Update** `tests/test_pilots_experiments.py` (L455): cover measured impact and the
  unrecorded reason.
- **Run the existing suites:**
  - `test_paper_volume_aware_fills.py`
  - `test_batch3_review_fixes.py`
  - `test_paper_trade_entry_exit_context.py` (its signature-subset check)
  - `test_paper_account_store*.py`
  - `test_fmp_paper_broker*.py`
  - `test_pilots_strategy_matrix.py` (the allowlist guard)
  - `test_process_global_cache_isolation.py`
  - the webapp vitest for `SleeveDetailDrawer` and `DiagnosticsBench`

## Verification
- Targeted pytest, as listed above, shown green.
- `make local-ci ARGS="--profile quick"`, because this is runtime code: lint, webapp
  typecheck/test/build, bandit, ML leakage.
- Webapp: `npm run --prefix webapp typecheck`.
  - `npm run dev` (mock) and a headless Playwright check of the Experiments drawer and the
    Diagnostics bench fill_realism card: the values render and the console has no errors.
- Live-shape check: build a temp `PaperAccountStore`, run one fill through
  `FMPPaperBroker` with stubbed liquidity and a stubbed quote, then call
  `build_fill_realism(store=…)` and the experiments detail. Confirm real numbers come out.
- Branch `callingallships/epic-cerf-3aogqo`, draft PR with the local_ci table, then merge
  after self-review per CLAUDE.md rule 5 and sync main.
