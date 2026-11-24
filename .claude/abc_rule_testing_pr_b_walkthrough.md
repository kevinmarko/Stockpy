# PR-B walkthrough: rule-study shadow ledger + S2 ATR stop

Plan: `.claude/abc_rule_testing_pr_b_implementation_plan.md` (Revision 2 governs). Tracker:
`.claude/abc_rule_testing_pr_b_task.md`. Study: `docs/experiments/s2_atr_stop.md`.

## What it does

For every new main_pipeline paper entry (on or after 2026-11-24), `RuleShadowStep` opens one
virtual leg per S2 arm (A=2.5, B=2.0, C=3.5 ×ATR) at main_pipeline's own entry price and entry
ATR. Each regular-hours cycle evaluates the open legs on the same dashboard row: exit signal first,
then the arm's ATR stop. No orders, no capital, nothing counted toward the freeze or Kelly.
`scripts/rule_study_report.py` prints progress only until the pre-registered read point.

## Pieces

| Piece | File |
|---|---|
| Rule-arm ids + isolation (for future paper-capital arms; none run) | `execution/rule_arm_ids.py`, `is_paper_sleeve_strategy`, `_bridge_exclusion_reason`, `family_of` |
| `experiment_arm` metadata | `OrderIntent` → `FMPPaperBroker.submit_order` → `apply_fill` |
| Study registry | `execution/rule_studies.py` |
| Leg store (`rule_shadow_legs`) | `data/rule_shadow_store.py` |
| Runner | `execution/rule_shadow.py::run_rule_shadow` |
| Step | `pipeline/production_steps.py::RuleShadowStep`, after `BrokerExecutionStep` |
| Universe source 7 + observe-only split | `pipeline/advisory_inputs.py`, `pipeline/production_steps.py::_split_rule_study_observe_rows` |
| Report | `scripts/rule_study_report.py` |
| Test isolation | `conftest.py::_isolate_rule_shadow_db_in_tests` + session baseline |

## Design decisions

- **Shadow ledger instead of paper-capital arms** (Fable checkpoint): real arms differ from A for
  reasons other than the stop (cash/cap/risk-gate rejections, fill timing, anchor drift, re-entry
  collisions). The ledger pairs exactly.
- **Observe-only names.** Keeping open-leg symbols in the universe is needed (arm C outlives
  main_pipeline's close), but such a name must not become tradeable. Names added only by the leg
  source are scored, then split off the dashboard, `ctx.symbols` and the module scores at the end
  of `RunPipelineStep`; only `RuleShadowStep` sees their rows. Residue: they still enter the
  cross-sectional `pre_compute` ranks (≤ 25 names, typically 0–3). Disclosed in
  `docs/architecture/execution.md` and the study doc.
- **Fail closed / never crash:** every write re-checks `should_persist(ctx)`; synthetic, abandoned
  and forced-account cycles write nothing; the step and runner never raise; the paper store is
  opened read-only.

## Defaults changed (features ship on)

- `RULE_STUDIES_ENABLED=True`, `RULE_STUDY_MAX_UNIVERSE_SYMBOLS=25`.
- The universe can gain observe-only symbols (open legs whose names no other source holds).
- No change to paper or live trading behavior.

## Verification

- Targeted: 442 passed (rule-study files, daemon step order, universe, census/liveness, docs sync,
  snapshot parity, forward-test and module sleeves).
- `make local-ci`: see the PR body.
