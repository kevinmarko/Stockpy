# Paper-sleeves ledger PR 2: the switch (walkthrough)

Plan: `.claude/paper_sleeves_ledger_implementation_plan.md` (its last section, operator answers
2026-11-30 + Fable amendments F1–F9, overrides the rest). PR 1 walkthrough:
`.claude/paper_sleeves_ledger_walkthrough.md`. Tracker: `.claude/paper_sleeves_ledger_task.md`.

## What changes

From the ET session of `PAPER_SLEEVES_LEDGER_SWITCH_DATE` (**default now 2026-12-07**) the three
sleeve runners route their orders:

* `execution/sleeve_ledgers.py` (new). `resolve(now, main_broker=, sleeves_broker=)` gives a
  `SleeveLedgers` in mode `main` (before the date: exactly the old behaviour), `routed` (entries
  to the sleeves ledger, exits to the ledger that holds the position) or `entries_blocked` (date
  reached but the sleeves ledger disabled / unavailable: no sleeve entry anywhere, exits on main
  still run, no marker). It owns the per-ledger `OrderManager` (one `PreTradeRiskGate` each), the
  union reads (`union_call`, `_merge`), `open_positions` (DB reads, one price prewarm over both
  ledgers' symbols, F7), `ensure_marked` (calls `mark_switched` once, with the cycle's UTC `now`),
  `tag` / `ledger_of`, and `coid_timestamp` (+366 days on the sleeves ledger, F9).
* **Forward tests** (`execution/forward_test_sleeves.py`, operator Q3 + F1): at the switch each
  SPY position on main is closed (`decision_context.close_reason = "ledger_switch"`) and the target
  is planned on the sleeves ledger. The open is sent only after `_main_flat` re-reads main as flat
  for that sleeve; a capped (partial) close stops there ("not flat yet") and the next cycle closes
  the rest, then opens. No opposite signs across ledgers. Traded-today is the union, so a
  switch-day restart does nothing twice.
* **Module sleeves** (`execution/module_sleeves.py`): union state; buys to sleeves; a sell is split
  over the ledgers holding the name, main first; a name held on main is never bought on sleeves;
  max hold counts from the legacy entry; cash and the 0.40 cap base from the sleeves ledger.
* **Rule-arm sleeves** (`execution/rule_arm_sleeves.py`): `_read_cycle_state_union` merges the
  sleeves' stats, cooldowns, fees, income, indicators and open timestamps over both ledgers;
  main_pipeline's open timestamps and BUYs today stay main-only. Account, SOD and short reserve
  from the sleeves ledger; `reserve_frac` 0 after the switch (S3 amendment 9;
  `report.main_cash_reserve_fraction`); capacity rows carry `ledger` (main before the switch).
* **Marker:** `mark_switched` also stores `recorded_at` (wall clock at insert); the main-ledger
  refusal text cites `switched_at_utc` once the marker is known in-process.
* **Daemon:** `_ensure_paper_sleeves_ledger` logs `switch_overdue_warning()` as a WARNING.
* **Conftest:** the session baseline pins `PAPER_SLEEVES_LEDGER_SWITCH_DATE=None`, so no test
  inherits the new 2026-12-07 default (or an operator `.env` date).

## Readers

Pooled (rows tagged `ledger`; order `(exit_ts, ledger, trade_id)`, main first, F4; round trips
merged within one ledger): `module_sleeve_study.load_rows` / `study_trips` (M1),
`rule_study_read._load_closed_trades`, `_load_sleeve_legs`, `_capacity_by_arm` (+ per-ledger
context, F5), `pilots/paper_outcomes.py`, `pilots/forward_tests.py` (`held_qty_by_ledger`,
`ledgers`), `pilots/experiments.py` (`ledgers.sleeves`, row `ledger`, `legacy_open_on_main`),
`pilots/strategy_report_card.py`, `signals/sleeve_ic_crosscheck.py`, `pilots/paper_portfolio.py`
(`ledgers` block, rows `ledger`, main totals unchanged), `pipeline/advisory_inputs.py::_rule_arm_sleeve_symbols`.
Helpers in `execution/paper_sleeves_ledger.py`: `sleeves_reader_store` / `sleeves_reader_url` /
`reader_stores` / `pooled_rows`: None before the switch when there is nothing to read; raise
`SleevesLedgerUnreadable` once the switch is in effect (never a main-only undercount).

Disclosed main-only: `pilots/today_changes.py`, `pilots/fill_impact.py`, the experiments
detail's partial-fill / impact figures. Pinned main-only (AST guard): `scripts/feature_freeze_status.py`,
`pilots/readiness.py`, `sizing/kelly.py`, `transactions_store.py`, `ml/training_data.py`,
`scripts/paper_backtest_reconcile.py`, `pilots/sector_gap.py`.

## Deviations from the plan (disclosed)

* Legacy exits on main run with `RiskContext(account=None, start_of_day_equity=None)` instead of
  plan §2.3's read-only main SOD context: a reduction needs neither, and it avoids a second SOD
  read per cycle.
* No `pilots/sleeve_ledgers.py` twin: the pilots readers use `paper_sleeves_ledger`'s pooled helpers
  (already allowed by the strategy-matrix import allowlist).
* A reader whose main database has no readable marker lets the date decide (no raise); only a date
  moved later after a real switch could then undercount.
* `forward_test_rows` reports `avg_entry_price` None when a sleeve holds on both ledgers.
* `pilots/paper_portfolio.py` marks sleeves-only symbols through the store (an API read, not the
  cycle), which can fetch quotes for names main does not hold.
* The forward-test "flip / split_orders" machinery of plan §2.3 is replaced by Q3's close-and-reopen.

## Tests

New: `tests/test_paper_sleeves_ledger_forward_test.py` (6), `..._module.py` (4), `..._rule_arm.py`
(3), `..._switch.py` (17, incl. 7 AST pins); `tests/test_paper_track_record_integrity_e2e.py` +1.
Updated existing pins: the switch-date default (`tests/test_paper_sleeves_ledger.py`), the
experiments ledger set and portfolio key set, the forward-test risk-skip allowlist
(`execution/sleeve_ledgers.py`).

Mutation checks (each fails at least one new test): drop the F1 flat wait; keep the 10% reserve
after the switch; drop the coid offset; drop the forward-test or module blocked-mode entry filter;
drop the sleeves union in `load_rows`; no raise after the switch in the reader; sleeves-first tie
order in M1 trips; a `paper_sleeves_ledger` import in `sizing/kelly.py`.

## Operator steps

Merge, deploy, restart the daemon before 2026-12-07 (RUNBOOK §3.37), then check
`python scripts/paper_sleeves_ledger.py --status` after the first regular-hours cycle on the date.
