# Paper-sleeves ledger PR 3: webapp ledger awareness (batch review 15 br015)

Parent plan: `.claude/paper_sleeves_ledger_implementation_plan.md` (PR 3 scope: "API `?ledger=sleeves`,
webapp panel + mock parity"; Fable F6 moved the portfolio union into PR 2). Finding:
`docs/known_issues/batch_review_15_fixes_2026_12.md` br015. Deadline: before
`PAPER_SLEEVES_LEDGER_SWITCH_DATE` = 2026-12-07.

## Problem
From the switch `GET /pilots/paper-broker/portfolio` returns `positions = main rows + sleeves rows`, each
tagged `ledger`, but `account`/`owners`/`concentration` stay main-only and the webapp knows no `ledger`:
1. sleeves legs' `pct_of_equity` is against the sleeves ledger's equity, a merged row divides by main's;
2. the "All" chip count and merge-by-symbol add two separate accounts;
3. `legKey = symbol::strategy_id` collides for a legacy main leg and a sleeves leg of the same pair;
4. selecting a sleeves leg opens the (main-only) detail with Buy/Sell that trade main;
5. Experiments' `LEDGER_ORDER = [main, lab, shadow]` + exact-match filter: `sleeves` rows have a lowercase
   chip, `main+sleeves` rows show only under "All".

## Design decision
Option B from the finding: **the workbench is main-ledger only**, sleeves get a separate read-only view.
Option A (key and weight per ledger inside the workbench) would still leave the detail route, owner chips,
`account.equity` and Buy/Sell main-only, so it cannot make "a sleeves row never trades main" structural.

## Steps
Backend (`pilots/paper_broker.py`, `api/pilots_api.py`):
- `LEDGERS += "sleeves"`; `_read_store("sleeves")` via `paper_sleeves_ledger.open_sleeves_store(readonly=True,
  shared_engine=True)`; generalise `LabLedgerUnavailable` -> `LedgerUnavailable` (old name kept as alias).
- Sleeves account adds `ledger`, `switch_date`, `entries_moved` (null = unknown), `switched_at_utc`,
  `configured_starting_cash` from `sleeves_status()` (database-only, no quote fetch).
- `PaperLedgerParam = Literal["main", "lab", "sleeves"]`; unreadable = `error` on account, 503 on lists.
Webapp (skill order types -> client -> mock -> components -> tests):
- types: `PaperLedger += "sleeves"`, sleeves account fields, `PaperPortfolioPosition.ledger?`,
  `PaperPortfolioResponse.ledgers?` (`PaperPortfolioLedgerBlock`), `ExperimentLedger` + sleeves values,
  `ExperimentRow.legacy_open_on_main?`, `ExperimentLedgerStatus` sleeves fields.
- client: `ledgerQs` must send every non-main ledger (it sent only `lab`).
- mock: `mockPaperSleeves` state (running / not_created / unavailable) driving the four `?ledger=sleeves`
  reads and `mockPaperPortfolioFor`; honest rows only (WMT on both ledgers under different owners, unpriced
  XLE, M1-withheld closed trip); experiments rows `main+sleeves` / `sleeves` and a `ledgers.sleeves` block
  (incl. unavailable).
- `PositionWorkbench`: `isMainLedgerLeg` filter for list/count/merge/weights; `legKey` with ledger;
  `sleeves-ledger-notice` with link (`onShowSleevesLedger`).
- `LabLedgerPanel.tsx`: generalise to `PaperLedgerPanel({ ledger })` + `SleevesLedgerPanel`; lab test ids unchanged.
- `PaperBroker`: `?view=sleeves` tab; main strip/Reset hidden on both separate-ledger tabs; default
  selection main-only.
- `Experiments`: `Sleeves` chip, `experimentRowOnLedger` for `+`-joined ledgers, readable ledger cell, note.
- Help: `helpContent.ts` Paper Broker text names the Sleeves tab and the main-only list.

## Documentation
`docs/known_issues/batch_review_15_fixes_2026_12.md` (br015 fixed; footer counts),
`docs/architecture/webapp-and-gui.md`, `docs/architecture/testing.md`, `docs/architecture/execution.md`
(`?ledger=`), `docs/RUNBOOK.md` §3.37 switch-day checks. CLAUDE.md/AGENTS.md unchanged (no rule changed).

## Verification
Targeted pytest (`tests/test_paper_sleeves_ledger.py`, `tests/test_paper_lab_ledger.py`), webapp typecheck +
full vitest + build, `make local-ci ARGS="--profile quick"`, dev-server browser check in mock mode and against
a live `api.pilots_api` on a seeded post-switch `LOCAL_DATA_ROOT`.

## Defaults changed
None. No setting added or changed; paper trading behavior is unchanged (UI and read-only API only).
