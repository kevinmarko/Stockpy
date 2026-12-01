# Plan: move the paper sleeves to their own ledger (`sleeves`) — slug `paper_sleeves_ledger`

Operator decision 2026-11-30: MOVE (not copy). From a switch date, sleeve entries open only on the new ledger;
legacy sleeve positions on main wind down there (exits keep working, no forced close); main becomes
main_pipeline + Manual only. Drafted by a planning agent at main fa89064d2 / PR #1590 @ 693d19395.
Paths relative to the repo root.

## 0. Measured facts
- Forward-test sleeves (`execution/forward_test_sleeves.py`, ids `execution/forward_test_ids.py`): 16 variants
  (8 strategies) × `FORWARD_TEST_SLEEVE_CASH` $20k = $320k; SPY only; MACD_LongShort / RSI14_LongShort can short
  (proceeds reserved + 5% `SHORT_COLLATERAL_CUSHION`; `sleeve_short_reserve` feeds
  `main_orchestrator._spendable_cash_after_sleeve_shorts`); cap `FORWARD_TEST_MAX_ACCOUNT_FRACTION` 0.30 × equity.
- Module sleeves (`execution/module_sleeves.py`): 18 modules + `module/control_random` = 19 × `MODULE_SLEEVE_CASH`
  $15k = $285k; long-only; never resized; `MODULE_SLEEVE_MAX_HOLD_DAYS` 10 weekdays; cap 0.40 × equity.
- Rule-arm sleeves (`execution/rule_arm_sleeves.py`): 6 (S3 arms A,B,C,F,G,H) × `RULE_ARM_SLEEVE_CASH` $45k = $270k;
  cap 0.30 × equity; buys leave 10% of equity for main_pipeline (`MAIN_PIPELINE_CASH_RESERVE_FRACTION`); reads
  main_pipeline's book from the same store.
- Main: `FMP_PAPER_STARTING_CASH` $1M (~$994.6k 2026-11-25); the three caps total 1.0 × equity.
- Every runner today: `FMPPaperBroker(quote_book=...)` on main, `broker.get_open_positions()` (marks all of main),
  SOD on ledger "main", own `PreTradeRiskGate`/`OrderManager`; module + rule-arm use a `RateWindowPacer`.
- Lab template: `execution/paper_lab_ledger.py`, `PaperAccountStore(ledger=)` guards (`_ledger_refusal`,
  `_refuse_wrong_ledger`, same-DB refusal, no bridge), broker step-1a refusal in `execution/fmp_paper_broker.py`,
  `start_of_day_equity.LEDGER_FILENAMES`, `PaperCorporateActionsStep._run_lab`,
  `desktop/daemon_runtime.py::_ensure_paper_lab_ledger`, conftest redirects (~1317, ~1576), `pilots/paper_broker.py`
  LEDGERS/_read_store, API `PaperLedgerParam` (~6779), webapp `PaperLedger`/`LabLedgerPanel`,
  `pilots/experiments.py::_load_lab` + `ledgers` block.

