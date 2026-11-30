# Task tracker: unpriced paper marks written down to $0 (2026-11-30)

Plan: `.claude/unpriced_marks_haircut_implementation_plan.md` (the "Amendments after Fable review"
section governs). Branch: `unpriced-marks-haircut`. Walkthrough:
`.claude/unpriced_marks_haircut_walkthrough.md`.

- [x] A. `AccountSnapshot.unpriced_value` / `unpriced_symbols` / `unpriced_has_short` (defaults keep
      every non-paper source unchanged).
- [x] B + amendment 5. Paper store: `_resolve_position_prices` returns `_MarkedPrices` carrying its own
      `unpriced` list; `get_account`, `get_account_and_positions` and `_position_snapshots` read it from
      that result (attribute only as a fallback for plain-dict test doubles); non-finite row → value None.
- [x] C + amendment 3. `execution/unpriced_marks.py`: `unpriced_exposure` (ledger_value vs
      context_value), `exposure_block_reason`, `sod_equity_to_record`, `repriced_gain`.
- [x] D + amendment 7. Risk gate: size / heat / daily loss write unpriced holdings to $0; blocks
      (unmeasurable, short, equity not > 0, over the limit) come before the "equity ≤ 0 → skip" branch;
      fully priced contexts byte-identical.
- [x] E + amendment 2. `start_of_day_equity.for_risk_gate` (record rule, `unpriced_symbols` in the
      record, repriced-gain adjustment, old files unchanged); the six writers call it.
- [x] F + amendment 1. `RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION` = 0.005 (settings, env_io allowlist,
      `.env.example`, "Risk Gate" tunables group, webapp mock fixture, keyset size pins). Not DANGEROUS.
      Not added to `GET /thresholds` (no risk-gate setting is there; the Settings editor shows it).
- [x] Amendment 6: Kelly sizing still converts against E; noted in the walkthrough and docs.
- [x] Amendment 8: queue_builder / flatten_proposal contexts pinned; lab preview path covered;
      `gate_digest` regexes still match (block wordings kept); no help text described the old rule.
- [x] Tests: `tests/test_risk_gate_unpriced_marks.py`, `tests/test_unpriced_marks.py`, lab / broker-live /
      orchestrator additions, updated pins (`test_execute_broker_orders`, `test_risk_gate`, forward-test
      and rule-arm fakes, keyset sizes, tunables).
- [x] Old-code check: 8 representative tests fail with the origin/main source files restored.
- [x] Docs: `docs/architecture/execution.md`, `docs/architecture/testing.md`,
      `docs/known_issues/unpriced_marks_froze_paper_buys_2026_11.md` + README row, RUNBOOK §3.32,
      dated notes in `docs/experiments/{lab_README,s3_entry_rules,m1_module_sleeves}.md`.
- [x] Gates: targeted tests, `make ci`, `make local-ci ARGS="--profile quick"` (results in the PR).
- [x] Draft PR (not merged; operator merges after the lab's first day is verified, then restarts the
      daemon).
