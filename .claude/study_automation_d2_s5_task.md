# D2 / S5 task tracker: trailing stop and time stop (collection, read, switch-on)

Plan: `.claude/study_automation_d2_s5_implementation_plan.md`. Registration: `docs/experiments/s5_exit_rules.md`.
Status legend: `[ ]` not started, `[~]` in progress, `[x]` done, `[-]` dropped (with why).

## 0. Plan
- [x] Draft the plan (2026-11-29; no code).
- [ ] Operator review: answers to section 13's questions 1–8 recorded in the plan.
- [ ] Plan marked APPROVED.
- [ ] Check whether `study-detail-queued-studies` (worktree `/home/user/wt-23`) has merged; note the merge order.

## 1. PR 1: collection (S5 stays `collection_not_built`)
Branch: `s5-exit-rules-collection` (off origin/main).

Code
- [ ] `execution/rule_studies.py`: `KIND_EXIT_RULES`, `ExitArmProfile`, `RuleStudy.exit_profiles`,
      `EXIT_RULES_ONLY_FIELDS`, `_validate_exit_rules_study`, identity keys for the kind only.
- [ ] `shared/market_hours.py`: `nyse_session_after(d, n)` (half days count, None on unknown calendar).
- [ ] `data/rule_shadow_store.py`: columns `high_water_price`, `high_water_at`, `high_water_guard_skips`,
      `time_stop_due_date` in `_ADDED_COLUMNS` / `FRAME_COLUMNS` / `_TS_COLUMNS`; `_leg_values`;
      `mark_seen(high_water_ids=)`; `bump_high_water_guard_skips`; `set_time_stop_due`.
- [ ] `execution/rule_shadow.py`: `_is_exit_rules_study`; open-time state in `plan_new_legs`;
      `evaluate_exit_rules_leg`; trailing level in `guard_blocked_stop`; old-quote stop reasons
      `{stop_atr, stop_trailing}`; the mark raise for `seen` legs; due-date recompute; `_past_hard_stop` for the
      kind; the `"exit_rules"` summary section.

Tests
- [ ] New `tests/test_rule_shadow_s5_exit_rules.py` (every case in plan section 8, PR 1).
- [ ] No-lookahead perturbation tests (future prices / ATR / signals; same-cycle level; due date).
- [ ] B-never-later-than-A seeded property test.
- [ ] Mixed S2+S3+S4+S6+S5 byte-identity test.
- [ ] `tests/test_shared_market_hours.py`: the session helper.
- [ ] Extend `test_rule_shadow_store.py`, `test_rule_studies.py`, `test_rule_shadow.py`, `test_rule_shadow_step.py`,
      `test_rule_shadow_extended_main_quotes.py`, `test_rule_study_isolation_fixes.py`, `test_rule_study_promotion.py`.

Docs
- [ ] Dated note in `docs/experiments/s5_exit_rules.md` (readings, seed, operator answers).
- [ ] `docs/architecture/data-layer.md`, `execution.md`, `testing.md`.
- [ ] `.claude/study_automation_d2_s5_pr1_walkthrough.md`.

Verification (paste results in the PR)
- [ ] Targeted tests: zero failures.
- [ ] `make local-ci ARGS="--profile quick"`: green.
- [ ] Self-review of the full diff; "Defaults changed: none" in the PR.
- [ ] PR opened, merged, local main synced.

## 2. PR 2: read, report-only adoption, switch-on
Branch: `s5-exit-rules-read` (off origin/main after PR 1).

Code
- [ ] `execution/rule_study_read.py`: `_build_exit_rules_report` (hard-stop cut, verdict order, exploratory),
      `EXIT_RULES_IDENTITY_KEYS`, pending branch, hide pending results.
- [ ] `scripts/rule_study_report.py`: dispatch and format (arms by rule).
- [ ] `execution/rule_study_promotion.py`: `derive_change` → `manual_adoption_only` for the kind.
- [ ] `execution/rule_study_queue.py`: `control_differs` for the kind.
- [ ] `pilots/rule_studies.py`: card branch, preregistered `exit_profiles`, frozen identity check.
- [ ] `pilots/rule_study_lab.py`: S5 arm rows (with or after the study-detail fix).
- [ ] `webapp/`: `types.ts`, `mock.ts` (`s5Study`, queue rows), `RuleTests.tsx`, `RuleTests.test.tsx`.
- [ ] `execution/rule_studies.py`: `SUPPORTED_KINDS` += kind; `STUDY_QUEUE[2].definition`.
- [ ] Only if question 6 = keys: plan section 5.2 (settings, allowlists, `DANGEROUS_KEYS`, live paper exit code,
      new pause reason, CLAUDE.md / AGENTS.md seven → nine).

Tests
- [ ] New `tests/test_rule_study_read_s5.py`; each new test shown failing against origin/main's read code.
- [ ] Update `test_rule_study_promotion.py`, `test_rule_study_queue.py`, `test_rule_study_report.py`,
      `test_pilots_rule_studies.py`, `test_pilots_rule_study_lab.py`, `test_pilots_experiments.py`,
      `RuleTests.test.tsx`.

Docs
- [ ] S5 dated note (collection built, activatable, report-only); README index row.
- [ ] RUNBOOK §3.30 (the read, `control_differs`, manual adoption).
- [ ] `docs/architecture/execution.md`, `testing.md`.
- [ ] `.claude/study_automation_d2_s5_pr2_walkthrough.md`.

Verification (paste results in the PR)
- [ ] Targeted tests: zero failures.
- [ ] `make local-ci ARGS="--profile quick"`: green.
- [ ] `npm run --prefix webapp typecheck` clean; vitest green; mock-mode `npm run dev` browser check of the S5 card
      and queue row, 0 console errors.
- [ ] `scripts/rule_study_queue.py --status` shows S5's honest reason.
- [ ] Only with 5.2: full `make local-ci` (`--profile pr`) and `tests/test_agent_docs_sync.py`.
- [ ] PR opened, merged, local main synced.

## 3. Around activation (no code)
- [ ] Before S5 activates: entries per week and ISO-week clusters from the first sample-size table after S4 or S6
      activates, for the operator's amendment decision (plan question 7).
- [ ] If S2 adopted a multiple other than 2.5: the dated note and the one-line definition PR (plan section 3).
- [ ] After activation: activation record and draft note reviewed; dated "activated" note added to the study file.
