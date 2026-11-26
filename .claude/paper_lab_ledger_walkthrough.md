# Walkthrough: the separate paper-lab ledger

Plan: `.claude/paper_lab_ledger_implementation_plan.md` (Revision 2). Tracker:
`.claude/paper_lab_ledger_task.md`.

## What it is, in one paragraph

The paper lab's sleeves (`lab/<group>/<arm>`) get their own paper account: the same
`PaperAccountStore` tables in a **second database file**, `LOCAL_DATA_ROOT/paper_lab.db`. A paper
account's cash is the one `paper_account` row in its database, so two files means two cash
balances that cannot mix. The ledger starts with $100,000 and each arm gets $5,000 (operator,
2026-11-26: rule 2 as registered; 15 possible arms need $75,000). Nothing here changes real money, Robinhood, the queue,
credentials, or the main $1M paper account.

## Why a second file (and not a column)

Today every sleeve shares one cash row; isolation of *rows* depends on every reader filtering on
`strategy_id`. An `account_id` column would have kept that "isolation by filter" (39 call sites,
each a chance to leak) and needed a risky table rebuild on the live DB. A second file gives
isolation by construction: every existing reader keeps opening the main file and simply cannot see
lab rows. The live database is not migrated at all, so today's numbers cannot change.

## The pieces

| File | Change |
|---|---|
| `execution/lab_sleeve_ids.py` (new) | `lab_sleeve_id(group, arm)`, `is_lab_strategy()`; stdlib leaf |
| `db_config.py` | `resolve_paper_lab_database_url()` -> `(url, None)` or `(None, reason)`; `same_database()` |
| `data/paper_account_store.py` | `ledger="main"\|"lab"`, `starting_cash=`; id guards; lab never starts the Kelly bridge; lab refuses the main DB; `lab/` bridge exclusion |
| `execution/fmp_paper_broker.py` | passes `ledger` / `starting_cash` to its store |
| `execution/paper_lab_ledger.py` (new) | the only place a lab store/broker is opened; `ensure_lab_ledger()`, `lab_status()` |
| `execution/start_of_day_equity.py` | `ledger=` keyword; lab uses `start_of_day_equity_lab.json` |
| `desktop/daemon_runtime.py` | `_ensure_paper_lab_ledger()` at `start()` (seed once, no orders) |
| `pilots/paper_broker.py`, `api/pilots_api.py` | `?ledger=main\|lab` on account/positions/orders/closed-trades; main calls unchanged |
| `settings.py`, `shared/env_io.py`, `settings_keysets.py` | 5 settings; DSN is secret + bootstrap; tunables group |
| `conftest.py` | per-test and session redirects of the lab DB |
| webapp | `LabLedgerPanel` + "Lab ledger" tab; client/mock/types; help |

## How "cash can never cross" is enforced (two layers)

1. **Files.** Main and lab are different databases. Proven by tests that spend $900k on main and
   check lab cash is unchanged, and the reverse.
2. **Ids.** Even if code opened the wrong file, the main store refuses `lab/` ids and the lab store
   refuses everything else, writing nothing. Mutation check: replacing the guard with "allow all"
   fails 10 tests in `tests/test_paper_lab_ledger.py`; the file-separation tests keep passing,
   which shows layer 1 holds on its own.

Kelly: the lab store never builds the `transactions_store` bridge, and the bridge's exclusion
list also names `lab/`. The track record script and every main reader open the main file only.

## Gates

A lab broker is a normal `FMPPaperBroker`, so live-quote fills, costs, stale-quote rejection and
extended-hours rules are the same code. Tests show the kill switch stops a lab order (no quote
fetched, no cash moved) and a 3-hour-old quote is rejected as stale on the lab.

## Verification

- `tests/test_paper_lab_ledger.py`: 72 passed. Existing store, broker, settings, API, daemon and
  keyset suites: green (one keysets pin extended with the new DSN, with its reason).
- Webapp: typecheck clean; `LabLedgerPanel.test.tsx` + `PaperBroker.test.tsx` 62 passed.
- Browser, mock mode (checked with the earlier $8,000 default; the panel reads every figure from
  the API, so only the number differs): Lab tab renders the seeded cash, start date from the API, no console errors;
  main strip hidden on the tab and back on Portfolio.
- Browser, live mode (real Pilots API on a throwaway data root): lab cash $7,499.99 after a $500
  MSFT lab fill, the main store refused the same `lab/` order, MSFT flagged "partly at cost"
  (no network for quotes in the sandbox). Only failing request: the Control API `:8601/jobs`,
  which was not running. The real `~/.stockpy_local/paper_lab.db` was never created.
- Full `make local-ci`: see the PR (conftest.py changed, so the full gate applies).

## Added after review (parent session's asks, operator's figures unchanged)

- **Audited cash change.** `scripts/paper_lab_ledger.py --set-starting-cash N --reason ...` (and
  `execution.paper_lab_ledger.set_starting_cash`): only while the lab ledger has no orders,
  positions or closed trades; logs who, when, old, new and why in `paper_lab_cash_changes` (lab DB
  only). `--status` prints the ledger and its log.
- **Fractional fills checked.** $10 of a $400 stock buys and sells 0.025 shares on the lab broker
  (the 500-name equal-weight control at $5,000 is about $10 a name). Costs are proportional.
  Known gap, pinned in a test: real brokers round SEC/TAF sell fees up to $0.01 per trade (about
  10 bps on $10); the model does not.
- **Final sizing (operator, 2026-11-26):** $100,000 ledger, $5,000 per arm. Earlier drafts used
  $8,000 / $500; three different figures were relayed between sessions before this one.

## Not in this PR

The lab sleeves themselves (phase 2): picking baskets, the replay twin, `scripts/lab_report.py`,
fractional-share support for the 500-name equal-weight control, and the lab's own risk-context
wiring. They trade through `open_lab_broker()` when built.