## 1. The ledger
1.1 `execution/paper_sleeves_ledger.py` (only opener; mirrors paper_lab_ledger): `LEDGER="sleeves"`,
`sleeves_ledger_url()` → (None, reason) when disabled/unavailable; `open_sleeves_store(readonly=, shared_engine=)`;
`open_sleeves_broker(quote_book=)`; `ensure_sleeves_ledger()` (seeds once, no orders); `starting_cash()`;
`set_starting_cash(new, actor=, reason=)` refused once any order/position/closed trade, audited in
`paper_sleeves_cash_changes`; `switch_date()`, `entries_moved(now)` (date reached OR marker), `mark_switched(now,
actor)`; `sleeves_status(now)` (available, reason, switch_date, switched, starting cash, # legacy sleeve positions on
main, DB-only). CLI `scripts/paper_sleeves_ledger.py --status | --set-starting-cash N --reason ...`.
1.2 `db_config.py`: `PAPER_SLEEVES_DB_FILENAME="paper_sleeves.db"`, `resolve_paper_sleeves_database_url(main_url=None)`:
`PAPER_SLEEVES_DATABASE_URL` override, else sibling SQLite when main is SQLite, else (None, reason) (Postgres w/o
override fails closed). Refuses a URL equal to main OR lab; lab resolver refuses the sleeves URL symmetrically.
1.3 Settings: `PAPER_SLEEVES_LEDGER_ENABLED=True`; `PAPER_SLEEVES_STARTING_CASH=1_000_000` (gt 0, seeds only;
ALLOWED_KEYS; "Paper sleeves ledger" group in `_PAPER_BROKER_GROUPS`, mock.ts mirror);
`PAPER_SLEEVES_LEDGER_SWITCH_DATE="2026-12-07"` (provisional; BOOTSTRAP_KEYS — a live change would split a session's
routing; not GUI-writable); `PAPER_SLEEVES_DATABASE_URL=None` (SECRET_KEYS + BOOTSTRAP_KEYS like
PAPER_LAB_DATABASE_URL). Reword the three `*_MAX_ACCOUNT_FRACTION` and cash/enabled descriptions to "of the sleeves
ledger's equity (from the switch date)"; no value changes.
Cash reasoning: base notional $875k; peak ≈ min(notional, cap) per family ≈ $300k+$285k+$270k; $1M gives ~14%
headroom and keeps the caps' dollar values where settings.py / S3 amendment 8 computed them (0.30×$1M ≈ $298k vs
$270k); $900k → zero rule-arm headroom. PR states current per-family gross/cash use (DB-only read). No cash moved out
of main (Q1).
1.4 Store guards (`data/paper_account_store.py`): `_LEDGERS` += "sleeves"; constructor: explicit `db_url`, not main/lab
DB, never starts the bridge. `_ledger_refusal(strategy_id, *, opening=None)`:
| ledger | lab/ id | sleeve id (`is_paper_sleeve_strategy`) | other (main_pipeline, manual, untagged) |
| main | refuse | before switch: allow; on/after: allow only `opening is False` | allow |
| lab | allow | refuse | refuse |
| sleeves | refuse | allow | refuse |
`apply_fill` computes `opening` under the account lock from the existing (symbol, strategy_id) row (no row / same
direction add / crossing zero = opening; a flip is refused on main, the runner splits it); refusal writes nothing.
`apply_multi_leg_fill`/`apply_roll_fill` refuse sleeve ids on main after switch; `record_entry_snapshot` ValueError on
main for sleeve ids after switch; `retag_position` refuses sleeve ids either direction on main after switch and
non-sleeve ids on sleeves. Sticky marker: main-DB table `paper_ledger_switches` (own metadata, not
`Base.create_all`), insert-once by `mark_switched()` on the first runner cycle on/after the date; moving the date
later cannot reopen main entries.
1.5 Broker step 1a: `store.ledger_refusal_for_intent(intent)` (lock-free read for `opening`) → REJECTED "sleeve entries
trade only on the sleeves ledger since <date>" before any quote fetch; `apply_fill` stays authoritative.
1.6 SOD: `LEDGER_FILENAMES["sleeves"]="start_of_day_equity_sleeves.json"`; with #1590 callers use
`for_risk_gate(sleeves_account, ALL sleeves-ledger positions, now, ledger="sleeves", record=...)`.
1.7 Corporate actions: `_run_sleeves` (copy of `_run_lab`, only when the file exists),
`context_extras["paper_corporate_actions_sleeves"]`; one per-step memo around `fetch_splits`/`fetch_dividends`
shared by main, sleeves, lab runs (one FMP fetch per symbol per cycle across ledgers; lab benefits too). Legacy
positions on main keep main's corporate actions.
1.8 Marking (no new FMP source): regular hours via `pilots.price_provider.get_latest_prices` (one `/batch-quote` for
cache misses, 30 s TTL); extra cost ≤ one batch request per sleeve runner per cycle (3) when TTL expired between
reads; symbols priced unchanged. Mitigation: discover legacy positions DB-only (`open_positions_by_strategy`) and
mark main only while legacy exists. Extended hours: shared `ExtendedQuoteBook` passed to `open_sleeves_broker`: zero
extra.
1.9 `desktop/daemon_runtime.py::_ensure_paper_sleeves_ledger()` at start; conftest session redirect
(`session_paper_sleeves.db`) + autouse per-test redirect of the resolver.

