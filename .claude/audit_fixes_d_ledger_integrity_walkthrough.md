# Audit fixes D: ledger and cycle integrity - walkthrough

All six findings were confirmed in the current code and fixed; details, root causes and the reasoning for each choice are in `docs/known_issues/audit_group_d_ledger_integrity_2026_11.md`.

Judgment calls worth a reviewer's eye:

1. `reset_account` keeps `paper_corporate_actions` (exactly-once markers) and `paper_corporate_action_checks`. They are keyed by symbol/ex-date, all predate the reset, and a later position is not entitled to them; deleting them could re-apply an old split.
2. `evaluate_portfolio` gained `model_trades_only=True`; the retrospective composer passes False (its isolated store holds one trade, possibly manual).
3. The advisory excursion input in `pipeline/advisory_inputs.py` had the same bug and was filtered too (not in the brief).
4. The meta bootstrap unregisters AFTER the loads so the registry is never transiently empty (empty reads as P=1.0).
5. `PAPER_PIPELINE_FLAT_PROBE_SIZING` (S6) was disclosed (not blocking) so the ALLOWED_KEYS guard holds; only the two S5 exit keys block `deployable`.
6. Existing tests that wrote strategy-less trade rows now use `strategy="main_pipeline"`.
