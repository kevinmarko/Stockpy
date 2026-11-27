# Lab sleeves, phase C1: implementation plan

Status: **APPROVED** (2026-11-27, operator answers below; recorded on main in
`docs/experiments/lab_README.md` by #1533). Branch `lab-sleeves-c1`. Parent plan:
`.claude/study_automation_implementation_plan.md`, section C.

## Operator answers (2026-11-27)

1. **Who trades: the gate only**, per the docs. Holm (guard A) and guard B are checked only at
   adoption (C2). Section 1 stands as written.
2. **Universe: the backtest's rule.** Monthly point-in-time rebuild with `select_universe` on FMP
   as-traded bars, each signal day's universe saved write-once as a dated snapshot; the
   2026-12-31 one is copied to `docs/experiments/` by an agent docs PR.
3. **Equal weight: decided once; every frozen read that gates it at that moment must pass.** A
   later disagreeing read is logged and pushed, never flipped.
4. **Random control: the monthly reads only (L1, L5, L6), all must pass**; L3's quarterly book is
   ignored; it trades only while at least one stock group trades.
5. **Pause: hold positions, stop all orders, keep marking**; only the operator un-pauses; it
   resumes at its next scheduled rebalance.
6. **Order rate: a lab-only limit, `PAPER_LAB_MAX_ORDER_RATE_PER_MIN` = 60**; the main
   `MAX_ORDER_RATE_PER_MIN` stays 10. The live daemon runs `ORCHESTRATOR_INTERVAL_SECONDS=3600`
   with `ORCHESTRATOR_EXTENDED_HOURS_ONLY` on, so regular-hours cycles happen hourly.
7. **Builder: a new `lab_scheduler` stage** (plus `scripts/lab_sleeve_build.py` with `--rehearse`).
8. **"15 points worse": both current drawdowns on the same day.**

Also on main since this plan was drafted (#1532): `lab_scheduler.write_once` is atomic, the
exclusion list is snapshot once to `lab_studies/lab_exclusions.txt`, and `lab_guards` prefers
each group's own L9 window file. The builder reuses all three (the candidates and exclusion
snapshots are its inputs, so its universe is the reads' universe).

### PR 1 build notes (where the build differs from the text below)

- The live builder is `scripts/lab_sleeve_build.py`, not `validation/lab_live.py`: the universe
  builders it must share with the reads (`price_universe`, `l3_universe`) live in
  `scripts/lab_backtest.py`. The DB tables are in `execution/lab_sleeve_store.py`; eligibility in
  `execution/lab_eligibility.py` (no `scripts` import, so PR 3's step can read it).
- Three behaviour-preserving changes to the backtest code so the live builder uses the very same
  functions: `lab_books.pit_universe` can also return each day's `UniverseResult` (for the dated
  snapshot); `build_l1_books` and `build_l3_books` also return their schedules (the fill-day
  weights they already build); `lab_backtest.py`'s L1 universe moves into `l1_universe()`, and
  `price_universe` / `l3_universe` / `l1_universe` take `extra_sessions` (calendar dates with no
  prices, used only by the live builder for the next session). Every frozen read is unchanged
  (existing read tests plus a new pin).
- A shared control's trading is derived, not stored: its gate verdict is write-once, and it
  trades while its gate passed and at least one group it serves trades (groups only ever get
  added), so the derived set can only grow.

C1 builds the paper lab's trading: `LabSleeveStep`, which paper-trades the eligible lab arms on the
separate lab ledger, and the lab's three safety stops. It must be live before the lab's first fill,
**2027-01-04** (`settings.PAPER_LAB_START_DATE`). C1 does **not** build the fidelity read, the edge
read or adoption (`lab_adoptions`, `LAB_AUTO_ADOPT_ENABLED`). Those are C2 (last section).

## 0. What exists today (read for this plan)

- **Lab ledger:** `execution/paper_lab_ledger.py`. `open_lab_broker(quote_book=)` returns an
  `FMPPaperBroker` on `LOCAL_DATA_ROOT/paper_lab.db` (`ledger="lab"`); `open_lab_store()` the same
  store. The lab store accepts only `lab/` ids and never bridges to `transactions_store`
  (`execution/lab_sleeve_ids.py` docstring). Cash: `PAPER_LAB_STARTING_CASH` $100,000; per arm
  `PAPER_LAB_ARM_CASH` $5,000. Fractional fills are confirmed (`docs/architecture/execution.md`,
  paper-lab ledger entry). The daemon seeds the ledger at start
  (`desktop/daemon_runtime.py`, `ensure_lab_ledger()`).
- **Corporate actions** on the lab ledger already run each cycle
  (`pipeline/production_steps.py::PaperCorporateActionsStep._run_lab`).
- **Lab start-of-day equity** exists: `execution/start_of_day_equity.py` with `ledger="lab"`.
- **Registry:** `execution/lab_registry.py::LAB_STUDIES`, `planned_sleeves()`,
  `primary_control`, `DATES_MOVE_RULE`. It copies the docs and decides nothing.
- **Backtest rules (the code paper must follow):** `validation/lab_books.py`
  (`month_end_signal_days`, `fill_days`, `pit_universe`, `momentum_12_1`, `banded_selection`,
  `random_selection`, `managed_exposure`, `simulate_book`, `build_l1_books`),
  `validation/lab_price_books.py` (`week_end_signal_days`, `universe_asof`,
  `equal_weight_schedule`, `random_schedule`, `l5_schedules`, `l6_schedules`),
  `validation/lab_quality.py::build_l3_books`. Universes: `scripts/lab_backtest.py::price_universe`
  (L1, L5, L6, L9, monthly) and `::l3_universe` (quarterly), both through `lab_books.pit_universe`
  over FMP `non-split-adjusted` bars (`::fmp_fetch_bars`, `::load_bars`).
- **Frozen reads:** `OUTPUT_DIR/lab_studies/<study>_backtest.json`, written once by
  `scripts/lab_backtest.py::freeze` (no timestamp inside). Keys used here: `study`, `gate.<arm>`
  (`deployable`, `gate_basis`, `error`), `primary_read.d_t.p_better`, `guards`,
  `guard_inputs.e_t_vs_equal_weight`, `data.end`. Read with `scripts/lab_guards.py::read_frozen`.
  The scheduler appends `lab_studies/lab_guards_log.jsonl` (`at`, `trigger`) after each freeze
  (`scripts/lab_scheduler.py::Scheduler.log_guards`).
- **Scheduler timer:** `scripts/com.investyo.lab-scheduler.plist`, Tuesday to Saturday 02:30 local,
  so it runs once after every weekday session. `Scheduler.run_pass` holds an `fcntl` lock.
- **Sleeve pattern to copy:** `execution/module_sleeves.py::run_module_sleeves` (gates, quote
  handling, `OrderManager` + `PreTradeRiskGate` + `sleeve_risk_skip()`, `RateWindowPacer`,
  `may_persist` before every write, deadline, never raises) and its step
  `pipeline/production_steps.py::ModuleSleeveStep`. Sizing helpers:
  `execution/forward_test_sleeves.py::sleeve_equity`, `sleeve_income_by_strategy`, `_qty`.
- **Step list today** (`main_orchestrator.py`, "full" mode): `AsyncDataFetchStep`,
  `PaperCorporateActionsStep`, `RunPipelineStep`, `AdvisoryOverlayStep`, `AgenticQueueStep`,
  `BrokerExecutionStep`, `RuleShadowStep`, `StrategyForwardTestStep`, `ModuleSleeveStep`,
  `RuleArmSleeveStep`, `StateSnapshotStep`.

## 1. Eligibility: which arms trade

### 1.1 The rule, verbatim

- lab_README rule 4: "An arm gets paper cash only if its 2005 to 2026 backtest passes the existing
  harness gate ... If a control fails, its treatment is still compared with it on the backtest, but
  the group does not paper trade."
- lab_README, 2026-11-27 "six places" item 1: "A group paper trades only if each of its treatment
  arms **and its primary control** pass the gate." For L5, L6 and L8: "only if the treatment arm and
  lab/control/equal_weight both pass the gate". "The equal-weight arm is one sleeve shared by the
  three groups: its one gate result decides for all three." `lab/control/random`: "It gets paper
  cash only if it passes the gate itself, and its failing stops no group."
- L1 and L3: "paper trading starts 2027-01-04 if both arms pass the gate".
- Dates move (`lab_registry.DATES_MOVE_RULE`): "A group whose backtest read is not written into its
  file by then starts on the first trading day of the month after its read, and its fidelity and
  edge reads move by the same amount."

**The gate is the only paper-trading condition.** p < 0.05, Holm (guard A) and guard B are
adoption conditions (lab_README 2026-11-27 amendment item 2, "Passes means, in order ..."). C1
records them in the eligibility file for C2 but does not use them. This disagrees with the parent
plan (see section 9, item 1; open question 1).

### 1.2 Exact fields

An arm's gate passes only when, in its group's frozen read, all of these hold:

- the file parses as a JSON object and its `study` equals the registry group's file name;
- `gate[<key>]` is a dict with no `error` key;
- `gate[<key>]["deployable"] is True` (a strict bool; anything else fails);
- `gate[<key>]["gate_basis"] == validation.lab_stats.LAB_GATE_BASIS` (so a plain harness verdict is
  never read as the lab verdict).

Gate keys per arm (pinned by a test against `scripts/lab_backtest.py`'s `report["gate"]` keys):

| Sleeve | Read file(s) | Gate key |
|---|---|---|
| `lab/l1_momentum/raw`, `/managed` | `l1_momentum_backtest.json` | `raw`, `managed` |
| `lab/l3_quality/multifactor`, `/quality` | `l3_quality_backtest.json` | `multifactor`, `quality` |
| `lab/l5_short_term_reversal/losers` | `l5_short_term_reversal_backtest.json` | `losers` |
| `lab/l6_low_volatility/low_vol` | `l6_low_volatility_backtest.json` | `low_vol` |
| `lab/control/equal_weight` | every frozen read that gates it (L5, L6; L8 later) | `equal_weight` |
| `lab/control/random` | the frozen reads of **monthly** random books (L1, L5, L6) | `control` |

Note the key `control` means `lab/control/random` in a read (lab_README "six places" item 5).

A group trades when every one of its arms passes and its primary control trades. A shared control
trades when its own gate passes and at least one group it serves trades (equal weight: L5, L6, L8;
random: any stock group). L2, L4, L7, L8 and L9 never trade in C1: L2 and L4 have no code, L7 and
L8 have no return books (lab plan PR 4), L9 is "backtest only".

### 1.3 Fail closed

- No frozen read: the group is "waiting" (its start moves by the dates-move rule). Nothing is
  written; it is checked again each night.
- File present but unreadable, malformed, or any field above missing: not eligible this night,
  push once ("lab eligibility: <group> read unreadable"), checked again next night. Never a pass.
- Read readable and a gate fails: a write-once "does not paper trade" record.

### 1.4 When it is decided, and write-once

Eligibility is decided **once per group**, on the night pass of the signal day before the group's
first fill, and written write-once to `OUTPUT_DIR/lab_sleeves/eligibility/<group>.json`
(`scripts/lab_scheduler.py::write_once` semantics: `open(..., "x")`). It never flips. It records:
`decided_at`, the group's start date and how it was derived, each read file's path and SHA-256,
each arm's gate fields, the decision and its reason, and, labelled "not a paper-trading condition;
C2 input", `p_better`, Holm and guard B from `scripts/lab_guards.py::guard_report`.

Shared controls get their own write-once files (`eligibility/control_equal_weight.json`,
`control_random.json`), decided with the first group they serve. Their gate verdict is the AND of
every qualifying frozen read present at that moment (open questions 3 and 4). A read frozen later
that disagrees is appended to `eligibility/disagreements.jsonl` and pushed; it never flips the file.

**Group start (dates-move rule).** The "read date" is the ET date of the first
`lab_guards_log.jsonl` line whose `trigger` is `"<file> frozen"`; if there is none (a read frozen
by hand), the date that opens `lab_studies/<file>_note.md`; if neither exists, the group is not
decided and a push asks the operator. Start = `PAPER_LAB_START_DATE` if the read date is before
it, else the first NYSE session of the month after the read date. The arm's first fill is its
first scheduled fill day on or after the start (for quarterly L3 that can be later than the start).
Code cannot see the study file, so "written into its file" is read as "frozen" (section 9, item 7).

## 2. Universe, signals and fills, live

### 2.1 One code path: the nightly target builder

The live sleeve's target on a fill day is **the backtest builder's schedule entry for that fill
day, computed on bars through the signal day**. The builder calls the same functions the read used:

- L1: `price_universe` -> `lab_books.build_l1_books` (raw, managed with `managed_exposure`, VIX from
  `scripts/lab_backtest.py::read_vix`, SPY's as-traded close);
- L5, L6, equal weight, random: `price_universe` -> `lab_price_books.l5_schedules`, `l6_schedules`,
  `equal_weight_schedule`, `random_schedule`;
- L3: `l3_universe` -> `lab_quality.build_l3_books` (EDGAR facts through
  `data/sneqr_quality_facts.py` and its SEC throttle, `fundamentals_history` read-only, the sector
  CSV).

Banded and managed arms depend on their own past (held names; the band book's 126-session
volatility). So each build runs from the study's registered data start
(`scripts/lab_backtest.py::DEFAULT_STARTS`) to the signal day, exactly like the read. The live
target is then identical to "the backtest extended by one month". A **continuity check** re-derives
every earlier target in the same run and pushes "schedule drift" if one differs (for example after
a vendor revises bars). It never rewrites a target.

**Calendar edge.** `month_end_signal_days` and `week_end_signal_days` drop the final period when no
later session exists ("month not yet complete"). On the signal night the next session has no bar
yet. The builder appends the next NYSE session date (`shared/market_hours.py::is_nyse_trading_day`)
to the calendar index with no prices, so the signal day is recognized and `fill_days` maps it.
It never adds a price. A test pins that targets are the same as a run that has the real next bar.

**Data.** FMP only, through `scripts/lab_backtest.py::fmp_fetch_bars` (the shared FMP client and
its rate limiter): `dividend-adjusted` closes for returns and `non-split-adjusted` closes and volumes
for the universe and costs. Candidates: the scheduler's write-once `lab_studies/lab_candidates.txt`
minus `docs/experiments/lab_universe_exclude.txt`, the same list the reads used. Bars cache:
`LOCAL_DATA_ROOT/lab_caches/scheduler/` keyed by end date, shared with the reads. The daemon's cycle
data is not used: it covers the tracked universe, not the lab's 500 names.

**When it runs.** As a new stage of the nightly `scripts/lab_scheduler.py` pass (02:30, after every
weekday session), through a new `scripts/lab_sleeve_build.py` (also a CLI). The end is
`lab_scheduler.pinned_end()` (the last finished session). Targets are built only on signal nights
(month end; week end for L5; quarter end for L3). Output, write-once:
`OUTPUT_DIR/lab_sleeves/targets/<group>/<arm>/<signal_day>.json` with `signal_day`, `fill_day`,
weights by symbol (their sum is the invested fraction), the universe file's SHA-256, inputs
(bars end, VIX known, exposure log row), and the builder's git SHA. Open question 7 asks whether
this belongs in the scheduler pass or its own timer.

### 2.2 The universe snapshot

lab_README rule 1 promises `docs/experiments/lab_universe_2026-12-31.json`, "reviewed quarterly". It
does not exist yet. The builder writes each signal day's universe write-once to
`OUTPUT_DIR/lab_sleeves/universe/lab_universe_<signal_day>.json` in `scripts/build_lab_universe.py`'s
snapshot format (rule version, exclusions SHA-256, size, `short_by`). The 2026-12-31 file is copied
into `docs/experiments/` by an agent in a docs PR in January, like the draft dated notes. Code
reads only the `OUTPUT_DIR` copy. Which universe the sleeves use is open question 2; this plan
recommends the backtest's rule (monthly, point in time, FMP as-traded bars), and the docs say a
quarterly snapshot from `price_bars` (section 9, item 2).

### 2.3 Signal day to paper fill

- Signal day s: the last session of the month (L1, L6, equal weight, random), of the week (L5), or
  of March/June/September/December (L3). Fill day f: the next NYSE session (`exec_lag=1`).
- Live fill: the **first regular-hours cycle on f** (study files: "rebalanced on the first
  regular-hours cycle"). The backtest fills at f's close; `validation/lab_books.py`'s docstring
  accepts the intraday fill as the live version of that. **Regular hours only**: the lab does not
  use the pre/post paper sessions the other sleeves use since 2026-11-25 (section 9, item 6). MARKET
  orders at the broker's live quote; the cycle's shared quote book is passed to `open_lab_broker`
  only for the broker's stale-quote fallback (`execution/fmp_paper_broker.py`).
- The first fill of every group starting on 2027-01-04 is the 2026-12-31 signal (Thursday; Friday
  2027-01-01 is a holiday).

## 3. Orders and isolation (`LabSleeveStep`)

### 3.1 Where it runs

New `execution/lab_sleeves.py::run_lab_sleeves` and `pipeline/production_steps.py::LabSleeveStep`,
added after `RuleArmSleeveStep` and before `StateSnapshotStep` in `main_orchestrator.py`. It uses
its own ledger and cash, so its place only matters for time; last means it never delays
main_pipeline or the other sleeves.

### 3.2 Gates (checked in this order; any failure places nothing)

1. `LAB_SLEEVES_ENABLED` (new, default on).
2. `should_persist(ctx)` and not `ctx.force_account` (synthetic, abandoned or dry-run cycles write
   and order nothing); `may_persist` re-checked before every write and every order
   (`pipeline/cycle_abandon.py::should_persist`).
3. `ADVISORY_ONLY` off and `execution/broker_selection.py::resolve_broker_backend()` not None
   (going live places nothing), as for every sleeve.
4. ET session date on or after `paper_lab_ledger.start_date()` (None = fail closed).
5. The paper session is `"regular"`: the broker clock from `_BROKER_MARKET_CLOCK_KEY`, re-read
   before ordering, as `RuleArmSleeveStep` does.
6. `open_lab_broker()` is not None (ledger disabled or unsafe = nothing).
7. Per sleeve: an eligibility file that says it trades, a target for a fill day on or before
   today, no open pause (section 4), and stops evaluated for the last finished session (4.4).

### 3.3 The order plan, frozen per fill day

- On the first eligible cycle of fill day f, per sleeve, the step freezes a plan, write-once, to
  `OUTPUT_DIR/lab_sleeves/plans/<group>/<arm>/<fill_day>.json`: sleeve NAV (`sleeve_equity`:
  `PAPER_LAB_ARM_CASH` + realized P&L + dividend income + unrealized), each name's live quote, and
  target quantity `= weight x NAV / quote` (`_qty`, 6 dp).
- Every name is rebalanced to its target, kept names included, because `simulate_book` trades every
  weight change on a fill day. Sells first, then buys. A managed-arm exposure below 1 leaves cash.
- Each later cycle sends only `target_qty - held_qty` (from the lab store). A difference below
  1e-6 shares or $0.01 is done. When all names are done, the plan is marked done in a separate
  status file (atomic rewrite, not the frozen plan). Idempotency: OrderManager's coid
  (`execution/order_manager.py::make_client_order_id`) plus the store's FILLED no-op; because the
  next order is always the remaining difference, a retry can never double a fill.
- A plan not finished on f keeps retrying on later sessions, with its lag in sessions recorded,
  until the next fill day's plan supersedes it (recorded as "superseded").
- Missing target on f: no orders for that sleeve, one push ("lab targets missing for f"), retried
  each cycle; a late target trades late, with the lag recorded.
- Cash: a buy is sent only if the sleeve's free cash (NAV minus kept value plus sells' proceeds)
  and the lab account's cash both cover it; otherwise it is skipped and recorded as
  "skipped for lack of cash" (a fidelity-read condition in C2).

### 3.4 Each order

- `strategy_id` = the registry sleeve id (`lab_registry.LabStudy.sleeve_ids()` or the shared control
  id), checked with `lab_sleeve_ids.is_lab_strategy`.
- `OrderManager(open_lab_broker(...), risk_gate=PreTradeRiskGate(...), risk_skip=sleeve_risk_skip())`
  with the global kill switch (an active switch halts every remaining lab order this cycle).
  `RiskContext` from the **lab** account, the sleeve's own lab positions, and lab start-of-day
  equity (`start_of_day_equity.record_if_new_session(..., ledger="lab")`). No `returns_df`, so the
  correlation check is skipped, as for the other sleeves. Risk-gate blocks are recorded per order
  for C2 (a daily-loss block on a crash day would make the live sleeve differ from its twin).
- `decision_context`: `kind`, `provenance="lab_sleeve"`, the target file path and SHA-256.
- Paced by a `RateWindowPacer` and bounded by `0.8 x PIPELINE_STEP_TIMEOUT_SECONDS`; what is left is
  "deferred" and retried next cycle. **Order volume:** the first fill day has about 950 orders if
  every possible stock arm trades (500 equal weight, 100 random, about 100 each for raw, managed and
  low_vol, 50 losers). At `MAX_ORDER_RATE_PER_MIN` = 10 that is about 1 h 45 min of submissions
  across several cycles. Open question 6.

### 3.5 Isolation (all structural; each pinned by a test)

- Only `paper_lab_ledger.open_lab_broker()` / `open_lab_store()`: an AST guard test fails if
  `execution/lab_sleeves.py` or the builder constructs `PaperAccountStore(` or `FMPPaperBroker(`.
- Never the main account, never `transactions_store` (lab store has no bridge), never Kelly, never
  the feature freeze count (`scripts/feature_freeze_status.py` reads the main DB), never
  main_pipeline's risk context (main reads the main DB). A test runs a lab rebalance and then checks
  the main paper DB, `transactions_store` and the freeze count are unchanged.
- Never real money, Robinhood, the queue, queue mode or credentials. No `DANGEROUS_KEYS` change.

## 4. Safety stops

### 4.1 Text, verbatim (lab_README "Safety stops (any time, never a verdict)")

"A sleeve pauses, keeps its record and alerts the operator if: its drawdown from peak passes 25%, or
its drawdown is more than 15 points worse than its control's, or its tracking error against its
replay twin passes 5% annualized over any 20 trading days (a sign of a bug, not bad luck)."

### 4.2 Inputs, built nightly by the same builder stage

- **Live daily NAV** `N_t`: for each trading sleeve and each finished session t, cash plus each
  open lab position's quantity times t's as-traded FMP close (the bars the builder already has).
  The pass runs at 02:30, after the session and before the 04:00 cycles, and the lab trades only in
  regular hours, so open positions equal t's closing book. Cash = `PAPER_LAB_ARM_CASH` + realized
  P&L + income - cost of open positions. Written once per (sleeve, session) to table
  `lab_sleeve_marks` (lab DB). A missed night leaves a gap; it is never back-filled with a guess.
- **Replay twin** (the minimum lab_README's "nightly replay twin" needs for the stop; the full
  `scripts/lab_replay.py` report is C2): `lab_books.simulate_book` over the sleeve's own frozen
  targets from its first fill, `TieredCostModel` costs, adjusted closes. Its daily net return per
  session is written once to table `lab_replay_days` (lab DB).
- Live daily return `r_t = N_t / N_{t-1} - 1`, defined only when both days are marked.

### 4.3 Formulas (constants in `execution/lab_safety_stops.py`, pinned to the doc text by a test;
they are pre-registered values, not settings)

1. **Drawdown:** `DD_t = N_t / max(N_s for s <= t, s since the sleeve's first fill or last
   unpause) - 1`. Stop when `DD_t < -0.25` (exactly -25% does not stop: "passes").
2. **Worse than control** (treatment arms only; controls have no control): stop when
   `DD_t(arm) - DD_t(primary control) < -0.15`, both current drawdowns on the same session t
   (open question 8). The primary control is `lab_registry.LabStudy.primary_control`.
3. **Tracking error:** `e_t = r_t - replay_t`. Over the latest 20 consecutive sessions where both
   are defined, starting the session after the first fill (as the reads start "the session after
   the later of the two arms' first fills", L5 dated note item 4):
   `TE = std(e, ddof=1) x sqrt(252)`. Stop when `TE > 0.05`. Evaluated every night, so every
   20-day window is checked once it closes ("over any 20 trading days"). A std below 1e-12 is 0.
   Disclosed risk: live fills are intraday and the twin fills at the close, so high-turnover L5
   (about 85% of names replaced weekly) may trip it without a bug. The walkthrough will measure
   this on the rehearsal days before 2027-01-04; the threshold is not changed here.

Each is "not measured" with fewer than its days (TE: 20; DD: 1). Not measured is not a stop.

### 4.4 Pause, record, push, un-pause

- **Pause (recommended, open question 5):** the sleeve places no orders at all (no rebalance, no
  exit). It keeps its positions ("keeps its record"). Marks, the replay twin and corporate actions
  continue, so the record goes on. No flatten.
- **Record:** an append-only row in table `lab_sleeve_pauses` (lab DB): `sleeve_id`, `stop`
  (`drawdown` / `worse_than_control` / `tracking_error`), `session_date`, `value`, `threshold`,
  window start and end, evidence JSON, `paused_at`, and later `unpaused_at`, `unpaused_by`,
  `unpause_reason`. One row per pause event; a row is never deleted.
- **Push:** `alerting.notify("Lab pause: <sleeve>", ..., "high")` once, when the row is inserted.
- **Un-pause:** operator only, `python scripts/lab_sleeves.py --unpause <sleeve> --actor <name>
  --reason "..."` fills the row's `unpaused_*` fields. The stops re-arm from the un-pause session
  (the drawdown peak and the TE window restart there), so an unchanged condition does not re-pause
  the next night. The sleeve trades again at its next scheduled fill day, not at once.
- **Never a verdict:** a pause changes no read, eligibility or adoption. C2 reads the table.
- **Fail closed:** the step trades a sleeve only if the nightly evaluation covered the last
  finished session since its first fill (none needed before the first fill). An unreadable pause
  table means no lab orders that cycle. A stale evaluation pushes once.

## 5. Settings, files, tables, isolation fixtures

**Settings (new; paper lab only; default on per the default-value policy).**

| Setting | Default | Meaning |
|---|---|---|
| `LAB_SLEEVES_ENABLED` | `true` | `LabSleeveStep` places lab-ledger orders. Off: nothing is ordered; positions are held; the builder still writes targets, marks and stops. |
| `PAPER_LAB_MAX_ORDER_RATE_PER_MIN` | `60` (open question 6) | The lab's own `PreTradeRiskGate(max_order_rate_per_min=...)` and pacer. Lab ledger only. |

No setting for the stop thresholds, the rebalance timing or eligibility: those are registered.
Neither key goes in `DANGEROUS_KEYS` (paper only) or promotion's `ALLOWED_KEYS`.

**Files** (all under `OUTPUT_DIR/lab_sleeves/`; write-once unless noted): `eligibility/<group>.json`,
`eligibility/control_*.json`, `eligibility/disagreements.jsonl` (append), `universe/lab_universe_<d>.json`,
`targets/<group>/<arm>/<signal_day>.json`, `plans/<group>/<arm>/<fill_day>.json`,
`plans/.../<fill_day>.status.json` (atomic rewrite), `lab_sleeves_status.json` (the step's last
report, atomic rewrite).

**Tables** (lab DB only, through `paper_lab_ledger.open_lab_store()`, which resolves through
`db_config.resolve_paper_lab_database_url`; each on its own SQLAlchemy `MetaData` like
`paper_lab_cash_changes`, so `create_all` on the main Base never creates them in the main DB):
`lab_sleeve_marks`, `lab_replay_days`, `lab_sleeve_pauses`.

**Test isolation.** No new store opens the main DB, so no new root-conftest fixture is needed: the
lab DB is already redirected per test (`conftest.py::_isolate_paper_lab_db_in_tests`) and at
session scope (`_session_baseline_store_isolation`), and `OUTPUT_DIR` is a temp dir. A test asserts
the three tables land in the redirected lab DB. Any new module-level cache (for example an NYSE
calendar memo) is registered in `tests/_process_global_caches.py`.

## 6. Tests

| File | Key cases |
|---|---|
| `tests/test_lab_eligibility.py` | gate fields read exactly (strict `True`, `gate_basis`, `error`, `study` match); missing / unreadable / malformed read fails closed and writes nothing; gate fail writes a write-once "no"; never flips; equal-weight AND over L5 and L6, later disagreement logged not flipped; random uses only monthly reads (L3's quarterly control ignored); shared control trades only with a served group; start date and the dates-move rule (read before / on / after 2027-01-04; quarterly first fill); p, Holm and guard B recorded but never deciding; gate-key table pinned to `run_l1` / `run_l3` / `run_price_study` output keys. |
| `tests/test_lab_live_targets.py` | **parity:** on synthetic bars, each arm's target for signal day s equals the backtest builder's schedule at `fills[s]` from the `scripts/lab_backtest.py` run path (L1 raw and managed names and exposure, L3, L5, L6, equal weight, random); **lookahead perturbation:** mutate every bar, fact and VIX print after s (and on f) and assert the targets for s are bit-identical; the appended next-session date adds no price and gives the same targets as a run with the real next bar; continuity check flags a changed earlier target and never rewrites it; universe equals `pit_universe`; VIX unknown is recorded, never filled; write-once. |
| `tests/test_lab_replay_marks.py` | replay returns equal `simulate_book` on the same days; marks from positions and closes; a gap stays a gap; write-once per session; tables only in the lab DB. |
| `tests/test_lab_safety_stops.py` | DD at -25.00% no stop, -25.01% stop; worse-than-control at -15.00 / -15.01 points, same-day; TE on a 20-day window, 19 days not measured, degenerate std; re-arm after un-pause; one row and one push per event; un-pause CLI needs actor and reason; constants pinned to lab_README text. |
| `tests/test_lab_sleeves.py` | start-date gate; regular hours only (pre/post and closed place nothing); synthetic, abandoned and dry-run cycles write and order nothing (`may_persist` flips mid-run); `ADVISORY_ONLY` and going live; kill switch halts; strategy ids are registry ids; plan frozen once, retries send only the remaining difference (no double fill); kept names resized; sells before buys; cash skip recorded; pause honored; stale stop evaluation blocks; missing target pushes once; deferral at the deadline; isolation (main DB, `transactions_store`, freeze count unchanged); AST guard on direct store/broker construction. |
| `tests/test_production_steps_lab_sleeves.py` | step wiring and order in `main_orchestrator.py` (after `RuleArmSleeveStep`, before `StateSnapshotStep`); never raises; timeout sets the stop event. |
| `tests/test_lab_scheduler.py` (extend) | the new stage runs after the reads, signal nights only for targets, nightly for marks, replay and stops; one stage's failure never stops the pass. |
| `tests/test_agent_docs_sync.py` | CLAUDE.md / AGENTS.md mirror after the step-list edit. |

## 7. Documentation

- `CLAUDE.md` / `AGENTS.md`: the daemon step list adds `LabSleeveStep` (after `RuleArmSleeveStep`,
  lab ledger, eligibility, stops, isolation in one sentence) and the missing
  `PaperCorporateActionsStep` (section 9, item 5).
- `docs/architecture/execution.md`: `LabSleeveStep`, eligibility, plans, safety stops, tables.
- `docs/architecture/validation-and-signals.md`: the live target builder reusing the lab books.
- `docs/RUNBOOK.md`: extend §3.25 (the scheduler's new stage); new §3.26 "Paper lab sleeves"
  (pre-start checklist: timer installed, rehearsal output read, daemon cycles scheduled through
  regular hours on 2027-01-04; reading eligibility; pause and un-pause; turning it off with
  `LAB_SLEEVES_ENABLED=false`; rollback = revert the PR, positions stay on the lab ledger).
- `docs/experiments/lab_README.md`: one dated note per PR, appended (eligibility reading, universe,
  timing and fill rule, stop formulas and pause semantics, "phase 2 running"), plus the operator's
  answers to section 10. The study files are not changed.
- `docs/architecture/testing.md`: the new test files.
- PR artifacts: `.claude/lab_sleeves_c1_task.md` and one `.claude/lab_sleeves_c1_pr<N>_walkthrough.md`
  per PR.

## 8. PR split (in order; each independently safe; each with targeted tests plus
`make local-ci ARGS="--profile quick"`)

1. **PR 1: eligibility, live target builder, replay twin, marks** (needed on the night of
   2026-12-31, so merged by about 2026-12-28). `execution/lab_eligibility.py`,
   `validation/lab_live.py` (pure), `scripts/lab_sleeve_build.py`, the scheduler stage, tables
   `lab_sleeve_marks` and `lab_replay_days`. It writes files and lab-DB rows only and places
   nothing; nothing reads its output yet. Includes `--rehearse <signal_day>` (all arms, scratch
   directory, ignores eligibility, writes nothing under `OUTPUT_DIR/lab_sleeves`) so the
   2026-11-30 and 2026-12-31 builds can be inspected before any order exists.
2. **PR 2: safety stops.** `execution/lab_safety_stops.py`, table `lab_sleeve_pauses`, the nightly
   evaluation, the push, `scripts/lab_sleeves.py --status / --unpause`. Places nothing.
3. **PR 3: `LabSleeveStep`.** `execution/lab_sleeves.py`, the step, wiring, the two settings,
   `scripts/lab_sleeves.py --preview` (the next fill day's plan, dry run). Safe to merge early:
   it orders nothing before `PAPER_LAB_START_DATE`, and only from PR 1's targets with PR 2's stops
   current. Merged by 2027-01-02. Defaults that change: `LAB_SLEEVES_ENABLED=true` and
   `PAPER_LAB_MAX_ORDER_RATE_PER_MIN=60` (paper lab only).

PR 3 touches paper execution, not real money, so the quick gate applies; it does not touch
Robinhood, the queue or `DANGEROUS_KEYS`.

## 9. Where the docs and the code (or the parent plan) disagree

1. **Which conditions let an arm trade.** Parent plan C: "each L arm whose backtest passed its rule
   (gate, d_t p < 0.05, Holm, guard B)". lab_README rule 4 and every study file: the gate only.
   This plan follows the docs (open question 1).
2. **Live universe.** lab_README rule 1: one live snapshot as of 2026-12-31 from
   `scripts/build_lab_universe.py` (which reads `price_bars`), reviewed quarterly. The backtest:
   rebuilt at every rebalance on FMP `non-split-adjusted` bars (phase-1 choice 1). The snapshot file
   does not exist (open question 2).
3. **One equal-weight gate result.** The "six places" note says "its one gate result decides for
   all three". The code gates `equal_weight` separately inside L5's and L6's reads, each over its
   own comparison window (`scripts/lab_backtest.py::run_price_study`), and L8's read will add a
   third. They can differ (open question 3).
4. **The random control's book.** Rule 5: "drawn each month". L3's read builds and gates a
   *quarterly* random book under the same key `control` (`validation/lab_quality.py::build_l3_books`,
   `c_sched` on quarterly fills), a different rule from L1's, L5's and L6's monthly one (open
   question 4).
5. **CLAUDE.md's step list** omits `PaperCorporateActionsStep`, which runs second in
   `main_orchestrator.py`. Fixed in PR 3's doc edit.
6. **Trading hours.** The study files say "the first regular-hours cycle"; CLAUDE.md says paper
   sleeves trade pre/post since 2026-11-25. The lab keeps its registered regular-hours rule.
7. **"Written into its file."** The dates-move rule keys off the study file's dated note, which an
   agent commits by hand from the scheduler's draft; code can only see the frozen read and the
   guard log. This plan uses the freeze date (section 1.4).
8. **Replay twin.** lab_README names `scripts/lab_replay.py` (phase 2) as the twin; the TE stop
   needs the twin's daily returns from day one, so C1 builds the minimal twin (4.2) and C2 builds
   the report.
9. **`lab_backtest.py`'s docstring** says "No orders, no paper sleeves" and its reads carry no freeze
   timestamp; C1 does not change it, but eligibility cannot tell when a hand-frozen read was made
   (handled in 1.4).

### Resolved by the operator's answers (2026-11-27)

1. Resolved: gate only (answer 1). The parent plan's section C is corrected by #1533's note.
2. Resolved: the backtest's monthly point-in-time rule on FMP as-traded bars, dated snapshots,
   the 2026-12-31 one copied to `docs/experiments/` (answer 2).
3. Resolved: equal weight decided once, AND over every gating read present then (answer 3).
4. Resolved: random control from the monthly reads only, AND; trades only with a stock group
   (answer 4).
5. Resolved: PR 3's doc edit adds `PaperCorporateActionsStep` to CLAUDE.md's list.
6. Resolved: the lab keeps its registered regular-hours rule (no pre/post lab orders).
7. Resolved: "written into its file" is read as "frozen" (guard-log date, then the draft note).
8. Resolved: C1 builds the minimal replay twin (PR 1); `scripts/lab_replay.py`'s report is C2.
9. Unchanged: hand-frozen reads have no timestamp; section 1.4's fallback applies.

## 10. Open questions for the operator (each with a recommendation)

All eight were answered on 2026-11-27 (see "Operator answers" at the top); the text below is the
question as asked.

1. **Trade on the gate alone, or also require p < 0.05, Holm and guard B?** Recommend **the gate
   alone**, as rule 4 and the study files say; the other three stay adoption conditions for C2. It
   gives every gate-passing arm a fidelity read, and the cash fits ($75,000 of $100,000).
2. **Live universe: the backtest's monthly point-in-time rebuild, or the docs' quarterly snapshot?**
   Recommend **the backtest's rule**: the same `select_universe` on the same FMP as-traded bars at
   every signal day, each saved write-once as a dated snapshot, the 2026-12-31 one copied to
   `docs/experiments/`. It makes "paper trades the same rule as the backtest" exact and keeps the
   replay twin comparable. The alternative (docs verbatim) needs `price_bars` to be current for all
   1,359 candidates, which this plan has not verified.
3. **Equal weight's "one gate result":** Recommend **all frozen reads that gate it at the moment it
   is first decided must pass**; decided once and never flipped; a later disagreeing read (L8's) is
   logged and pushed.
4. **Random control's gate:** Recommend **all monthly reads (L1, L5, L6) must pass**, L3's quarterly
   book ignored, and it trades only while at least one stock group trades.
5. **What "pause" means:** Recommend **hold the positions and stop all orders**, keep marking; the
   operator un-pauses by CLI; the stops re-arm from that session and the sleeve resumes at its next
   scheduled fill. (Alternative: flatten to cash on pause.)
6. **Order rate:** about 950 orders on 2027-01-04 against the global 10 per minute. Recommend a
   lab-only **`PAPER_LAB_MAX_ORDER_RATE_PER_MIN` = 60** (its own gate instance and pacer; lab ledger
   only). Please also confirm the daemon runs cycles through regular hours that day
   (`ORCHESTRATOR_INTERVAL_SECONDS` defaults to 0, on demand).
7. **Who runs the nightly builder:** Recommend **a new stage of the existing `lab_scheduler` pass**
   (one timer, one lock, shared bars cache). It must be installed before 2026-12-31; PR 3's step
   pushes if a fill day has no targets.
8. **"Drawdown more than 15 points worse than its control's":** Recommend **both current
   drawdowns on the same day** (matching stop 1's "drawdown from peak"). Alternative: maximum
   drawdowns to date.

## C2 interface (not built here)

C2's fidelity read (3 months) and edge read (12 months) and adoption read only what C1 writes: each
group's start date and gate record (`eligibility/`), the replay twin's holdings (`targets/`) and
daily returns (`lab_replay_days`), the live daily NAV (`lab_sleeve_marks`), per fill day what was
planned, filled, late, skipped for cash or blocked by the risk gate (`plans/`), realized costs from
the lab ledger's orders against the plan's `TieredCostModel` estimate, and every pause
(`lab_sleeve_pauses`). The fidelity read's four conditions (overlap above 95%, tracking error below
2%, cost within 50%, no rebalance skipped for cash) and the edge read's paper d_t are computable
from these without changing C1. Adopted sleeves (`adopted/<study>/<arm>`) will need the lab store's
id guard widened, which is C2's change.