## 2. Switch mechanics
2.1 Keyed to the ET session date. Before: unchanged. On/after: entries → sleeves only; exits → the ledger holding the
position; never migrate positions. Sleeves ledger disabled/unavailable after switch: no sleeve entries anywhere
(`sleeves_ledger_unavailable`), legacy exits on main continue, sleeves-ledger positions held + logged. First cycle
on/after the date calls `mark_switched()` idempotently.
2.2 `execution/sleeve_ledgers.py::SleeveLedgers`: opens main broker (legacy exits, main_pipeline book) + sleeves broker;
positions tagged by ledger; union reads (closed-trade/round-trip stats summed, corporate-action income summed,
strategies_with_(partial_)orders_between unioned, entry_ts keyed (sid, SYM, ledger) with merged view);
`route(order)` → (broker, OrderManager): one PreTradeRiskGate per ledger, ONE RateWindowPacer per runner across both.
Pilots lazy-import twin `pilots/sleeve_ledgers.py` (strategy-matrix import allowlist).
2.3 Per runner.
- Forward test: held qty = main legacy + sleeves; `plan_sleeve` unchanged on combined state; new `split_orders`:
  reduction consumes main legacy first, then sleeves; increase → sleeves; flip = close main fully, close sleeves
  fully, then open on sleeves (open only if both closes did not fail; keep flip coid_ts bump). traded_today/
  capped_today unions; sleeve equity sums both ledgers' realized+income+unrealized; gross cap: union gross ≤ fraction ×
  sleeves equity; new BUY cash = sleeves cash − sleeves short reserve; legacy short cover pays from main cash. Two
  RiskContexts: main (main account, the sleeve's main positions, main SOD read-only `record=False`) and sleeves.
- Module: union states; selection/plans unchanged (never re-buys a name held anywhere); exits by holding ledger, buys
  → sleeves; cash check on sleeves; cap union gross vs fraction × sleeves equity; max-hold from original entry_ts
  (legacy leaves main within ~10 weekdays).
- Rule-arm: `run_rule_arm_sleeves` takes both stores; `_read_cycle_state`: main_pipeline main_open_ts + BUYs today from
  main; sleeve stats/income/entry fees/cooldown stops/sleeve_open_ts from both (summed); entry indicators from the
  holding ledger. Exits by ledger, entries → sleeves; account/cash/short reserve from sleeves;
  MAIN_PIPELINE_CASH_RESERVE_FRACTION not applied on sleeves (Q4); cap union gross ≤ 0.30 × sleeves equity;
  `capacity_skips.jsonl` rows gain `ledger`. Universe source 7 (`pipeline/advisory_inputs.py::_rule_arm_sleeve_symbols`)
  reads both ledgers (else no row → no ATR stop).
2.4 Idempotency: client_order_id unchanged, FILLED dedup per ledger; session-date routing keeps retries on one ledger;
mid-switch-day restart after old code placed sleeve orders on main: union reads (positions, traded_today, BUYs
today, frozen module selection) stop re-buys; those fills become legacy. mark_switched / ensure insert-once. RUNBOOK:
daemon restart before the date.
2.5 main_pipeline: `_spendable_cash_after_sleeve_shorts` unchanged (still reserves legacy forward-test shorts on main;
None when none); docstring update. `main_pipeline_risk_positions` unchanged. Disclosed: main free cash grows as legacy
exits; main daily-loss and #1590 unpriced exposure exclude new sleeve holdings; legacy sleeve rows still count in
main's unpriced exposure during wind-down.

## 3. Study continuity
- M1 pools both ledgers (a trip is one position on one ledger; module sleeves never top up; metric ledger-free; all
  sleeves + control switch together, week-clustered pairing holds); per-ledger counts context only, no per-ledger
  means before the read; blinding (`BLIND_CUTOFF`, `pilots/m1_blind.py`) applies to both. Dated note: decision, what
  happens (entries on paper_sleeves.db with own cash, legacy exits on main, cap 0.40 × sleeves equity, no competition
  for main_pipeline cash, gates use sleeves equity), read pools, unchanged list (groups, metric, eligibility, n, read
  point, hard stop, bootstrap, Holm, floor, decision rule, blinding), threats addition (cash/cap environment changed
  mid-sample for every sleeve and control alike).
- S3 Stage 2 (sleeves only; shadow read untouched): pooled legs; all arms switch together; book weight unchanged.
  Dated note: arm A still mirrors main_pipeline's book from main; 10% main reserve dropped on sleeves
  (`main_cash_reserve` capacity reason can't occur after); 0.30 cap on sleeves equity incl. legacy gross; account
  gates use sleeves ledger; capacity rows carry `ledger`; capacity/coverage over both ledgers. Unchanged: arms,
  metric, read point, decision rule, shadow read, sleeve-read method, SLEEVE_CONTRADICT_SE, voids, recorded sessions.
  Update Status header + Stage 2 "Sizing" (~line 580). `docs/experiments/README.md` ~66.
- Forward tests: not pre-registered; dated note in execution.md + walkthrough. Lab unaffected. S4–S6 later sleeves
  start on the sleeves ledger.

## 4. Readers
PR 2 (with routing): `_rule_arm_sleeve_symbols` (union); `module_sleeve_study.load_rows` + `scripts/module_sleeve_read.py`;
`rule_study_read._load_closed_trades` + sleeve-leg loaders (snapshots per ledger), `scripts/rule_study_report.py`,
`rule_study_promotion.py` (main_pipeline reads stay main); `pilots/paper_outcomes.py::_read_all` (sleeve rows from
both, main_pipeline from main only; feeds `signals/dynamic_weights.py` paper factor + `scripts/paper_outcome_report.py`);
`pilots/forward_tests.py::forward_test_rows` (+ `ledgers`); `pilots/experiments.py` (+ `ledgers.sleeves`, row `ledger`
"sleeves"|"main"|"main+sleeves", `legacy_open_on_main`; lab_scoreboard unchanged); `pilots/strategy_report_card.py`;
`signals/sleeve_ic_crosscheck.py::_read_sleeve_trades`.
PR 3: `pilots/paper_broker.py` LEDGERS += sleeves; API `PaperLedgerParam` += "sleeves" (account/positions/orders/
closed trades); `pilots/paper_portfolio.py` rows `ledger` + per-ledger totals (main totals unchanged);
`pilots/paper_sessions.py` ledger param; webapp `PaperLedger`, client, mock parity, Sleeves-ledger panel (generalise
`LabLedgerPanel`), experiments ledger badge.
Main-only on purpose (pinned): `scripts/feature_freeze_status.py`, `pilots/readiness.py`, transactions bridge,
`sizing/kelly.py`, ML paper features (`MODEL_TRADE_STRATEGIES`), `scripts/paper_backtest_reconcile.py`,
`pilots/sector_gap.py` (disclose).

## 5. Interaction with #1590
#1590 lands first. Rebase points: `start_of_day_equity.py` (add "sleeves"; `for_risk_gate` takes `ledger=`); the three
runners' SOD blocks (call for_risk_gate twice: sleeves `ledger="sleeves"` with all sleeves positions, main
`record=False` for legacy-exit context); `paper_account_store.py` (separate regions; sleeves store reports
`unpriced_*` automatically); #1590's dated M1/S3 notes say "main ledger" — new amendments state sleeves ledger from the
switch.

## 6. Tests and docs
PR 1 `tests/test_paper_sleeves_ledger.py`: refuses main_pipeline/manual/untagged/lab ids; accepts the three families;
refuses main/lab DB urls (+ lab resolver refuses sleeves url); never starts bridge; Postgres w/o override fails
closed; seeds once; set_starting_cash refused after first order; main refuses new sleeve entries after switch
(3 families × buy-open/add/sell-open short/flip; record_entry_snapshot raises; retag refused); legacy exits still
work on main (partial/full sell, short cover, cash credited, original entry_ts); main allows entries before the
date; switch sticky once marked; broker rejects sleeve entry on main before quote fetch; separate SOD file;
corporate actions on sleeves + one fetch per symbol across ledgers; conftest `test_no_test_opens_real_paper_sleeves_db`.
PR 2: forward test (increase→sleeves, reduction main-first, flip, traded_today union, equity sum, legacy short cover
main cash); module (entries sleeves/exits where held, max-hold legacy entry_ts, no re-buy of name held on main, cash on
sleeves); rule-arm (legacy exit on main, entries on sleeves, main_pipeline book from main, BUYs today union, no main
reserve on sleeves, capacity rows ledger); all runners (ledger unavailable → no entries, exits run; switch-day restart
no double trade; one pacer); `tests/test_paper_track_record_integrity_e2e.py` extension + AST guard that
feature_freeze_status / readiness / kelly / transactions_store never import paper_sleeves_ledger; reader union tests;
registry/amendment pins.
PR 3: API `?ledger=sleeves` (+422 unknown), experiments `ledgers.sleeves`, report card, IC cross-check, portfolio
`ledger`, webapp panel + mock parity.
Docs: CLAUDE.md + AGENTS.md (pipeline-steps paragraph: forward-test/module/rule-arm steps on the separate sleeves
ledger from <date>, legacy winds down on main; generalise "separate paper ledger" to lab + sleeves; track-record
bullet); `docs/architecture/execution.md` new entry; RUNBOOK section (restart before date, `--status`, unavailable
behaviour, switch-day verification); M1/S3 amendments + experiments README; `.claude/paper_sleeves_ledger_*` artifacts.

## 7. PR split, defaults, risks
PR 1 inactive infra (ledger, DB, settings, guards keyed on date+marker, SOD, corporate actions + memo, daemon seed,
conftest, CLI). If PR 2 slips past the date: main refuses sleeve entries, old runners place nothing (fail closed),
exits work.
PR 2 the switch (routing, SleeveLedgers, all backend readers, universe source, amendments, CLAUDE/AGENTS,
execution.md). Defaults changed: cap base = sleeves equity; rule-arm 10% reserve dropped on sleeves; sleeve gates on
sleeves ledger; main_pipeline gains freed cash. Merge + daemon restart before the date.
PR 3 surfaces (Paper Broker sleeves tab, portfolio, sessions, API param, mock parity, RUNBOOK). Later follow-up: main
refuses every sleeve id once no legacy remains.
Risks: no restart before date; wind-down tail (forward-test constant-exposure SPY could stay on main for months;
rule-arm legacy exits only on stop/signal); legacy gross counts toward sleeves caps; legacy rows stay in main's
unpriced exposure during wind-down; a missed union reader (no ATR stop, stalled dynamic-weights input, M1/S3
undercount); paper capital doubles nominally; a (sid, SPY) split across ledgers = two round trips (don't merge);
pricing cost §1.8; Postgres needs PAPER_SLEEVES_DATABASE_URL; order rate same only via one shared pacer per runner;
CLAUDE/AGENTS change together.

## Operator questions (recommended answer first)
Q1 Starting cash $1,000,000, no cash moved out of main? (yes)
Q2 Switch date 2026-12-07 (Mon), PR 2 merged + daemon restarted before it? (yes)
Q3 Forward-test legacy tail: accept (no forced close), review after 60 sessions? (accept)
Q4 Drop the rule-arm 10% main_pipeline cash reserve for sleeves-ledger entries, disclosed in S3 amendment? (drop)
Q5 M1 and S3 Stage 2 pool both ledgers' trips, no per-ledger means before the read? (yes)

## Operator answers (2026-11-30) + Fable review amendments — OVERRIDE the sections above where they differ
Operator: Q1 $1,000,000, nothing moved out of main. Q2 switch 2026-12-07. Q4 drop the rule-arm 10% reserve on the
sleeves ledger (as a NUMBERED S3 amendment). Q5 pool both ledgers. **Q3 changed: forward-test sleeves get an
exception to "no forced close": at the switch, close every forward-test (SPY) position on main and reopen the target
exposure on the sleeves ledger** (forward tests are not pre-registered; removes the cross-ledger flip risk and the
`split_orders` / dual-context / dual short-reserve machinery). Module + S3 rule-arm legacy positions still wind down
naturally on main.
F1 Flip invariant: a sleeve never holds opposite signs across ledgers (test). With the forward-test exception this
   mostly disappears, but the forward-test switch must open on sleeves only after re-reading main as flat for that
   (sid, SPY) — a partially filled close (paper volume caps) must not leave a residual while the open lands.
F2 PR 1 ships with the switch date UNSET (guards dormant); PR 2 sets 2026-12-07.
F3 The honest switch instant is the `mark_switched` UTC marker: record it, show it in `--status`, cite it in the
   M1/S3 amendments (like `S3_REBASE_CUTOFF_UTC`); cache the marker in-process once true.
F4 Pooled rows are keyed `(ledger, trade_id)` and ordered `(exit_ts, ledger, trade_id)` with main first (M1 read
   point ordering `module_sleeve_study.py:276,294`; same for S3 legs/snapshot ids); state it in the amendments.
F5 S3: numbered amendment; report capacity/coverage per ledger period as context, keep the pooled 10% test.
F6 Readers: move the `pilots/paper_portfolio.py` union into PR 2; union or disclose `pilots/today_changes.py:146` and
   `pilots/fill_impact.py`; pin `api/state_api.py:155` + `pilots/dynamic_weights.py:222` via `load_rows`;
   the sleeves-account endpoint shows sleeves-only aggregate equity — aggregate only, disclose in the M1 amendment.
F7 Zero extra FMP calls: read both ledgers' open symbols DB-only, `get_latest_prices(union)` once, mark both from the
   cache; keep the corporate-actions memo. (FMP is over its bandwidth limit — this matters.)
F8 Participation cap becomes per ledger: disclose in both amendments.
F9 Offset the client_order_id timestamp bucket per ledger.
Simplify: refuse sleeve ids unconditionally on main for `apply_multi_leg_fill`/`apply_roll_fill`/`retag_position`;
PR 3 (webapp tab, sessions) may be deferred once the portfolio union is in PR 2.
