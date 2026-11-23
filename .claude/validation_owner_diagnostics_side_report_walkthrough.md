# Walkthrough: validation owner reads the diagnostics side report

## The bug
`execution/validation_owner.py` decides whether `main_pipeline` is validated in two steps:
1. Is the paper-rules **family** deployable? It reads `reports/paper_rules_family_validation_summary.json`.
2. Does the **live variant** pass on its own numbers? It read those numbers from
   `paper_rules_diagnostics` inside the same file.

The harness writes that summary file (`validation/harness.py::_write_json_summary`, from
`to_summary_dict()`), and the diagnostics are not part of it.
`scripts/refresh_validations.py::_validate_single_strategy` attaches them to its in-memory summary
only after the file is written, and saves them to `<output_dir>/paper_rules_family_paper_rules_diagnostics.json`.
So on every real machine, step 2 failed with "paper_rules_diagnostics missing", however good the
variant was.

## The fix (reader side only)
- `diagnostics_path(strategy_id, reports_dir)` names the side report the same way the writer does.
- `_load_paper_rules_diagnostics(summary, reports_dir)`:
  - It uses an embedded key if one is present (the old layout, still accepted).
  - Otherwise it loads the side report through `_load_summary`, so a missing file, bad JSON or a
    non-object FAILs closed.
  - It accepts the side report only if `replay_span[:10]` equals
    `[start_date[:10], end_date[:10]]` from the summary. Both are the replay's first and last
    dates, so equal spans mean the same run. If either side is missing, it says "cannot confirm"
    and never guesses. A mismatch names both spans.
- Everything downstream is unchanged: variant lookup, calibration-cell check, DSR/Sharpe/MaxDD gates.

Why not compare mtimes: the harness re-writes summary files during its family recompute, so the
order of the two files' timestamps proves nothing.

## Why the tests missed it, and what guards it now
The reader's test fixture embedded the diagnostics in the summary, a layout that no writer
produces. Reader and writer were each tested against their own idea of the format, never against
each other.
- `_write` now produces the real two-file layout by default.
- `TestWriterReaderContract` runs the real `run_validations` writer with a stub shape-2 adapter and
  synthetic closes, then reads its output with the owner.

Revert check: with the old lookup restored, 23 tests fail.

## Verification
- Targeted: `test_validation_owner`, `test_preflight`, `test_pipeline_validation_owner_wiring`,
  `test_refresh_validations` and `test_agent_docs_sync`; 416 passed.
- Preflight in the cloud container skips `validation_reports`, because `ADVISORY_ONLY=True` there.
  The real check is the operator's Mac.
- `make local-ci ARGS="--profile pr"`: the table is in the PR.

## Defaults changed
None. `RISK_GATE_VALIDATION_OWNER_ENABLED` stays off. The only visible change is preflight's reason
text on a machine with real reports. It now gives V3X's own verdict, a FAIL, on the owner's own metrics: the full-sample Sharpe
and the 15-trial DSR. On the Mac after the 2026-11-23 re-run that was Sharpe 0.134 and DSR(15)
0.132. Correction: an earlier version of this line quoted 0.326 / 0.919, the single-variant
harness entry's CPCV Sharpe and one-trial DSR. The owner never reads those.
