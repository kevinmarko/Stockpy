# Paper corporate actions — walkthrough

Plan: `.claude/paper_corporate_actions_implementation_plan.md`. Write-up:
`docs/known_issues/paper_corporate_actions_2026_11.md`.

## What changed, file by file

* `data/fmp_client.py` — `splits(symbol)`: stable `/splits` through the one shared `_fmp_get`
  (throttle, retry, breaker, 403 latch). Shape checked through the FMP connector (NVDA:
  `{symbol, date, numerator: 10, denominator: 1, splitType}`).
* `data/paper_account_store.py`
  * Models `PaperCorporateAction` (PK symbol/ex_date/action_type — the exactly-once guard),
    `PaperCorporateActionEffect` (per position), `PaperCorporateActionCheck` (fetch markers),
    created by the store's existing `create_all`.
  * `apply_split`: one transaction — event row, positions held before the ex-date start get
    `qty × r` / `avg ÷ r`, entry snapshot rebased (`entry_price`, `qty`, `atr_at_entry`, originals
    under `key_indicators.corporate_actions`), open `rule_shadow_legs` opened before the ex-date
    rebased by raw SQL in the same transaction. Skips (effect row + ERROR): unknown entry_ts,
    FILLED orders at/after the ex-date start.
  * `accrue_dividend`: eligible qty = `_qty_at_prior_close` (walk back later fills and applied
    splits, newest first) × raw dividend; signed by side; pay date = FMP `paymentDate` or the
    ex-date. `pay_due_dividends(today)`: accrued → paid with the cash, one transaction.
  * Equity (`get_account`, `get_account_and_positions`) adds unpaid accruals; buying power does not.
  * `closed_trade_stats_by_strategy` unchanged (closed trades only); income via
    `corporate_action_income_by_strategy` (review item 2).
* `execution/paper_corporate_actions.py` — the runner: watchlist (positions of every strategy +
  open shadow legs, earliest anchor per symbol), per symbol splits then dividends, once per ET
  session, `may_persist` before every write, then payments.
* `execution/rule_arm_sleeves.py::_realized_since` — adds income with ex-date on/after the
  re-base start.
* `pipeline/production_steps.py::PaperCorporateActionsStep` + `main_orchestrator.py` — runs right
  after `AsyncDataFetchStep`; skips synthetic/abandoned/dry-run; never raises.
* `settings.py` / `shared/env_io.py` — `PAPER_CORPORATE_ACTIONS_ENABLED` (default True).
* Tests: `tests/test_paper_corporate_actions.py` (47); `tests/test_orchestrator_daemon.py` step
  order pin updated. Regenerated `docs/settings_field_census.*`, `docs/settings_liveness.json`.

## Sleeve state check (brief item)

The three sleeve modules read qty/avg from `paper_positions` every cycle
(`forward_test_sleeves.py:641`, `module_sleeves.py:583`, `rule_arm_sleeves.py` via the store).
Their JSON files hold targets, exposures, scores, capacity skips and no-row sessions — no
quantities or entry prices — so nothing there needs adjusting. The per-share values that are
cached elsewhere (entry-snapshot ATR for the ATR stops, rule-shadow anchors) are rebased.

## Verified

* `tests/test_paper_corporate_actions.py`: 47 passed.
* Every `tests/test_*.py` importing the paper store or broker (58 files) + daemon step order,
  settings census/liveness, fmp_client, module/rule-arm/forward-test sleeves, docs sync:
  **2995 passed, 3 skipped**.
* `scripts/local_ci.py --profile quick`: all selected steps passed (table in the PR).
* Fixture before/after (zero-cost fills, script in the session scratchpad): split 4:1
  −$7,500.00 → $0.00; long $1 dividend −$100.00 → $0.00 at the ex-date, +$100.00 cash on the pay
  date; short +$100.00 → $0.00, −$100.00 cash on the pay date.

## Not verified

* That the operator's FMP plan serves `/splits` (connector-checked only). Out of plan = every
  split fetch fails closed with a WARNING each cycle.
* No live daemon cycle was run.

## Review round 1 (coordinating session, 2026-11-25)

1. **Visibility** — `snapshot_summary` → `state_snapshot.json` `paper_corporate_actions`
   (orchestrator-only, pinned in `tests/test_state_snapshot_parity.py`): counts, `fetch_failed`,
   `unknown_entry_ts`, `new_attention`, and the ledger's outstanding `attention` items every
   cycle; one high-priority `alerting.notify` per newly found item.
2. **Contract** — `closed_trade_stats_by_strategy` reverted to closed trades only (no
   income-only rows). Consumers checked: `forward_test_sleeves.py` (`SleeveState.income_pnl`,
   report `income_pnl`), `module_sleeves.py` (`plan_module_sleeve(income_pnl=)`, report),
   `rule_arm_sleeves.py` (`_Sleeve.income`, since-start income by ET ex-date, report),
   `pilots/forward_tests.py` (`income_pnl`, None when unreadable). No gate reads
   `realized_pnl` other than sleeve equity; every consumer uses `stats.get(sid) or {}`.
3. **Late split** — `_rebase_split_through_fills` rebuilds the basis exactly; old-basis closes
   flagged, unrebuildable fills skipped loudly. Both in the snapshot and pushed once.
4. **Per-symbol isolation** — `_process_symbol` in its own try/except; `error:SYM`, no
   marker, retried next cycle.
5. **Open orders** — none can rest: only FILLED/REJECTED rows are stored; `ACCEPTED` is an
   in-memory dry-run/duplicate result; `cancel_order` returns False. Nothing to adjust.

Also merged `origin/main` (no force-push): took main's generated settings artifacts (#1462:
PRs leave them alone) and kept both sides' rows in `docs/known_issues/README.md`.
