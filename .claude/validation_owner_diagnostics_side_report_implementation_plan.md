# Plan: the validation owner reads the diagnostics where the writer actually puts them

Slug `validation-owner-diagnostics-side-report`. Branch `validation-owner-diagnostics-side-report`, one PR.

## Context
`execution/validation_owner.py::_resolve` (shipped in #1254) judges `main_pipeline` in two steps. First it checks the family verdict in `reports/paper_rules_family_validation_summary.json`. Then it checks the matched variant's own numbers, which it reads from `data["paper_rules_diagnostics"]` inside that **same file** (`:248`).

On a real run the key is never in that file:

- The file is written by `validation/harness.py::_write_json_summary` from `report.to_summary_dict()`.
- `scripts/refresh_validations.py::_validate_single_strategy` (~`:4645`) adds `paper_rules_diagnostics` only to its in-memory `summary` dict, after the harness has already written the file.
- It then saves the diagnostics to a separate side report, `<output_dir>/paper_rules_family_paper_rules_diagnostics.json`.
- No code reads that side report.

So on real reports the owner always fails at "paper_rules_diagnostics missing", whatever variant is live and whatever its numbers. That is exactly what the operator's Mac preflight printed on 2026-11-21.

**Why tests missed it:** the fixture in `tests/test_validation_owner.py::_write` embeds the diagnostics inside the summary, a layout the pipeline never produces. The verdict today is unchanged (V3X fails on its own numbers, and `RISK_GATE_VALIDATION_OWNER_ENABLED` is off), but the check can never pass. That defeats its purpose.

**Goal:** the owner reads the real layout, and it can't accidentally pair the summary with a side report from a different run. The operator's existing Mac reports start working with no re-run.

## Design (reader-side fix; the writer is unchanged)

### `execution/validation_owner.py`
- Add `diagnostics_path(strategy_id, reports_dir)`, which returns `<reports_dir>/<id>_paper_rules_diagnostics.json`. It sits next to `summary_path` and uses the same naming as the writer.
- Add `_load_paper_rules_diagnostics(summary, reports_dir) -> (diag | None, err | None)`, which replaces the inline lookup at `:248`:
  1. **Embedded key present:** if the summary carries a `paper_rules_diagnostics` mapping, use it. This keeps the format the docstring and current tests describe.
  2. **Otherwise, the real layout:** load the side report with the existing `_load_summary` helper. It already fails closed on a missing file, unreadable JSON or a non-object.
     - **Missing file:** the reason is `paper_rules_family_paper_rules_diagnostics.json not found (run the paper-rules validation)`.
  3. **Same-run check:** the side report's `replay_span` must equal `[summary.start_date[:10], summary.end_date[:10]]`.
     - **Why that pairs them:** both are the replay's own date range. The harness's start and end are `X.index[0]`/`X.index[-1]`, and X is indexed on the variant returns, which are indexed on the replay dates. `replay_span` is that same `dates[0]..dates[-1]`.
     - **Mismatch:** the reason names both spans, e.g. "diagnostics are from a different run (replay_span A..B vs summary C..D)".
     - **Missing span or dates:** if either side lacks its span or dates, the reason is "cannot confirm the diagnostics belong to this summary's run". It never guesses (CONSTRAINT #6).
     - **Why not file timestamps:** I'm not using mtimes. The harness re-writes summary files during its family recompute, so mtimes don't order reliably.
- The checks after that are unchanged (variant present, calibration cell, DSR, Sharpe, MaxDD).
- Update the module docstring's step 2 to name the side report and the same-run check.

### Not changed
- `refresh_validations.py`: no change. Embedding the large diagnostics block into the harness-owned snapshot would grow every summary file that the PWA and the family glob read. The side report is already the documented home: `docs/architecture/validation-and-signals.md:55`.
- No thresholds, variants or settings change.

## Tests
- **`tests/test_validation_owner.py`:**
  - `_write` defaults to the **real layout**: a summary with `start_date`/`end_date` and **no** `paper_rules_diagnostics`, plus a side report carrying `replay_span`.
  - A `layout="embedded"` option keeps one test for the embedded path.
  - Existing `drop=` cases keep working on whichever file holds the diagnostics.
  - New cases:
    - side report missing: False, reason "…paper_rules_diagnostics.json not found";
    - side report unreadable JSON: False;
    - `replay_span` differs from the summary dates: False, both spans in the reason;
    - `replay_span` absent, or summary dates absent: False, "cannot confirm…";
    - the embedded key wins when both are present;
    - real layout plus V3X diagnostics that pass, with the live calibration cell: True. This is the case that fails on today's code.
- **New writer↔reader contract test** (the gap that let this through), in `tests/test_validation_owner.py`:
  - Drive the **real** `scripts.refresh_validations.run_validations(strategies=["paper_rules_family"], output_dir=tmp_path, n_cpcv_splits=4)`.
  - It runs the **real** `StrategyValidationHarness` with a stub registry entry named `paper_rules_family`. The entry is a shape-2 adapter returning `(X, y, strategy_fn)`, where `strategy_fn.diagnostics` has the real top-level shape (`replay_span`, `selection_and_dsr`, `variants`).
  - Patch `_download_closes` with synthetic closes, following `TestUniverseCoverageDispatch`'s pattern in `tests/test_refresh_validations.py`.
  - Then assert:
    - the on-disk summary lacks the key;
    - the side report exists;
    - `vo._load_paper_rules_diagnostics(summary, tmp_path)` returns the diagnostics with no error, i.e. the spans pair.
  - This deliberately checks the contract, not the deployability numbers, which on synthetic data would be arbitrary.
- **`tests/test_preflight.py`, `tests/test_pipeline_validation_owner_wiring.py`:** re-run. If any of their fixtures embed the key, they keep passing.
- **Revert check:** the new real-layout and contract tests fail with the old `:248` lookup restored.

## Documentation
- `docs/RUNBOOK.md` (~`:474`, validation owner): name the side report and the same-run check. After pulling this fix, the existing Mac reports give V3X's own verdict with no re-run. That is expected to be a FAIL on V3X's single-variant numbers, which I'll quote from the file rather than predict.
- `docs/known_issues/validation_gate_wrong_population_2026_11.md`: a "Follow-up bug (2026-11-23)" paragraph covering the root cause, the fix, and why the tests missed it (a fixture shared between reader and writer tests).
- `docs/known_issues/README.md`: refresh the row's status.
- `docs/VALIDATION_STRATEGY_FIX_LOG.md`: a dated entry. This is a fix to how the gate reads its inputs; no threshold changes.
- `docs/architecture/validation-and-signals.md`: one sentence saying the owner reads the side report.
- `.claude/validation_owner_diagnostics_side_report_{implementation_plan,task,walkthrough}.md`.
- `CLAUDE.md`/`AGENTS.md`: no change.

## Defaults changed by a `git pull`
**None.** No settings change, and `RISK_GATE_VALIDATION_OWNER_ENABLED` stays off. The only visible change is preflight's `validation_reports` reason text on a machine with real reports. It moves from "paper_rules_diagnostics missing" to the live variant's actual verdict.

## Verification
1. Targeted: `tests/test_validation_owner.py`, `tests/test_preflight.py`, `tests/test_pipeline_validation_owner_wiring.py`, `tests/test_refresh_validations.py`, `tests/test_agent_docs_sync.py`.
2. Revert check, as above.
3. `.venv/bin/python scripts/preflight_check.py` here. With no local reports it should still fail closed with "not found".
4. `make local-ci ARGS="--profile pr"`, with the table in the PR. Then a ready PR, self-review, rebase merge and sync main.

**On your Mac afterwards:** `git pull`, then `python scripts/preflight_check.py`. No re-run is needed. Expect `validation_reports` to show V3X's own verdict instead of "diagnostics missing".
