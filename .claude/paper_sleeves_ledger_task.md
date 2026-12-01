# Paper-sleeves ledger — task tracker

Plan: `.claude/paper_sleeves_ledger_implementation_plan.md` (its last section, "Operator answers +
Fable review amendments", overrides the earlier sections). Three PRs.

## PR 1 — inactive infrastructure (this PR, branch `paper-sleeves-ledger-infra`)
Depends on #1590 (`unpriced-marks-haircut`); built on it, merges after it.

- [x] `execution/paper_sleeves_ledger.py`: ledger, opener, broker, seed, audited cash change,
      switch date, sticky marker (UTC instant, insert-once, in-process cache), `entries_moved`,
      `opens_exposure`, DB-only `sleeves_status`
- [x] `db_config.resolve_paper_sleeves_database_url` (main and lab refused; lab resolver refuses sleeves)
- [x] Settings: `PAPER_SLEEVES_LEDGER_ENABLED`, `PAPER_SLEEVES_STARTING_CASH`,
      `PAPER_SLEEVES_LEDGER_SWITCH_DATE` (UNSET, amendment F2), `PAPER_SLEEVES_DATABASE_URL`;
      ALLOWED / SECRET / BOOTSTRAP keysets; "Paper sleeves ledger" editor group + mock.ts mirror
- [x] Store guards: `ledger="sleeves"`; main refuses sleeve entries (open/add/flip) after the switch,
      entry snapshot raises; multi-leg/roll/retag refuse sleeve ids on main unconditionally
- [x] Broker step 1c (before any quote fetch)
- [x] Start-of-day equity file per ledger (`start_of_day_equity_sleeves.json`)
- [x] Corporate actions on the sleeves ledger + `FetchMemo` shared across main/sleeves/lab
- [x] Daemon seed (`_ensure_paper_sleeves_ledger`)
- [x] conftest: session baseline + per-test redirect; cache registry entry
- [x] CLI `scripts/paper_sleeves_ledger.py --status | --set-starting-cash`
- [x] Tests `tests/test_paper_sleeves_ledger.py` (mutation-checked)
- [x] Docs: execution.md, data-layer.md, testing.md, RUNBOOK
- [x] Gates: targeted tests, `make local-ci ARGS="--profile quick"`, `make ci`

## PR 2 — the switch (not started)
Runner routing (forward-test close-on-main + reopen-on-sleeves per Q3/F1), `SleeveLedgers`,
`mark_switched` on the first cycle, union readers (F6/F7), cap base = sleeves equity and the
settings-description rewording, rule-arm 10% reserve dropped on sleeves (numbered S3 amendment),
M1/S3 amendments citing the marker instant (F3/F4/F5/F8), client_order_id bucket offset (F9),
CLAUDE.md/AGENTS.md, set `PAPER_SLEEVES_LEDGER_SWITCH_DATE=2026-12-07`.

## PR 3 — surfaces (may be deferred)
Paper Broker sleeves tab, API `?ledger=sleeves`, sessions, mock parity.
