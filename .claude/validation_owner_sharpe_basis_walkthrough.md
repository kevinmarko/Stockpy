# validation_owner_sharpe_basis — walkthrough

**What changed and why.** `scripts/preflight_check.py` fails `validation_reports` for the live variant (V3X) on its full-sample numbers. A standalone V3X run reports a much higher Sharpe because the harness's CPCV mean-OOS averages only paths with a finite Sharpe; V3X is flat (hence NaN) in 28 of 45 paths. Evidence: `validation_owner_sharpe_basis_finding.md`.

**Behavior.** Verdicts, thresholds and `RISK_GATE_VALIDATION_OWNER_ENABLED` are unchanged. New, disclosure only:
- `validation/paper_rules_replay.py::active_span_metrics` → `variants.<V>.headline.active_span`; `execution/validation_owner.py` appends `; replay active span N of M days since DATE, active-span Sharpe S` to the pass / "fails on its own" reasons (older reports without the key: no clause; malformed span: no clause).
- `validation/metrics.py::run_cpcv_evaluation`, `validation/harness.py::ValidationReport`: `oos_paths_total` / `oos_paths_valid` in every `*_validation_summary.json`; `scripts/preflight_check.py::_sparse_oos_paths_note` shows ` (OOS paths valid N/M)` on `deployable=False` research entries.
- `validation/paper_rules_replay.py::_max_drawdown`: peak anchored at 1.0, so a first-bar loss is a drawdown (found by a test of the new span metric). Can change a window/`from_2025` MaxDD only when that window's first bar is a loss; the full-sample headline is unaffected (every variant's first bar is flat).

**Defaults changed:** none (no setting added or changed).

**How to check.** `pytest tests/test_paper_rules_replay.py tests/test_validation_owner.py tests/test_metrics_cpcv_oos_aggregates.py tests/test_validation_oos_path_counts.py tests/test_preflight.py tests/test_refresh_validations.py`; then regenerate the reports and run `python scripts/preflight_check.py`.
