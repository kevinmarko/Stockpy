# Task: separate $50k paper-lab ledger

Plan: `.claude/paper_lab_ledger_implementation_plan.md`. Status: **plan in review** (no runtime code yet).

## Plan phase (branch `paper-lab-ledger-plan`)
- [x] Read CLAUDE.md, `docs/experiments/lab_README.md`
- [x] Map the current paper account (store tables, broker, sleeve cash claims, strategy_id isolation)
- [x] Compare options (a) account_id column, (b) second DB file, (c) virtual budget; pick (b)
- [x] Design: URL resolver, store args + id guards, factory, per-ledger start-of-day equity, API `ledger` param, webapp switch
- [x] Settings, tests (isolation + no-change pins), docs list, verification gate
- [ ] Parent session review: build / revise

## Build phase (branch `paper-lab-ledger`, after approval)
- [ ] 1. `execution/lab_sleeve_ids.py`, `db_config.resolve_paper_lab_database_url`, settings, conftest isolation fixture
- [ ] 2. `PaperAccountStore(ledger=, starting_cash=)`, `lab/` guards, lab bridge skip, exclusion reason
- [ ] 3. `FMPPaperBroker` pass-through, `execution/paper_lab_ledger.py`, per-ledger `start_of_day_equity`
- [ ] 4. API `?ledger=` on account/positions/orders/closed-trades, `pilots/paper_broker.py`, daemon-startup seed
- [ ] 5. Webapp: types, client, mock, `PaperBroker.tsx` switch, help, tests; browser check mock + live
- [ ] 6. Docs: execution.md, data-layer.md, lab_README.md dated note, testing.md, webapp-and-gui.md, observability-and-apis.md, RUNBOOK, HOW_TO_GUIDE, CLAUDE.md/AGENTS.md
- [ ] Targeted tests green, `make local-ci ARGS="--profile quick"` table in PR, read-only live check (no `lab/%` rows in main DB)
