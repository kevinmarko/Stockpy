# D2 / S5 task tracker: trailing stop and time stop (collection, read, switch-on, adoption keys)

Plan: `.claude/study_automation_d2_s5_implementation_plan.md`. Registration: `docs/experiments/s5_exit_rules.md`.
Status legend: `[ ]` not started, `[~]` in progress, `[x]` done, `[-]` dropped (with why).

## 0. Plan
- [x] Draft the plan (2026-11-29; no code).
- [x] Operator answers 1–8 recorded (2026-11-29): take the live multiple at activation; no early read; build the
      keys and live exit code (PR 3).
- [x] Plan revised to the answers; PR split re-done (1 → 2 → 3).
- [x] Operator answers to the new questions N1–N4 (plan section 14.1, 2026-11-29).
- [ ] Plan marked APPROVED.
- [x] Track `study-detail-queued-studies` (worktree `/home/user/wt-23`): merged as #1555 before PR 2 started; PR 2 is built on it.

## 1. PR 1: collection (S5 stays `collection_not_built`)
Branch: `study-automation-d2-s5-pr1` (off origin/main 489eaa98, which includes #1553). Walkthrough:
`.claude/study_automation_d2_s5_pr1_walkthrough.md`.

Code
- [x] `execution/rule_studies.py`: `KIND_EXIT_RULES`, `ExitArmProfile`, `exit_profiles`, `multiple_at_activation`,
      `EXIT_RULES_ONLY_FIELDS`, `_validate_exit_rules_study`, identity keys for the kind only; `resolve_queued` fills
      `activation_controls` and replaces the arms with k_act (unusable → `activation_unreadable`).
- [x] `shared/market_hours.py`: `nyse_session_after(d, n)`.
- [x] `execution/paper_entry_rules.py`: pure `evaluate_trailing_stop`, `time_stop_due` (shared with PR 3).
- [x] `data/rule_shadow_store.py`: six nullable leg columns; `mark_seen(high_water_ids=)`;
      `bump_high_water_guard_skips`; `set_time_stop_due`; `bump_time_stop_wait`; `close_leg(exit_session=)`.
- [x] `execution/rule_shadow.py`: `evaluate_exit_rules_leg`; the mark raise; time-stop waits; due-date recompute;
      old-quote stop reasons `{stop_atr, stop_trailing}`; trailing guard disclosure; `_past_hard_stop` for the kind;
      the `"exit_rules"` summary section.

Tests
- [x] New `tests/test_rule_shadow_s5_exit_rules.py` (plan section 8, PR 1).
- [x] Lookahead perturbation tests (future prices / ATR / signals; same-cycle level; due date).
- [x] B-never-later-than-A seeded property test; mixed five-study byte-identity test.
- [x] `resolve_queued` k_act tests (2.0 → arms 2.0; unusable → `activation_unreadable`; identity unchanged).
- [x] `test_shared_market_hours.py`, `test_paper_entry_rules.py`; extend the store, studies, shadow, step,
      extended-quotes and isolation tests.

Docs
- [x] `docs/experiments/s5_exit_rules.md`: the 2026-11-29 operator-decision note (multiple at activation, departing
      from lines 70–73) and the 2026-11-29 readings note (section 11).
- [x] `docs/architecture/data-layer.md`, `execution.md`, `testing.md`.
- [x] `.claude/study_automation_d2_s5_pr1_walkthrough.md`.

Verification
- [ ] Targeted tests: zero failures.
- [ ] `make local-ci ARGS="--profile quick"`: green.
- [ ] Self-review; "Defaults changed: none" in the PR; merged; local main synced.

## 2. PR 2: read, card, switch-on
Branch: `study-automation-d2-s5-pr2` (off origin/main 7c58fbcb: PR 1 #1556 and the wt-23 fix #1555). Walkthrough:
`.claude/study_automation_d2_s5_pr2_walkthrough.md`.

Code
- [x] `execution/rule_study_read.py`: `_build_exit_rules_report` with #1553's `_cut_at_hard_stop` /
      `_hard_stop_disclosure`; verdict order; exploratory fields; `EXIT_RULES_IDENTITY_KEYS`; pending branch.
- [x] `scripts/rule_study_report.py`: dispatch, format (arms by rule, k_act), hard-stop line.
- [x] `execution/rule_study_promotion.py`: `derive_change` → `manual_adoption_only` until PR 3.
- [x] `execution/rule_study_queue.py`: `control_unavailable` for the kind (no `control_differs`).
- [x] `pilots/rule_studies.py`, `pilots/rule_study_lab.py`.
- [x] `webapp/`: `types.ts`, `mock.ts`, `RuleTests.tsx`, `RuleTests.test.tsx` (no fixed 2.5 in any label).
- [x] `execution/rule_studies.py`: `SUPPORTED_KINDS` += kind; `STUDY_QUEUE[2].definition`.

Tests
- [x] New `tests/test_rule_study_read_s5.py` (incl. no early read; hard-stop cut); shown failing on origin/main.
- [x] Update queue (activation at 2.0 → legs at 2.0), promotion, report, pilots, lab, experiments, webapp tests.

Docs
- [x] S5 dated note (collection built, activatable); README index row; RUNBOOK §3.30.
- [x] `docs/architecture/execution.md`, `testing.md`; `.claude/study_automation_d2_s5_pr2_walkthrough.md`.

Verification
- [ ] Targeted tests; `--profile quick`; typecheck; vitest; mock-mode browser check (0 console errors);
      `scripts/rule_study_queue.py --status`. Merged; local main synced.

## 3. PR 3: adoption keys and the live paper exit code
Branch: `s5-exit-rules-adoption-keys` (after PR 1; independent of PR 2's read).

Code
- [ ] `settings.py`: `PAPER_PIPELINE_TRAILING_STOP_ENABLED: bool = False`,
      `PAPER_PIPELINE_TIME_STOP_SESSIONS: int = 0` (>= 0).
- [ ] `shared/env_io.ALLOWED_KEYS`; `settings_keysets.SAFETY_CRITICAL_KEY_REASONS` (→ `DANGEROUS_KEYS`).
- [ ] `execution/rule_study_promotion.py`: `ALLOWED_KEYS` 7 → 9, `_BOOL_KEYS`, `_INT_CAP_KEYS`, `derive_change`
      (B, C), `_exit_rules_baseline_reason`, `control_keys` for every kind; docstring.
- [ ] `execution/rule_studies.py`: S5 `exit_rule_key_on` pause (S5 only; N1 = no).
- [ ] `data/paper_account_store.py`: `paper_position_exit_state` + methods.
- [ ] `execution/trade_context.py`: `stop_trailing` / `time_stop` context builders.
- [ ] `main_orchestrator.py`: trailing and time-stop branches next to the ATR stop, paper path only, writes via
      `asyncio.to_thread` behind `may_persist()`.
- [ ] `webapp/src/api/mock.ts`: Feature Flags fixture and `MOCK_DANGEROUS_KEYS`.

Tests
- [ ] Orchestrator: keys off byte-identical; trailing; time stop; pre-flip positions; unreadable state; synthetic
      cycle; Robinhood / advisory untouched (AST).
- [ ] Store; promotion (allowlist, changes, rollback, baseline, deferral); pause; census / env_io / flags parity /
      dangerous-key tests; `tests/test_agent_docs_sync.py`.

Docs
- [ ] CLAUDE.md + AGENTS.md "seven" → "nine"; RUNBOOK §3.30 (keys, `--rollback`, first-cycle effect); S5 dated
      note; `execution.md`, `data-layer.md`, `testing.md`; `.claude/study_automation_d2_s5_pr3_walkthrough.md`.

Verification
- [ ] Full `make local-ci` (`local_ci.py --profile pr`): green.
- [ ] Typecheck + vitest; keys-off orders pinned against origin/main. "Defaults changed: two new keys, both off"
      in the PR. Merged; local main synced.

## 4. Around activation (no code)
- [ ] Before S5 activates: entries per week and ISO-week clusters from S4's or S6's first sample-size table, for the
      operator's amendment decision (answer 7).
- [ ] At activation: check the record's `controls_in_force` multiple (k_act) and the draft note; add the dated
      "activated" note to the study file.
