# Preflight registered-only review fixes: walkthrough

Fixes the 11 findings of a code review of #1162 (`ea0b9b49`). Plan:
`.claude/preflight_registered_only_review_fixes_implementation_plan.md`. This is a bug fix in a gate
(allowed under the feature freeze) and goes through a PR. No threshold, setting or strategy changed.

## What changed

**`scripts/preflight_check.py::check_validation_reports`**
- An empty or unimportable `STRATEGY_REGISTRY` no longer passes. The check FAILs with
  `strategy registry unavailable (<reason>); judged every summary file instead`, logs at WARNING (it was
  DEBUG), and judges every summary file. Before, an empty registry meant nothing was registered and nothing
  could be missing, so the gate was fail-open.
- The PASS message reports the judged registered reports and the ignored unregistered files separately.
  It used to say "All 53 ..." although the archived files were skipped.
- Unreadable summary files are classified by the id in their file name. One whose id is not registered is
  skipped (an archived summary no longer fails the gate). One whose id is registered is reported once, as
  "could not parse"; it used to be reported a second time as "no validation report".
- A summary with no `strategy_id` falls back to the file name minus `_validation_summary.json`. The old
  fallback, `f.stem` (`x_validation_summary`), never matched a registry key. JSON that is not an object is a
  parse failure rather than an `AttributeError` swallowed by the generic handler.
- `registered_only` now defaults to True, which is what `run_checks` and `--validation-staleness-only`
  already passed. `registered_only=False` keeps the old all-files behavior. The docstring says so.

**`tests/test_preflight.py`**
- `run_checks` is asserted to call `check_validation_reports(..., registered_only=True)`.
- New cases in `TestValidationReportsRegisteredOnly` cover the empty-registry and unimportable-registry paths
  (FAIL with the "strategy registry unavailable" text, every file judged) and the other changed behavior
  from the gate-logic list above: the split PASS message, corrupt archived vs corrupt registered files, the
  `strategy_id` fallback, non-dict JSON and the new default.
- The existing tests that exercise the all-files behavior now pass `registered_only=False` explicitly, since
  the default changed.

**`docs/HOW_TO_GUIDE.md`, `docs/RUNBOOK.md`, `deploy/crontab.txt`**
- The preflight table row, harness paragraph, RUNBOOK §3.4 and the cron comments said "at least one report
  exists" and pointed at `python -m validation.harness --strategy main_pipeline ...`. They now say the check
  judges every strategy in `scripts/refresh_validations.py::STRATEGY_REGISTRY` (missing report = FAIL;
  archived summaries ignored; registry unavailable = FAIL and judge everything), and give
  `python -m scripts.refresh_validations --strategies <name>` as the remedy.

**`docs/VALIDATION_STRATEGY_FIX_LOG.md`, `docs/signals/{cross_sectional_momentum,graham_value,macd_momentum}.md`**
- The 2026-11-15 re-run tables now show the measured 2026-09-26 values from
  `reports/history/*_validation_history.jsonl` instead of inferred bounds: `cross_sectional_momentum` PBO
  0.356 -> 0.867, `macd_trend` DSR 0.9519 -> 0.9493, `deep_value_edgar_pit` Sharpe 0.528 -> 0.494.
- Each signal doc's re-run write-up now sits inside its "Backtest Validation" section as a `###`
  subsection. #1162 had appended it after the section.

**`.claude/preflight_registered_only_review_fixes_{implementation_plan,task,walkthrough}.md`**: the PR
artifacts CLAUDE.md rule 6 requires. #1162 shipped none.

## Design decisions
- **Allowlist (the registry), not `pilots/validation_trend.py`'s archived-strategy denylist.** A gate must
  fail closed for any registered strategy and drop a strategy automatically once it leaves the registry. A
  denylist needs a manual edit per removal and treats anything unknown as judgeable-or-skippable by accident.
  The Pilots view intentionally keeps showing non-archived orphans, so the two surfaces answer different
  questions: "what exists" versus "what must be deployable".
- **Registry read by import, not AST parsing.** The import is about 0.3 s (measured) and judges the registry
  the refresh script actually runs. An AST parse could disagree with it.
- **Honest state kept.** Nothing here hides the failing registered strategies the check reports; the fix only
  stops archived files, parse noise and an empty registry from deciding the result.

## Verification
Run on 2026-11-15 in this worktree with the main checkout's `.venv`:

- `pytest tests/test_preflight.py`: 178 passed (155 before this change).
- Targeted set (`test_preflight`, `test_preflight_runner`, `test_advisory_only`, `test_operator_ergonomics`, `test_help_content`, `test_agent_docs_sync`, `test_pilots_validation_trend`): 312 passed.
- Offline suite (`pytest -m "not network and not slow" -n auto --dist loadgroup`): 12733 passed, 17 skipped, 0 failed.
- `make local-ci ARGS="--profile quick"`: lint, webapp-typecheck, webapp-test, webapp-build and bandit PASS; ml-audit and ml-lookahead SKIPPED (no watched path changed).
- Real-data check against the main checkout's `reports/` (read-only): FAIL listing the 7 registered `deployable=False` strategies (`forecast_direction_arima_hw`, `pairs_trading`, `rsi14_extremes`, `lgbm_ranker`, `macd_trend`, `cross_sectional_momentum`, `deep_value_edgar_pit`) and none of the 33 archived summaries.

Not run: the `pr` profile's slow suite, coverage floor and pip-audit.
