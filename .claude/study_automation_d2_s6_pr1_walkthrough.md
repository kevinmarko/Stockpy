# Study automation D2 / S6 PR 1: collection (walkthrough)

Plan: `.claude/study_automation_d2_s6_implementation_plan.md` (APPROVED 2026-11-28), sections 2, 4, 5 "PR 1", 6
and "Operator answers". Scope: the collection only. S6 stays `collection_not_built`: `KIND_SIZING` is NOT in
`SUPPORTED_KINDS` and `STUDY_QUEUE[1].definition` is still None (both are PR 2, with the read and the
`PAPER_PIPELINE_FLAT_PROBE_SIZING` key). The tests build the plan's definition and patch `SUPPORTED_KINDS`.

**Defaults changed:** none. No new setting. `entry_decisions` gains a nullable `sizing_path` column through the
idempotent migration; `quant_platform.db` gains the `rule_shadow_sizing` table on the shadow store's next
write. Orders are unchanged (the orchestrator change is an alias plus one log field).

## What was built

| File | Change |
|---|---|
| `execution/paper_probe.py` (new) | `probe_weight_for_row(row, base_weight, settings_obj=None)`: the body of `main_orchestrator._probe_weight_for_row`, moved verbatim; `settings_obj` supplies the Dual Momentum keys (default: the live singleton). Stdlib-only imports. |
| `main_orchestrator.py` | `_probe_weight_for_row` is now a thin alias that calls `probe_weight_for_row(row, base_weight, settings)` with the module's own `settings` (identical outputs; existing `monkeypatch.setattr(mo, "_probe_weight_for_row", ...)` tests still work). `_rec` logs `sizing_path` from the row's `Sizing_Path` (log only). |
| `execution/rule_studies.py` | `KIND_SIZING`; `PAUSE_PROBE_WEIGHT_OFF`; `SIZING_PROBE_KEY`; `RuleStudy.reference_equity`, `.max_weight_ratio` (`SIZING_ONLY_FIELDS`, refused on other kinds) and `.activation_controls` (frozen mapping, default empty, not in the identity); `_validate_sizing_study`; `definition_identity` adds the two sizing keys for this kind only; `resolve_queued` fills `activation_controls` from `controls_in_force` for a sizing study; `live_probe_weight`; `_sizing_pause_reason` (dispatched from `pause_reason` before the generic compare). |
| `execution/rule_study_promotion.py` | `control_keys(S6) = {PAPER_PIPELINE_PROBE_WEIGHT}`. |
| `data/rule_shadow_store.py` | Table `rule_shadow_sizing` (`RuleShadowSizing`, same `Base`; unique `(study_id, symbol, source_entry_ts)`); `open_legs_and_sizing` (both legs + the row, one transaction, a row without a usable leg for each arm raises and writes nothing); `read_sizing(study_id, strict=True)`. |
| `data/entry_decision_store.py` | `TAKEN_COLUMNS` += `kelly_target`, `effective_weight`, `sizing_source`, `regime_multiplier`, `sizing_path`; new nullable `sizing_path` (VARCHAR(48)) in `_ADDED_STRING_COLUMNS`, `FRAME_COLUMNS`, `EntryDecision`, `write_cycle`. |
| `strategy_engine.py` / `pipeline/production_steps.py` | Operator answer 5: `evaluate_security` returns `Sizing_Path` (the sizing path tag up to its first `(`, `_sizing_path`); the strategy step threads it into the dashboard row (None default for an unscored ticker). Not in `config.COLUMN_SCHEMA`. Log only. |
| `execution/rule_shadow.py` | `_is_sizing_study`; `plan_new_legs` returns nothing for the kind; the shared decision matcher `_prepare_decisions` / `_match_taken_decision` (factored out of `plan_deferral_entries`, S4 behaviour unchanged); `SizingPlan`, `plan_sizing_entries`, `_sizing_info`, `_open_sizing_entries`; phase 1's live-multiple set (`live_mult_ids`) now covers deferral AND sizing studies; phase 2 runs `_open_sizing_entries` after settling and the pause check, on the raw dashboard rows (`dash_rows`, before extended-session bid pricing). |

Order inside one cycle for a sizing study: phase 1 exits (live multiple) -> settling check -> `pause_reason` ->
`_open_sizing_entries` (any paper session). One `_gate()` and one transaction for all of the cycle's pairs.

## Operator answer 5 (sizing-path column): built

The plan said to drop it if it touched the column-schema parity tests. It does not: `config.COLUMN_SCHEMA` is
unchanged, and `Sizing_Path` follows the precedent of `Action_Signal_Pre_Macro` and the sizing decomposition
columns (a non-schema dashboard column; pandera is `strict=False`). Checked by running `tests/test_config.py`,
`test_dashboard_validation.py`, `test_quantitative_models.py`, `test_strategy_engine.py`,
`test_state_snapshot_parity.py`, `test_production_steps_columns_contract.py`, `test_database_setup.py`,
`test_production_steps_*` and `test_investyo_mcp_server.py`: all pass. The value stored is the tag head
(`aggregate_kelly_5th_pct`, `vol_target_postcut_ramp`, `vol_target_fallback`, `cold_start_no_vol`, ...), not the
full tag (its numbers vary per cycle and would not fit a short column). It is copied into each sizing row.

