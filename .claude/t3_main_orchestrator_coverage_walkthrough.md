# T3 walkthrough: `main_orchestrator.py` residual-branch coverage (2026-11-25)

Task T3 of the cloud-credit buildout plan (`.claude/cloud_credit_buildout_plan.md` on branch
`callingallships/stoic-hypatia-d42kat`). Test-only: no production file changed.

## 1. Re-measure

`docs/test_coverage_analysis.md` said 51%, with "live-broker/reconciliation branches" as the gap.
Measured on the current tree (1,310 statements):

| Scope | Before | After |
|-------|--------|-------|
| `pytest tests/test_main_orchestrator.py --cov=main_orchestrator` | 24% | 67% |
| every `tests/test_*.py` that imports the module (`-m "not network and not slow"`) | 89% (151 missed) | 98% |

The owning-file number is low because the broker path is pinned by other files
(`test_execute_broker_orders.py`, `test_paper_entry_rules.py`,
`test_entry_decision_orchestrator_hooks.py`). The suite-wide miss list is the real gap, so the tests
were written against it.

The documented "live-broker/reconciliation" residual is gone from this module: Alpaca's removal
(2026-09-30) took out the live broker (`resolve_broker_backend()` returns None when going live) and
reconciliation (skipped on the paper ledger). The going-live path is already tested.

## 2. Grouping

(a) Offline-testable, now covered in section 10 of `tests/test_main_orchestrator.py`: the
data-freshness gate, `run_pipeline`'s inner-context wiring, `_kelly_ledger_has_model_history`, the pure
order helpers' error arms, the snapshot/validation/daily-summary degrade paths, `_main_body_impl`'s
skip and failure paths, `main()`, and the `_execute_broker_orders` branches (unreadable account, kill
switch on an exit and a logging failure in its abort, failing exit, symbol-less row, raising entry
rule, earnings blackout with no BUY candidates, risk-on BUY under the paper regime veto, failing order
in the priority-queue drain with the entry log off and on).

(b) Not testable offline (listed with reasons in `docs/test_coverage_analysis.md`, Phase 7): the
`__main__` venv re-exec (lines 17–23), the CLI block (3487–3511), the import-time TensorFlow guard
(49–55), plus one defensive `except` around `import numpy` (2622–2623).

## 3. Conventions followed

- Offline only: in-memory `MockBroker` stack reused from `tests/test_execute_broker_orders.py`,
  hand-written store fakes, `settings` patched with `monkeypatch.setattr` (auto-restored), no
  `monkeypatch.undo()`, no top-level `sys.modules` writes.
- Fakes with properties are hand-written classes (`_RaisingAttr`, `_SummaryCtx`), not bare `MagicMock`
  (the convention `tests/test_control_api.py` pins).
- The synthetic-data gate: a synthetic cycle whose progress reporter fails still completes
  (`test_synthetic_progress_note_failure_never_fails_the_cycle`). The `may_persist` gate is passed
  explicitly on every broker test that turns the entry-decision log on.

## 4. Bugs

None found. One fixture was wrong, not the code: `_build_daily_summary` with a timezone-aware
`exit_ts`. `TransactionsStore.close_trade` always stores naive UTC, so the fixture now does too.

Seen in passing, outside T3: during the broad 100-file measurement run something created an empty
`~/.stockpy_local/output` (the `Settings` validator `mkdir`s `LOCAL_DATA_ROOT` and its `output`
subdirectory whenever a `Settings` is built without the conftest redirect). No file was written. The
offending test was not identified. `make ci` result for this check is recorded in the PR.

## 5. Verification

- `pytest tests/test_main_orchestrator.py`: all pass (counts in the PR).
- `make ci`: result in the PR.
- `ruff check --select=F821,F822,F823,E9` (the `make lint` set): clean. The full default ruleset
  shows only the 3 findings the file already had before this change.
