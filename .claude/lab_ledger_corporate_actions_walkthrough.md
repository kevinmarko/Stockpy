# Lab ledger corporate actions: walkthrough (2026-11-26)

**Why.** The operator approved it on 2026-11-26 ("do the others"). The paper
corporate-actions work (#1482/#1484/#1494) left one gap, recorded in
`docs/known_issues/paper_corporate_actions_2026_11.md`: splits and dividends were
applied to the main paper ledger only. The paper-lab ledger needed the same step
before its sleeves trade on 2027-01-04.

**What.**
- **`pipeline/production_steps.py::PaperCorporateActionsStep`:** after the main
  ledger's run, a new `_run_lab(ctx)`:
  - opens the lab store, only when `lab_ledger_url()` resolves and the lab
    database already exists (it never creates it);
  - runs the same `run_paper_corporate_actions` on it, with the same
    `should_persist(ctx)` guard, and releases the store;
  - stores the report in `context_extras["paper_corporate_actions_lab"]`.
- **Logging:** moved into `_log(report, which)`, so each line names its ledger.
- **Independence:** a failure on either ledger is logged and never skips the
  other.
- **Kelly:** unaffected. Lab closes are never bridged to the Kelly `trades`
  ledger, so the Kelly-row correction never runs for them.
- **Cost today:** no FMP calls. The lab holds no positions, and the check
  markers are per store.
- **Not done:** the state snapshot has no lab corporate-actions field, so lab
  attention items show in the log and the run context only. A snapshot field is
  left for phase 2, when lab positions exist.

**Verification.**
- `tests/test_paper_corporate_actions.py::TestLabLedgerCorporateActions` (5
  tests): 4 fail on `origin/main`'s step and pass now. The fifth, which checks
  the lab database is never created, passes on both.
- One of them is end to end: a lab sleeve's 100 shares at $100 become 400 at
  $25 through a 4-for-1 split, via the step's own lab open.
- `tests/test_paper_corporate_actions.py`, `tests/test_orchestrator_daemon.py`,
  `tests/test_state_snapshot_parity.py`, `tests/test_paper_lab*.py` and
  `tests/test_production_steps*.py`: 705 passed.
