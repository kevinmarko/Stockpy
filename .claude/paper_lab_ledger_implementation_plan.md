# Implementation Plan: a separate paper-lab ledger ($100,000, $5,000 per arm)

Branch: `paper-lab-ledger-plan` (plan first, then the build on the same branch and PR).

## Revision 2 (2026-11-25, after operator review): what changed before building

The operator approved option (b) with the daemon-startup seed, and resized the lab to real
scale: "my trades are going to be much smaller ... hundreds of dollars", "$500 or less" per arm.
Main also gained L5 to L9 (#1464) while this plan was in review, so lab_README's cash check now
counts **15** possible paper arms. The build therefore uses:

- `PAPER_LAB_ARM_CASH` = **$500**, with a hard cap of $500 in the setting (`le=500`).
- `PAPER_LAB_STARTING_CASH` = **$8,000** (15 x $500 = $7,500 plus a cushion), not $50,000. The
  operator's first pick was a $5,000 ledger, made when the plan listed 8 arms; with 15 arms that
  would not fit, so the default is $8,000 and the PR says so. It is one setting to change.
- lab_README rule 2 is amended for every arm by an appended dated note ($500, not $5,000).
- A refused order (wrong ledger) writes **nothing** (section 3.2 said "recorded REJECTED"): that
  way no `lab/` row can ever land in the main database, even as a rejection.
- `retag_position` is guarded too (it could move a main position onto a `lab/` id).
- Webapp: a **Lab ledger tab** on Paper Broker (`?view=lab`) instead of a ledger switch. Same
  reads; it leaves every main flow untouched (Quick Trade and Reset stay main-only; the main
  strip and Reset button are hidden on the tab).
- API main calls are made with exactly the old arguments (`get_account()` with no ledger), so
  existing callers and test doubles are unaffected.
- `PAPER_LAB_DATABASE_URL` is in `SECRET_KEYS` and `BOOTSTRAP_KEYS` like `DATABASE_URL`.

Sections below are the reviewed plan; where they say $50,000 or a switch, Revision 2 wins.

## Revision 3 (2026-11-26): final sizing

After three different figures were relayed between sessions, the operator chose, in this
session: **$100,000 lab ledger, $5,000 per arm** (lab_README rule 2 as registered; the
$75,000 all-arms need plus a cushion). This replaces Revision 2's $8,000 / $500: no $500 cap on
`PAPER_LAB_ARM_CASH`, and the lab_README note describes only the ledger mechanics (the
orchestrator session records the cash decision there). Added at the orchestrator's request:
the audited `scripts/paper_lab_ledger.py --set-starting-cash` path and the fractional-fill /
cost checks.
Tier: "Everything else" (`execution/`, `data/`), so this plan is reviewed before any code.
Task tracker: `.claude/paper_lab_ledger_task.md`.

## 0. The decision this plan carries out

On 2026-11-25 the operator decided that the paper lab (`docs/experiments/lab_README.md`,
sleeves `lab/<group>/<arm>`, phase 2 "not yet running") gets its cash from a **separate
$50,000 lab paper ledger**, not from the main $1M FMP paper account. Lab paper trading
starts **2027-01-04**. `lab_README.md` shared rule 2 still lists that choice as open; this
work closes it with an appended dated note (section 7).

Scope of this plan: the **ledger** (storage, broker wiring, isolation, settings, API and
webapp read surface, tests, docs). It does **not** build the lab sleeves themselves (the
phase 2 engine, `scripts/lab_replay.py`, `scripts/lab_report.py`); those are separate PRs
that will trade through the ledger built here.

---

## 1. How the paper account works today

### 1.1 Storage: `data/paper_account_store.py`

One SQLite database (the shared `quant_platform.db` resolved by
`db_config.resolve_database_url()`, under `settings.LOCAL_DATA_ROOT`) holds five tables:

| Table | Key | What it holds |
|---|---|---|
| `paper_account` | `id` (always 1) | One row: `cash_balance`. Seeded with `FMP_PAPER_STARTING_CASH` the first time a write-mode store is built (`_ensure_account_exists`); changing the setting never re-seeds. |
| `paper_positions` | `(symbol, strategy_id)` | Open positions; one per symbol per strategy, so two sleeves can hold the same name separately. |
| `paper_orders` | `client_order_id` | Every order with its `strategy_id`, `pilot_id`, `experiment_arm`; a FILLED id is a no-op on retry (idempotency lives here). |
| `paper_closed_trades` | `id` | Realized trades, net of both legs' costs, with `strategy_id` and the transactions bridge status. |
| `paper_entry_snapshots` | `snapshot_id` | Entry decision context (retrospective loop). |

Every money path reads and writes **the one `paper_account` row with `id=1`**:
`get_account` / `get_account_and_positions` (equity = cash + the mark of *all* open
positions), `apply_fill` / `apply_multi_leg_fill` / `apply_roll_fill` (buy checks
`cash - _reserved_short_proceeds_in(session)`, which sums short proceeds over *all*
positions), and `reset_account` (deletes *all* positions, orders and closed trades).
There is no notion of more than one account anywhere in the store.

### 1.2 Broker: `execution/fmp_paper_broker.py`

`FMPPaperBroker(db_url=None, *, readonly=False, quote_book=None)` wraps one
`PaperAccountStore(db_url)`. It fills at the live FMP quote plus `TieredCostModel` costs,
rejects stale quotes (yfinance fallback within the age limit, else reject, with telemetry in
`execution/stale_quote_rejects.py`), and fills extended-hours LIMIT orders only from the
cycle's shared quote book (`execution/extended_quotes.py`). All orders reach it through
`OrderManager` (dry-run check, `make_client_order_id`, per-instance rate limiter) with the
global kill switch and `PreTradeRiskGate` in front.

**Important for the design:** the broker already takes a `db_url`. Pointing a second
`FMPPaperBroker` at another database gives it the whole fill engine, the stale-quote
rejection and the extended-hours rules with no code change.

### 1.3 How the sleeves share the one account

| Sleeve | `strategy_id` | Budget | Account-level cap |
|---|---|---|---|
| main_pipeline | `main_pipeline` | the account | n/a (trades first each cycle) |
| Forward-test (`execution/forward_test_sleeves.py`) | `<pilot>/<variant>` | `FORWARD_TEST_SLEEVE_CASH` $20k each | `FORWARD_TEST_MAX_ACCOUNT_FRACTION` 0.30 of account equity |
| Module (`execution/module_sleeves.py`) | `module/<name>` | `MODULE_SLEEVE_CASH` $15k each | `MODULE_SLEEVE_MAX_ACCOUNT_FRACTION` 0.40; may spend only cash beyond the forward-test short reserve |
| Rule-arm (`execution/rule_arm_sleeves.py`) | `rulearm/<study>/<arm>` | `RULE_ARM_SLEEVE_CASH` $45k each | `RULE_ARM_MAX_ACCOUNT_FRACTION` 0.30, and never below a 10% main_pipeline cash reserve (`MAIN_PIPELINE_CASH_RESERVE_FRACTION`) |

A sleeve's "cash" is **virtual**: sleeve equity = its configured notional + its own realized
and unrealized P&L, computed from the rows tagged with its `strategy_id`. The real dollars
come from the single shared `cash_balance`. Each step builds its own `FMPPaperBroker()` on
the default database, so the order of the pipeline steps decides who gets cash first
(main_pipeline, then forward-test, module, rule-arm).

### 1.4 How `strategy_id` keeps them apart today

- **Kelly / `transactions_store`:** `PaperAccountStore._bridge_exclusion_reason` refuses to
  bridge forward-test, module-sleeve and rule-arm ids (via `forward_test_ids`,
  `module_sleeve_ids`, `rule_arm_ids`), and anything not in the `MODEL_TRADE_STRATEGIES`
  allowlist (`execution/model_trade_policy.py`).
- **Feature-freeze track record:** `scripts/feature_freeze_status.py` counts closed
  `main_pipeline` trades only.
- **main_pipeline risk context:** `main_orchestrator.py` builds it from
  `module_sleeve_ids.main_pipeline_risk_positions(open_pos)`, which drops sleeve positions.
- **Risk gate per sleeve:** each step builds its own `RiskContext` from the account, with
  `start_of_day_equity` from the single `OUTPUT_DIR/start_of_day_equity.json`.

This isolation is by **filter**: every reader must remember to filter on `strategy_id`.
The cash is not isolated at all; it is one pool with caps on top.

### 1.5 Why that is not enough for the lab

The lab's own fidelity read requires "No rebalance skipped for lack of cash"
(`lab_README.md`, Two reads per group). With a virtual budget in the shared account,
main_pipeline and the earlier sleeves spend first, so the lab could find no cash on a
rebalance day. The reverse also matters: a lab basket of up to 10 arms x $5,000 must never
eat main_pipeline's cash and change the track record the operator is still counting
(target 50 closed trades). Hence a real, separate ledger.

---

## 2. Options for a separate ledger

### (a) An `account_id` / ledger column in the one store

Add `account_id` (default `'main'`) to all five tables, make `paper_account` hold one row
per account, and pass `account_id` through every store method.

- For: one database, one backup, one connection pool; cross-ledger reports are one query.
- Against:
  - **Isolation is by filter again, and the default leaks.** I counted 39 non-test
    `PaperAccountStore(...)` / `FMPPaperBroker(...)` construction sites in 24 files
    (`api/pilots_api.py`, `pilots/*` readers, `main_orchestrator.py`,
    `pipeline/advisory_inputs.py`, `ml/training_data.py`,
    `observability/trade_postmortem.py`, `scripts/feature_freeze_status.py`, ...) plus every
    unfiltered query inside the store (`get_account` marks *all* positions,
    `_reserved_short_proceeds_in` sums *all* shorts, `reset_account` deletes *all* rows).
    Every one of them must learn `account_id`; one miss puts lab positions into main
    equity, main buying power or the ML training rows. The requirement "no change to today's
    numbers" then depends on auditing 39+ sites perfectly.
  - **Migration on the live DB:** `ALTER TABLE ... ADD COLUMN account_id` on five tables,
    a new PK on `paper_positions` (`(account_id, symbol, strategy_id)`, which in SQLite means
    a table rebuild like the risky `_migrate_paper_positions_schema`), and changing
    `paper_account`'s `id=1` convention. That is the one migration this platform has already
    had incidents with (Bug 6, PR 872).
  - `reset_account` from the Paper Broker screen would need a ledger argument or it wipes
    the lab.

### (b) A second database file for the lab ledger (recommended)

The lab ledger is the same `PaperAccountStore` schema in its own database, by default
`sqlite:///<LOCAL_DATA_ROOT>/paper_lab.db`. Lab sleeves trade through
`FMPPaperBroker(db_url=<lab url>)`.

- For:
  - **Isolation by construction, and the default is safe.** Every existing reader and writer
    keeps calling `PaperAccountStore()` / `FMPPaperBroker()` with no URL and keeps seeing
    exactly today's database. Forgetting a filter cannot leak lab rows into main equity, the
    freeze count, Kelly, ML training or main_pipeline's risk context: they are not in that
    file. Cash cannot cross because the two `cash_balance` rows live in two files.
  - **No migration of the live DB.** Today's tables are untouched; today's numbers cannot
    change. The lab file is created fresh with the current schema.
  - **Same gates for free.** The lab broker is the same `FMPPaperBroker` class, so the stale-
    quote rejection, extended-hours quote-book rules, cost model and idempotency are the same
    code. The lab steps wrap it in the same `OrderManager` + kill switch + `PreTradeRiskGate`.
  - A lab reset can never touch the main account, and vice versa.
  - Small diff: a URL resolver, two keyword arguments on the store, a factory module, a guard.
- Against:
  - Two files to back up. Mitigation: it lives next to the main DB under `LOCAL_DATA_ROOT`,
    so any backup of that folder covers it; documented in `data-layer.md` and the RUNBOOK.
  - Cross-ledger views (main + lab side by side) need two reads. That is a feature here.
  - `DATABASE_URL` may be a Postgres DSN. Then there is no "sibling file"; see 3.1, which
    fails closed instead of falling back to the main database.

### (c) Simpler: a virtual $50k budget inside the main account

Run the lab sleeves like today's sleeves: lab equity = $50,000 + lab P&L, capped by a
`LAB_MAX_ACCOUNT_FRACTION`, real cash from the shared pool.

- For: smallest change; no new storage.
- Against: it is exactly what the operator chose **against**. The $50k is not reserved:
  main_pipeline and the earlier sleeves can spend the shared cash first, so the lab can skip
  a rebalance for lack of cash (fails the fidelity read), and the lab's buys reduce the cash
  main_pipeline sees. It meets none of "lab cash can never be spent by main_pipeline and vice
  versa".

(A fourth variant, separate *tables* `paper_lab_*` in the same file, was also considered: it
has (b)'s isolation but needs a second set of SQLAlchemy models or dynamic table names
through ~3,000 lines of store code. (b) gets the same result by changing only the URL.)

### Choice: (b), a second database file

It is the only option where isolation does not depend on every one of 39+ call sites
remembering a filter, it needs no migration of the live database (so today's numbers
cannot move), and it reuses the existing broker and gates unchanged.

---

## 3. Design

### 3.1 Where the lab ledger lives: `db_config.resolve_paper_lab_database_url()`

New function in `db_config.py` (the rule: a store that opens its own DB resolves it here).

```
resolve_paper_lab_database_url() -> Optional[str]
  1. settings.PAPER_LAB_DATABASE_URL if set  -> that URL
  2. else, if resolve_database_url() is sqlite (file)
        -> f"sqlite:///{settings.LOCAL_DATA_ROOT / 'paper_lab.db'}"
  3. else (main DB is Postgres/other and no override) -> None  (lab ledger unavailable)
```

Rules:
- It **never** returns the main database URL. If a configured `PAPER_LAB_DATABASE_URL`
  equals `resolve_database_url()` (after `make_url` normalization), it logs an error and
  returns `None`. Fail closed (CONSTRAINT #6): no lab ledger beats a lab ledger that shares
  the main account's cash row.
- `None` means lab steps skip with a logged reason and the API says "unavailable"; nothing
  falls back to the main account.

### 3.2 Store changes: `data/paper_account_store.py` (small, default-preserving)

Two keyword-only constructor arguments, both defaulting to today's behavior:

```
PaperAccountStore(db_url=None, *, readonly=False, shared_engine=False,
                  ledger: Literal["main", "lab"] = "main",
                  starting_cash: Optional[float] = None)
```

- `starting_cash`: the seed used by `_ensure_account_exists` and `reset_account` when the
  `paper_account` row is first created. `None` = `settings.FMP_PAPER_STARTING_CASH` (today).
  Must be finite and > 0, else `ValueError` (NaN never passes a clamp).
- `ledger`:
  - `"main"` (default): unchanged, plus one guard: `apply_fill`, `apply_multi_leg_fill`,
    `apply_roll_fill` and `record_entry_snapshot` **reject** a `strategy_id` starting with
    `lab/` (order recorded REJECTED with reason, no cash moves). This makes a mis-wired lab
    step that forgets the lab URL fail loudly instead of trading on main cash.
  - `"lab"`: the transactions bridge is **never** initialized
    (`_init_transactions_bridge` skipped regardless of
    `PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED`), and the fill methods **accept only**
    `lab/` strategy ids (anything else REJECTED). So main_pipeline or another sleeve wired to
    the lab URL by mistake cannot spend lab cash either.
  - A `ledger="lab"` store whose `db_url` equals `resolve_database_url()` raises
    `ValueError` at construction (defense in depth behind 3.1).
- `_bridge_exclusion_reason` gains a `lab/` case ("excluded: lab sleeve") before the
  allowlist check, belt and braces: even if a lab row ever reached a bridging store it is
  refused, and the reason is explicit.

Nothing else in the store changes. Every method that reads "all rows" stays correct because
each file is one ledger.

### 3.3 Ids: `execution/lab_sleeve_ids.py` (stdlib leaf)

Same pattern as `module_sleeve_ids.py` / `rule_arm_ids.py`: `LAB_PREFIX = "lab/"`,
`lab_sleeve_id(group, arm)` -> `"lab/<group>/<arm>"` (lower-case identifiers, length <= 50
like the other sleeve ids), `is_lab_strategy(sid)`. No project imports, so the store, the
freeze tooling and the API can all use it without cycles. `model_trade_policy` keeps `lab/`
out of `MODEL_TRADE_STRATEGIES` (a test pins that no allowlisted id starts with `lab/`).

### 3.4 Factory: `execution/paper_lab_ledger.py`

The one place the lab ledger is opened, so no caller builds a lab URL by hand:

- `lab_ledger_url() -> Optional[str]` (wraps 3.1).
- `open_lab_store(*, readonly=False, shared_engine=False) -> Optional[PaperAccountStore]`
  with `ledger="lab"`, `starting_cash=settings.PAPER_LAB_STARTING_CASH`. Returns `None`
  (logged) when the URL is unavailable or construction fails. Never raises.
- `open_lab_broker(*, quote_book=None) -> Optional[FMPPaperBroker]`: an `FMPPaperBroker` on
  the lab URL. Needs `FMPPaperBroker.__init__` to pass `ledger`/`starting_cash` through to its
  store (two keyword args, defaults unchanged).
- `lab_status(now) -> dict`: `{"available", "reason", "start_date", "started",
  "configured_starting_cash"}` for the API.

Phase 2's lab step will be: `broker = open_lab_broker(quote_book=...)`; if `None`, skip with a
reason; else `OrderManager(broker, dry_run=..., risk_gate=PreTradeRiskGate())` with a
`RiskContext` built from **the lab broker's** account and positions. That keeps the same gate
stack as every other sleeve:

| Gate | How it applies to the lab |
|---|---|
| Never when going live | lab step checks `broker_selection.is_going_live()` first, like the other sleeves |
| Global kill switch | process-global in `OrderManager`; halts lab orders too |
| `PreTradeRiskGate` | built from lab equity/positions; position-size and heat are % of the $50k ledger |
| Daily loss limit | needs lab start-of-day equity, see 3.5 |
| Stale-quote rejection | inside `FMPPaperBroker`, unchanged |
| Extended-hours quote book | inside `FMPPaperBroker`; the lab trades at the close (regular hours) per lab_README note 2, but the rule is there if it ever sends `pre`/`post` |
| Synthetic / abandoned cycle | lab step honors `pipeline/cycle_abandon.should_persist(ctx)` like every writer |

### 3.5 Start-of-day equity per ledger: `execution/start_of_day_equity.py`

Today one file, `OUTPUT_DIR/start_of_day_equity.json`, holds the session's first equity
reading. If the lab wrote its $50k there, main's daily loss check would compare $1M of equity
to a $50k start (or the reverse), which is wrong in both directions.

Add a keyword `ledger: str = "main"` to `get()` and `record_if_new_session()`. `"main"` keeps
the exact current file name (no change to today's file or values); `"lab"` uses
`start_of_day_equity_lab.json`. Any other value raises `ValueError`.

### 3.6 Where lab cash cannot leak (the isolation matrix)

| Requirement | Mechanism |
|---|---|
| main_pipeline / other sleeves cannot spend lab cash | Different `cash_balance` row in a different file; main store rejects `lab/` ids; lab store accepts only `lab/` ids |
| Lab cannot spend main cash | Lab step only ever gets `open_lab_broker()`; main store's `lab/` guard catches a mis-wire |
| Lab never in the feature-freeze count | `feature_freeze_status.py` reads the default (main) store only; lab rows are not in it; it also counts `main_pipeline` only |
| Lab never in Kelly / `transactions_store` | Lab store never initializes the bridge; `_bridge_exclusion_reason` also refuses `lab/` |
| Lab never in main_pipeline's risk context | main path reads the default store; lab positions are not there |
| Lab never in the main universe or ML training | `pipeline/advisory_inputs.py`, `ml/training_data.py` read the default store; the lab uses its own fixed 500-name universe |
| Today's numbers unchanged | No migration, no change to the main file; default-argument behavior pinned by tests |

### 3.7 API (`api/pilots_api.py`, `pilots/paper_broker.py`)

Add an optional `ledger` query parameter, `main` (default) or `lab`, to the four read routes:

- `GET /pilots/paper-broker/account?ledger=lab`
- `GET /pilots/paper-broker/positions?ledger=lab`
- `GET /pilots/paper-broker/orders?ledger=lab`
- `GET /pilots/paper-broker/closed-trades?ledger=lab`

Any other value is a 422. With no parameter the response is byte-identical to today (pinned).
`pilots/paper_broker.py::_read_store(ledger)` opens `open_lab_store(readonly=True,
shared_engine=True)` for `lab`. The lab account response adds `ledger`, `start_date`,
`started` and `configured_starting_cash`; the main response is unchanged.

Honest shapes (CONSTRAINT #4):
- Lab URL unavailable (Postgres without override, or misconfigured to the main DB):
  `{"equity": null, "cash": null, "buying_power": null, "error": "lab ledger unavailable: <reason>", "ledger": "lab", ...}`.
- Lab file not created yet (a read-only open of a missing SQLite file fails): the same null
  shape with `error: "lab ledger not created yet"`; `configured_starting_cash: 50000` is
  shown as configuration, never as equity.
- Positions/orders/closed-trades return `[]` only when the ledger exists and is empty; when
  unavailable they keep each route's existing degraded behavior.

Out of scope for v1, stays main-only: `POST /pilots/paper-broker/reset`,
`POST /pilots/paper-broker/order` (Quick Trade), `/portfolio`, `/session`,
`/positions/{symbol}/detail`, retrospective and bridge-metrics routes. The lab ledger has no
manual-order or reset route at all: a manual lab order would break the study's no-peeking
rule, and the lab store rejects non-`lab/` ids anyway. (If a lab reset is ever needed it is a
documented CLI step, not a button.)

Who creates the lab file: the daemon's first lab step (phase 2) does, by opening a
write-mode lab store. To make the ledger visible before 2027-01-04, `OrchestratorDaemon`
startup also calls `open_lab_store()` once (write mode, best effort, logged on failure), which
seeds the $50k row. It places no orders.

### 3.8 Webapp (Paper Broker screen)

- `webapp/src/api/types.ts`: `PaperLedger = "main" | "lab"`; `PaperBrokerAccount` gains
  optional `ledger`, `start_date`, `started`, `configured_starting_cash`.
- `webapp/src/api/client.ts`: `getPaperBrokerAccount(ledger?)`,
  `getPaperBrokerPositions(ledger?)`, `getPaperBrokerOrders(limit, ledger?)`,
  `getPaperBrokerClosedTrades(limit, symbol?, ledger?)`; `ledger` omitted = today's URL.
- `webapp/src/api/mock.ts`: same signatures; lab fixtures for the three honest states:
  not started (cash 50,000, no positions, `started: false`), running (a few `lab/l1_momentum/*`
  positions and closed trades), unavailable (`error` set, nulls).
- `webapp/src/screens/PaperBroker.tsx`: a two-option ledger switch at the top,
  "Main account" / "Lab ledger ($50k)", default Main, remembered in `localStorage` (wrapped in
  try/catch). On Lab: the account card, positions, orders and closed trades read
  `ledger=lab`; Quick Trade and Reset are hidden with one line saying the lab trades only
  through its pre-registered sleeves; before the start date a banner says
  "Lab paper trading starts 2027-01-04" using `start_date` from the API, not a literal.
- `webapp/src/help/helpContent.ts`: a short `paper-broker` help entry for the lab ledger
  (start date and starting cash read from the API, not typed).

Verification for the webapp half per CLAUDE.md: `npm run --prefix webapp typecheck`, the
`PaperBroker.test.tsx` additions, and a real `npm run dev` browser check in both mock and
live mode (console clean, both ledgers render, unavailable state renders).

---

## 4. Settings

| Setting | Type / default | Notes |
|---|---|---|
| `PAPER_LAB_LEDGER_ENABLED` | bool, **True** | Ships on (default-on policy). False: no lab store is opened, API says "disabled". |
| `PAPER_LAB_STARTING_CASH` | float, **50000.0**, `gt=0` | Seed of the lab `paper_account` row on first creation. Like `FMP_PAPER_STARTING_CASH`, changing it never re-seeds an existing ledger. |
| `PAPER_LAB_START_DATE` | date, **2027-01-04** | First session lab sleeves may trade (read by phase 2's step and shown by the API). The ledger itself does not need it. |
| `PAPER_LAB_DATABASE_URL` | Optional[str], **None** | Override for the lab DB (required to run the lab when `DATABASE_URL` is Postgres). Never equal to the main URL (3.1). |

- `PAPER_LAB_STARTING_CASH`, `PAPER_LAB_LEDGER_ENABLED` and `PAPER_LAB_START_DATE` go into
  `shared/env_io.ALLOWED_KEYS` and the `/settings/paper-broker` tunables group
  (`_PAPER_BROKER_GROUPS`, a "Lab ledger" group). `PAPER_LAB_DATABASE_URL` is a path/DSN:
  add it to `BOOTSTRAP_KEYS` (not changeable at runtime, like `DATABASE_URL`) and **not** to
  `ALLOWED_KEYS`. None is a secret; none is a `DANGEROUS_KEYS` member (paper only).
- **What this changes and what it does not.** On by default, it adds a second, paper-only
  ledger file and a read-only view of it. It changes **no** real-money or Robinhood behavior:
  it does not touch `PAPER_TRADING`, `ADVISORY_ONLY`, `ROBINHOOD_EXECUTION_MODE`,
  `DAEMON_AGENTIC_QUEUE_MODE`, notional caps, the execution queue or any credential.
  `broker_selection.resolve_broker_backend()` is unchanged; when going live the lab places no
  orders, the same as every paper sleeve. It also changes nothing about the main $1M account,
  its sleeves, their caps or their cash. The PR will state these defaults.

---

## 5. Tests

New file `tests/test_paper_lab_ledger.py` (every store on a per-test temp file, never
`:memory:`, because two engines on `:memory:` are two databases and would make isolation
tests pass vacuously):

Isolation (the core of the review):
1. **Cash cannot cross, main -> lab:** main store at $1M and lab store at $50k on two temp
   files; buy $900k of stock in main; lab cash still exactly 50,000.
2. **Cash cannot cross, lab -> main:** buy $49k in lab; main cash, equity and buying power
   unchanged to the cent.
3. **Main rejects `lab/` ids:** `apply_fill(strategy_id="lab/l1_momentum/managed")` on the main
   store -> order REJECTED, no position, cash unchanged.
4. **Lab rejects non-lab ids:** `main_pipeline`, `module/x`, `rulearm/s3/a`, `untagged`,
   `Manual Trade` on the lab store -> each REJECTED, cash unchanged.
5. **Insufficient lab cash rejects, never borrows:** a $60k lab buy is rejected while main has
   $1M free.
6. **No bridge from lab:** with `PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED=True`, a closed lab
   trade writes no `trades` row in either file; `_bridge_exclusion_reason` on a `lab/` row
   returns the lab reason.
7. **Freeze count unaffected:** closed lab trades do not change
   `scripts/feature_freeze_status.py --json` counts (it reads only the main store).
8. **Readers see only their ledger:** `pilots/paper_broker.get_positions()` (default) does not
   list lab positions; `get_positions(ledger="lab")` lists only them.
9. **URL resolution fails closed:** `PAPER_LAB_DATABASE_URL` equal to the main URL -> `None`;
   main URL Postgres with no override -> `None`; `ledger="lab"` store on the main URL ->
   `ValueError`.
10. **Kill switch and risk gate apply:** an `OrderManager` on `open_lab_broker()` with the kill
    switch active raises `KillSwitchActiveError` and places nothing; a risk-gate refusal
    leaves lab cash unchanged.
11. **Stale quote rejected on lab:** reuse the `FMPPaperBroker` stale-quote fixture with the
    lab URL; the order is rejected and no lab cash moves.
12. **Start-of-day equity per ledger:** recording lab $50k does not change `get()` for main,
    and the main file name is unchanged.

No-change pins (today's numbers):
13. `PaperAccountStore()` with no new args seeds `FMP_PAPER_STARTING_CASH` and behaves as
    before (existing `tests/test_paper_account_store*.py` stay green untouched).
14. The four API routes with no `ledger` param return the same JSON as before (snapshot
    against the current shape); `ledger=bogus` -> 422.
15. `MODEL_TRADE_STRATEGIES` contains no `lab/` id.

Also extend: `tests/test_start_of_day_equity.py`, `tests/test_pilots_api*.py` for the param,
`tests/test_db_config.py` for the resolver, `webapp/src/screens/PaperBroker.test.tsx` for the
switch and the three lab states, `tests/test_measure_settings_census.py` if it enumerates new
settings.

**Test isolation (root `conftest.py`):** add `_isolate_paper_lab_db_in_tests` (autouse, per
test), redirecting `db_config.resolve_paper_lab_database_url` to a per-test temp file, plus the
session baseline in `_session_baseline_store_isolation`, so no test can create or write
`~/.stockpy_local/paper_lab.db` (the PR 872 contamination class). A test pins that the resolved
lab URL under pytest is not under the real `LOCAL_DATA_ROOT`. The daemon-startup seed (3.7)
gets the same coverage through this fixture.

---

## 6. Build order (one PR, about 6 commits)

1. `execution/lab_sleeve_ids.py` + `db_config.resolve_paper_lab_database_url` + settings +
   conftest isolation fixture (+ tests 9, 15).
2. Store: `ledger` / `starting_cash` args, the two id guards, the lab bridge skip, the lab
   exclusion reason (+ tests 1 to 6, 13).
3. `FMPPaperBroker` pass-through + `execution/paper_lab_ledger.py` factory + per-ledger
   start-of-day equity (+ tests 10 to 12).
4. API `ledger` param + `pilots/paper_broker.py` + daemon-startup seed (+ tests 7, 8, 14).
5. Webapp: types, client, mock, `PaperBroker.tsx`, help, tests.
6. Docs (section 7).

## 7. Documentation updates (part of the deliverable)

- `docs/architecture/execution.md`: a "Paper-lab ledger (2026-11)" entry: the second file, the
  factory, the id guards, the isolation matrix (3.6), the gate table (3.4), and that lab
  sleeves (phase 2) must trade only through `open_lab_broker()`.
- `docs/architecture/data-layer.md`: under `data/paper_account_store.py` and
  `settings.LOCAL_DATA_ROOT`: `paper_lab.db`, `resolve_paper_lab_database_url`, the `ledger`
  and `starting_cash` args, backups cover both files, Postgres needs `PAPER_LAB_DATABASE_URL`.
- `docs/experiments/lab_README.md`: an **appended dated note** (append-only rule; shared rule
  2 is not edited): "2026-11-2x: lab cash source decided by the operator on 2026-11-25: a
  separate $50,000 lab paper ledger (`PAPER_LAB_STARTING_CASH`), its own database file, never
  the main account. $5,000 per arm as in rule 2. Lab paper trading starts 2027-01-04."
- `docs/architecture/testing.md`: the new test file.
- `docs/architecture/webapp-and-gui.md`: the Paper Broker ledger switch.
- `docs/architecture/observability-and-apis.md`: the `ledger` query param.
- `docs/RUNBOOK.md`: one line in the backup/restore section naming `paper_lab.db`.
- `docs/HOW_TO_GUIDE.md`: a short "Lab ledger" subsection under the Paper Broker guide (and
  its `guide_anchor` if `shared/help_content.py` points at it).
- `CLAUDE.md`/`AGENTS.md`: one clause in the runtime pipeline paragraph that lab sleeves trade
  a separate $50k ledger, not the main account (a top-level fact). Mirrored by the sync hook.

## 8. Delivery and verification gate

- Targeted: `pytest tests/test_paper_lab_ledger.py tests/test_paper_account_store*.py
  tests/test_fmp_paper_broker*.py tests/test_start_of_day_equity.py tests/test_db_config.py
  tests/test_pilots_api*.py tests/test_agent_docs_sync.py -q`, all green.
- Webapp: `npm run --prefix webapp typecheck` clean, `PaperBroker.test.tsx` green, and the
  `npm run dev` browser check (mock and live; console clean; Main, Lab not-started and Lab
  unavailable render).
- Gate: `make local-ci ARGS="--profile quick"`, table pasted into the PR.
- Pre-merge live check (read-only): `sqlite3 "file:$HOME/.stockpy_local/quant_platform.db?mode=ro"
  "select count(*) from paper_orders where strategy_id like 'lab/%'"` returns 0, so the new main
  guard rejects nothing that exists today. Main account equity from
  `GET /pilots/paper-broker/account` is the same before and after deploy (apart from market
  moves between the two reads).
- PR states: defaults added (`PAPER_LAB_LEDGER_ENABLED=True`, `PAPER_LAB_STARTING_CASH=50000`,
  `PAPER_LAB_START_DATE=2027-01-04`), no real-money/Robinhood/queue/credential change, no
  change to the main account.

## 9. Risks and open questions for the reviewer

1. **Daemon-startup seed (3.7).** Seeding the lab file at daemon start makes the ledger visible
   in the webapp before 2027-01-04. Alternative: create it only on the first lab trade, and
   the webapp shows "not created yet" until then. I recommend the startup seed; say if you
   prefer lazy creation.
2. **Kill switch scope.** The global kill switch will halt lab orders too. That is what "same
   gates" means and I think it is right; a lab-only pause already exists in lab_README's safety
   stops (phase 2).
3. **Headroom.** The study files name eight arms (`lab/l1_momentum/{managed,raw}`,
   `lab/l2_ml_ranker/{blend,gbm}`, `lab/l3_quality/{multifactor,quality}`,
   `lab/l4_etf_trend/{trend,sixty_forty}`; L4 still needs the operator's OK). Eight x $5,000 =
   $40,000, leaving $10,000 for costs and drift; only arms that pass the backtest gate get cash
   (rule 4), so usually fewer. If more arms are ever registered, $50k fits at most ten with no
   buffer. That is a phase 2 sizing question, flagged here so it is not found on 2027-01-04.
4. **Readers that might later want both ledgers** (portfolio analytics, retrospectives) stay
   main-only in v1 by design.
