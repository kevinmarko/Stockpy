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

### PR 1 review fixes (2026-12-01)
- [x] Rebase onto main after #1590 / #1592 merged
- [x] S1 dormant marker read never blocks entries on a transient error; own "unreadable" reason
- [x] S2 multi-leg/roll/retag refusal listed as a live change in the PR body
- [x] S4 broker reports apply_fill's ledger refusal reason
- [x] S5 liveness attribution restored (lab DSN back to live_safe)
- [x] N1 lab/sleeves collision refused on the sleeves side only
- [x] N3 held positions under a retired label can still be reduced on the sleeves ledger
- [x] N5 GUI min = one step for the starting-cash fields
- [x] S3 → PR 2 (listed in the walkthrough's "PR 2 must"; done in PR 2)

## PR 2 — the switch (branch `paper-sleeves-ledger-switch`; walkthrough `.claude/paper_sleeves_ledger_pr2_walkthrough.md`)
- [x] `execution/sleeve_ledgers.py::SleeveLedgers` (modes main / routed / entries_blocked; one pacer
      per runner; one OrderManager + risk gate per ledger; tag/ledger_of; union reads)
- [x] Forward test: close on main (`ledger_switch`), reopen on sleeves only after main re-reads flat (Q3/F1)
- [x] Module sleeves: entries on sleeves, exits where held, no re-buy of a main name, max hold from legacy entry
- [x] Rule-arm sleeves: main_pipeline book from main, sleeve state unioned, reserve 0 on sleeves,
      capacity rows `ledger`, account/SOD from sleeves
- [x] `mark_switched` on the first routed cycle; marker `recorded_at` (wall clock) next to `switched_at`
- [x] F7 one price prewarm over both ledgers' symbols (zero extra FMP calls)
- [x] F9 client_order_id offset (+366 days) on the sleeves ledger
- [x] Union readers (§4 + F6): M1 load_rows, S3 rule_study_read, paper_outcomes, forward_tests,
      experiments, strategy_report_card, sleeve IC cross-check, paper_portfolio, universe source 7;
      today_changes / fill_impact disclosed main-only
- [x] Cap base = sleeves equity incl. legacy gross; settings descriptions reworded
- [x] S3 amendment 9 (reserve dropped, pooled read, F4/F5/F8, marker instant); M1 dated note
- [x] Conftest session pin of the switch date; daemon-start overdue warning
- [x] `PAPER_SLEEVES_LEDGER_SWITCH_DATE` default 2026-12-07
- [x] Docs: CLAUDE.md/AGENTS.md, execution.md, RUNBOOK §3.37, experiments README
- [x] Tests: `tests/test_paper_sleeves_ledger_{forward_test,module,rule_arm,switch}.py`, e2e extension,
      AST guard for main-only readers; mutation-checked
- [ ] PR opened / merged (the parent session's call; not pushed from here)

## PR 3 — surfaces (may be deferred)
Paper Broker sleeves tab, API `?ledger=sleeves`, sessions, mock parity.
