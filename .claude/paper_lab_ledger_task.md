# Task: separate paper-lab ledger ($100,000, $5,000 per arm)

Plan: `.claude/paper_lab_ledger_implementation_plan.md` (Revisions 2 and 3 at the top). Walkthrough:
`.claude/paper_lab_ledger_walkthrough.md`.

## Plan phase
- [x] Map the current paper account, compare options, pick (b) a second database file
- [x] Operator review: build it, daemon-startup seed, real-scale sizing ($500 or less per arm)

## Build phase (same branch, `paper-lab-ledger-plan`)
- [x] `execution/lab_sleeve_ids.py`, `db_config.resolve_paper_lab_database_url` + `same_database`, settings, conftest isolation
- [x] `PaperAccountStore(ledger=, starting_cash=)`, `lab/` guards (fills, multi-leg, roll, snapshot, retag), lab bridge skip, exclusion reason
- [x] `FMPPaperBroker` pass-through, `execution/paper_lab_ledger.py`, per-ledger `start_of_day_equity`
- [x] API `?ledger=` on account/positions/orders/closed-trades, `pilots/paper_broker.py`, daemon-startup seed, tunables group, env_io/keysets
- [x] Webapp: types, client, mock (4 states), `LabLedgerPanel` + Lab ledger tab, help, tests; browser check mock + live
- [x] Docs: execution.md, data-layer.md, lab_README.md dated note, testing.md, webapp-and-gui.md, observability-and-apis.md, RUNBOOK, HOW_TO_GUIDE, CLAUDE.md/AGENTS.md
- [x] Targeted tests green; isolation tests mutation-checked (guards off -> 10 fail)
- [x] Audited `--set-starting-cash` script + fractional-fill / cost checks (parent session's asks)
- [x] Operator's final sizing (2026-11-26): $100,000 ledger, $5,000 per arm (rule 2 as registered)
- [x] Full `make local-ci` (conftest.py changed): all steps PASS on HEAD 5b7ed9ae (21,350 offline + 62 slow passed); table in the PR
