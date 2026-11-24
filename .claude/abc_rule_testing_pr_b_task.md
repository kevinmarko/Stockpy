# PR-B task tracker: rule-study shadow ledger + S2 ATR stop

Plan: `.claude/abc_rule_testing_pr_b_implementation_plan.md` (Revision 2 governs).
Branch: `rule-arms-s2`.

- [x] B1 (Sonnet): `execution/rule_arm_ids.py`; isolation via `is_paper_sleeve_strategy`, the
      bridge exclusion and `family_of`; `tests/test_rule_arm_ids.py`.
- [x] B2 (Sonnet): `OrderIntent.experiment_arm` → `FMPPaperBroker.submit_order` → `apply_fill`;
      tests. The lead re-ran B1+B2: 210 passed.
- [x] Fable checkpoint review of the mirrored-arm design (H1–H8). Decision: S2 becomes a shadow
      ledger. H1 (universe retention keys off Robinhood fills, not paper closes) was verified in
      code and is fixed by the open-leg universe source.
- [x] Settings: `RULE_ARMS_ENABLED`/`RULE_ARM_MAX_ACCOUNT_FRACTION` replaced by
      `RULE_STUDIES_ENABLED` (True) and `RULE_STUDY_MAX_UNIVERSE_SYMBOLS` (25); `shared/env_io.py`
      ALLOWED_KEYS.
- [x] B3 (Opus): store, registry, runner, universe source, report, conftest fixture, tests. The lead
      re-ran them: 270 passed; reviewed `execution/rule_shadow.py`.
- [x] Lead: observe-only split. A name in the universe only for a leg would otherwise reach the
      advisory overlay, the Robinhood queue, main_pipeline paper BUYs and the sleeves.
      `UniverseBuild.rule_study_observe_only` + `_split_rule_study_observe_rows` at the end of
      `RunPipelineStep`; `RuleShadowStep` reads dashboard + observe rows with a read-only paper store.
- [x] Lead: `RuleShadowStep` in `pipeline/production_steps.py`, wired after `BrokerExecutionStep`;
      step-order test updated.
- [x] Lead: step tests (`tests/test_rule_shadow_step.py`).
- [x] Docs: `docs/experiments/s2_atr_stop.md` (pre-registration), README evidence sources and
      index, `docs/architecture/execution.md`, `docs/FEATURE_TIER_HISTORY.md`, CLAUDE.md/AGENTS.md
      daemon-steps line (mirrored).
- [x] Docs: `docs/architecture/testing.md` entries; regenerate `docs/settings_liveness.json` and
      `docs/settings_field_census.{json,md}`.
- [x] Fable pre-PR review of the full diff; findings 1–5 fixed with tests, 6 disclosed (walkthrough).
- [ ] `make local-ci` (one run); paste the table into the PR.
- [ ] Open the PR. List the changed defaults: `RULE_STUDIES_ENABLED=True`,
      `RULE_STUDY_MAX_UNIVERSE_SYMBOLS=25`, and the universe addition. Squash-merge, then sync main.

## Follow-ups (not in this PR)
- Record the HMM regime at leg open (the study doc now says v1 does not).
- Pre-read replay of past main_pipeline entries on daily bars, to estimate S2's divergence rate
  and σ_d (never the verdict).
- PR-C: HMM credit-proxy replay.
- A daily after-close run of `scripts/fill_entry_decision_outcomes.py`.