## Deviations from the plan, and why

1. **"Entered in the current session" also means "in this cycle".** The plan says the row is "the same cycle's
   dashboard row: legs open only in the entry's own session". `run_rule_shadow` is not given the decision's
   cycle id, so "same cycle" is enforced as: the matched decision's `decided_at` is at or after
   `cycle_started_at` (else `late_open`; unknown start -> `cycle_start_unknown`). An entry made by an earlier
   cycle of the same session (the shadow step missed it) would otherwise take arm B's regime multiplier from a
   LATER row, a mild lookahead. In production the step runs in the entry's own cycle, so nothing is lost.
2. **Extra skip reasons**, each counted: `sizing_source_unavailable` (a taken row whose `sizing_source` is not
   kelly / probe / probe_floor: arm B cannot be derived), `row_unavailable` (a Kelly entry with no dashboard
   row this cycle: never a guessed "withheld" B = 0), `probe_weight_unavailable` (defensive: a non-finite probe
   output), `cycle_start_unknown`, and defensively `probe_weight_off` / `control_setting_unavailable` when the
   probe or the ATR multiple is unusable (the study is paused then anyway).
3. **`decision_ambiguous`** is: rows at the matched instant that disagree on session, sizing source or weight,
   or a decision session other than the cycle's (S4's reading carried over). Same-instant rows that agree are
   not ambiguous.
4. **Pause on a missing activation value.** `activation_controls` without a usable
   `PAPER_PIPELINE_PROBE_WEIGHT` pauses with `control_setting_unavailable` (fail closed). The plan lists the
   comparison but not this case.
5. **`activation_controls` is filled for the sizing kind only** in `resolve_queued` (the plan says
   `resolve_queued` fills it, without a kind). Keeping S2/S3/S4's resolved objects unchanged is the safer
   reading; nothing else reads the field.
6. **`freeze_identity` is not touched** (it lives in `execution/rule_study_read.py`, PR 2's file, and
   `SIZING_IDENTITY_KEYS` is in the plan's section 3); only `definition_identity` gets the two keys, as S4 PR 1
   did.
7. **`w_b_reason`** is `probe_entry` on a probe / floor entry (w_B = w_A), the live withholding reason when
   w_B = 0, and NULL when the probe applied.
8. **The ATR multiple helper** is the existing `live_deferral_multiple` (same key, same rules), not a new one.
9. **The S6 definition lives in the test file** (`s6_definition()` in `tests/test_rule_shadow_s6_sizing.py`,
   the plan's table plus `activation_controls={PROBE: 0.01}`); PR 2 sets `STUDY_QUEUE[1].definition`.
10. **The alias is a wrapper, not `_probe_weight_for_row = probe_weight_for_row`:** it passes the
    orchestrator's own `settings`, so a test that swaps `main_orchestrator.settings` still steers it exactly as
    before (pinned by `tests/test_paper_probe.py::test_alias_reads_the_orchestrators_settings`).

Verified against the code before relying on it: `_rec` writes `kelly_target` (raw row Kelly Target),
`effective_weight` (the sized weight), `sizing_source` and `regime_multiplier` on the `taken` row, written by
`_flush_entry_decisions` before `RuleShadowStep`; the entry snapshot (`build_entry_context`) carries
`effective_weight`; `RuleShadowStep` passes `cycle_started_at` (from `RunContext.started_at`) but no cycle id;
`controls_in_force` is built from `control_keys(defn)`; `paper_session_window` covers pre/post only;
`_leg_values` NULLs a weight <= 0.

## Interactions checked
- S2/S3/S4 unchanged: every new path is guarded by `kind == KIND_SIZING`; S4's matcher refactor is
  behaviour-identical (all S4 tests pass); a mixed S2+S3+S4+S6 test covers a pre and a regular entry.
- No orders, no paper-account write, no `transactions_store` row, no Kelly computation: AST tests in
  `test_rule_shadow_s6_sizing.py` and `test_rule_study_isolation_fixes.py`.
- Synthetic / abandoned / dry-run cycles: `RuleShadowStep` returns before the runner (unchanged); every new
  write is behind `_gate()`.

## Not done (PR 2 or out of scope)
- The read, the report / card branches, `PAPER_PIPELINE_FLAT_PROBE_SIZING`, `SUPPORTED_KINDS` and
  `STUDY_QUEUE[1].definition` (PR 2).
- The stale `settings.py` description of `PAPER_PIPELINE_SKIP_REGIME_GATES` (plan section 6, out of scope).

## Verification
Results are in the hand-off report (targeted tests, the origin/main failure check, the quick local CI profile
and the full offline suite).
