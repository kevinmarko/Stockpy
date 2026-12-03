# Task tracker: paper-sleeves ledger PR 3 (webapp ledger awareness, br015)

Plan: `.claude/paper_sleeves_ledger_pr3_webapp_implementation_plan.md`.
Walkthrough: `.claude/paper_sleeves_ledger_pr3_webapp_walkthrough.md`.

- [x] Backend: `pilots/paper_broker.py` sleeves ledger (`LEDGERS`, `_read_sleeves_store`, `_sleeves_fields`, `LedgerUnavailable`)
- [x] API: `PaperLedgerParam` += sleeves; 503 / `error` for an unreadable ledger
- [x] pytest: `TestApiSleevesLedger` (8 tests) in `tests/test_paper_sleeves_ledger.py`
- [x] types.ts: ledger types and fields
- [x] client.ts: `ledgerQs` sends every non-main ledger (+ `client.test.ts`)
- [x] mock.ts: sleeves ledger states, mixed-ledger portfolio, experiments sleeves rows/blocks
- [x] PositionWorkbench: main-only list/count/merge/weights, ledger-aware keys, notice + link
- [x] LabLedgerPanel -> PaperLedgerPanel({ ledger }) + SleevesLedgerPanel
- [x] PaperBroker: Sleeves ledger tab; main strip/Reset hidden; main-only default selection
- [x] Experiments: Sleeves chip, `+`-joined ledger filter, ledger cell, switch note
- [x] Help text (helpContent.ts)
- [x] Webapp tests for every honesty branch (sleeves row, unavailable / not-created ledger, key collision)
- [x] typecheck, full vitest, build
- [x] Browser check: mock mode
- [x] Browser check: live backend (seeded post-switch LOCAL_DATA_ROOT)
- [x] Docs: known issue br015, webapp-and-gui, testing, execution, RUNBOOK §3.37
- [x] `make local-ci ARGS="--profile quick"` (result in the PR)
- [x] PR
