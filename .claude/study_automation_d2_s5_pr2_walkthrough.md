# Study automation D2 / S5 PR 2: read, card, switch-on (walkthrough)

Plan: `.claude/study_automation_d2_s5_implementation_plan.md` (revised to the operator's answers of 2026-11-29,
sections 13 and 14.1), sections 4, 6, 7, 8 "PR 2", 11. Tracker: `.claude/study_automation_d2_s5_task.md`.
Registration: `docs/experiments/s5_exit_rules.md`. Templates: S4 PR 2 (#1545), S6 PR 2 (#1548).

Branch `study-automation-d2-s5-pr2`, off origin/main 7c58fbcb (PR 1 #1556 and the study-detail fix #1555, the
"wt-23" fix the plan's section 7 waits for, are both in it).

**Defaults changed:** none. No new setting. **Behavior change:** S5 is activatable: the daily queue pass
activates it (through the already-on `RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED`) after S4 and S6, once S2 has
settled and a slot frees, at the ATR multiple then in force. Collection is shadow-only: no orders, no capital,
nothing counted toward the freeze or Kelly. Its ADOPT writes nothing until PR 3's keys exist. Live queue status
today: `s5_exit_rules: queued (queued_behind:s4_extended_hours_entries)`.

## What was built

| File | Change |
|---|---|
| `execution/rule_studies.py` | `KIND_EXIT_RULES` in `SUPPORTED_KINDS`; `STUDY_QUEUE[2].definition` = PR 1's `s5_definition()` (pinned equal by a test); `S5_TIME_STOP_SESSIONS = 20` (the registered constant, used by C's profile and C's label); display-only `arm_labels` "fixed ATR stop" / "fixed ATR stop + trailing stop" / "fixed ATR stop + 20-session time stop" (no multiple in any label). Docstrings. |
| `execution/rule_study_read.py` | `_build_exit_rules_report` (dispatched from `build_report`), `EXIT_RULES_PROGRESS_KEYS`, `EXIT_RULES_IDENTITY_KEYS`, `activation_multiple` (k_act from `activation_controls`), `_exit_rules_exploratory`, `_exit_rules_pending_reason`, the identity keys in `freeze_identity` / `_frozen_is_stale` for this kind only, and `_null_top_exploratory` (the S5 exploratory block is hidden with the results wherever they are). `freeze_or_load_read` treats the kind like S3/S4/S6: a pending read shows no result. |
| `scripts/rule_study_report.py` | `_format_exit_rules_report` (k_act, each arm's rule, progress; at the read the per-arm lines and the exploratory lines), the docstring paragraph, re-exports. `main()` needs nothing new: the kind loads only the legs and the real closes. |
| `execution/rule_study_queue.py` | `plan(settings_obj=)` and `_control_unavailable`: for this kind only, `control_unavailable:PAPER_PIPELINE_ATR_STOP_MULTIPLE=<live>` while the live multiple is unusable (`rule_studies.live_deferral_multiple` is None). `activate_due` passes its `settings_obj`, so the hold and the record read one view. |
| `execution/rule_study_promotion.py` | `derive_change` returns `manual_adoption_only` for the kind (S4's `S_MANUAL`, nothing written, no audit row). `control_keys` unchanged (PR 3). |
| `pilots/rule_studies.py` | `_is_exit_rules`; the progress block is S2's exit block plus `hard_stop` and `activation_multiple`; `preregistered` adds `exit_profiles`, `multiple_at_activation`, `activation_multiple` (arms are the resolved k_act); the frozen file is checked against `EXIT_RULES_IDENTITY_KEYS`. `sample_eta` takes S2's path (it counts entries). |
| `pilots/rule_study_lab.py` | `exit_rules` in `_LABELLED_KINDS` but not in the new `_NO_MULTIPLE_KINDS` (k_act is real for every arm); `differs_by` from the labels; a queued S5 has `atr_stop_multiple: null` and `multiple_note` "the live PAPER_PIPELINE_ATR_STOP_MULTIPLE at activation (now X)"; before the read an entry row withholds `counts` and `per_arm` (`_EXIT_RULES_WITHHELD`) with its own `withheld_reason`. |
| `webapp/src/` | `types.ts` (`RuleStudyExitProfile`, `exit_profiles` / `multiple_at_activation` / `activation_multiple`, `multiple_note`, `exit_profile`); `ruleStudyRules.ts::exitRuleText`; `RuleTests.tsx` (kind label, checklist and arm table by rule "at k× ATR", ArmsTab "Exit rule" + "ATR stop multiple", PreregTab exit-rules row and k_act, ResultsTab renders `FrozenResults` for the kind, live-settings line); `RuleStudiesPanel.tsx::FrozenResults` names an S5 arm by its rule; `RuleStudyQueuePanel.tsx` labels `control_unavailable`; `mock.ts` (`s5Study`, the active S5 and S6 details, `lab_s5_active`, the `control_unavailable` queue, every S5 queue row honest now that it is built, the queued S5 detail with arms, and the old "no definition" fixture kept as `MOCK_RULE_STUDY_DETAIL_NO_DEFINITION`). Mock scenario: `localStorage.setItem("stockpy.mock.rule_studies_s5_active", "1")`. |

## Readings and decisions taken while building (stated so they can be checked)

1. **The detail page withholds S5's per-entry leg counts before the read.** The plan's section 7 says "the
   Entries tab keeps the existing no-peek rule" (which shows `arms_with_leg` and `counts`). The caller asked
   that the rule be made correct for this kind, and it is not correct as it stands: B's trailing stop and C's
   time stop can only close a leg at or before A's exit (PR 1's property test), so an entry showing 1 or 2
   closed legs and the rest open names a divergent pair, and which way it diverged, before the read. The
   registration (line 133) shows only per-arm aggregates and divergent totals before the read. So `counts` and
   `per_arm` are withheld; `arms_with_leg` stays (all three legs open in one insert, so it says nothing
   arm-specific). This is the one place this PR departs from the plan's text; it narrows what is shown.
2. **Progress keys.** The plan lists "entries, legs per arm, divergent count per arm, shadow agreement; plus
   weeks elapsed, `read_point`, `read_point_reason`, `hard_stop`, S2's guard disclosure and k_act". The block
   also carries `row_lost_share`, as S2's does: it is the per-arm lost count over the per-arm total, both
   already shown. The allowlist test pins the exact set.
3. **`cohort_entries`** is in every S5 report at the read point (S2 adds it only past the hard stop), so the
   API path can tell an all-UNDERPOWERED read (final) from a pending one.
4. **API-path pending rule.** With the agreement unavailable, an S5 read is final only if every treatment arm
   is already UNDERPOWERED from the counts (the cohort short of 120, or every arm short of 25); one powered arm
   with no agreement pends the whole read (its verdict is unavailable), as the computed path does.
5. **The exploratory block is top-level** (`rep["exploratory"]`), not inside `results`, because it holds
   per-arm rows for the control too and every consumer iterates `results` as treatment arms. It is nulled
   with the results whenever they are (pending, data unavailable, unreadable or stale-unretirable frozen file,
   a failed write).
6. **The marks consistency check** compares only non-divergent pairs (same exit as A): a pair whose treatment
   leg closed earlier legitimately stops raising its mark, so only pairs that exit the same way must carry the
   same mark. It counts `compared`, `differ` and `unknown` (a NULL mark).
7. **`control_unavailable` format**: `control_unavailable:PAPER_PIPELINE_ATR_STOP_MULTIPLE=<live repr>`, with
   no space after the colon (the plan writes one), to match `queued_behind:` / `waiting_for:`. It is evaluated
   only for the queue head's own reasons (not while `queued_behind`), as `waits_for` is.
8. **`activation_multiple`** is read from `activation_controls` (the record), not from `arms`, so a frozen
   read forged to the new arms is still stale on k_act (tested).
9. **The registry tests that used S5 as "the study with no definition"** (orphan record, no file read) now
   build that case with `queue_with(..., S5: None)`; the no-definition webapp fixture is kept under a new name.

## Interactions checked

- S2, S3, S4, S6: their reports, identities and cards are unchanged (every new branch is guarded by the kind;
  the S2 hard-stop and S4/S6 read suites pass unchanged; `freeze_identity` adds the S5 keys for S5 only, pinned).
- The shadow runner already handled the kind (PR 1); with the kind supported nothing else changes there. A
  registry without the kind still skips S5 (kept as a test).
- `rule_arm_sleeves` (entry studies only), Experiments (three shadow-arm rows with counts only, tested) and
  the promotion's `run_all` (now runs S5: `manual_adoption`) need no other change.
- No-peek: the card, the CLI before the read point, the detail and the webapp show no d, bound, verdict, close
  reason, time-stop count, mark or wait; tested in Python and vitest.
- PR 3 (`/home/user/wt-s5pr3`) is untouched territory: no edit to `settings.py`, `shared/env_io.py`,
  `rule_study_promotion.ALLOWED_KEYS`, `main_orchestrator.py`, `data/paper_account_store.py` or
  `settings_keysets.py`. Expected overlap with PR 3: `derive_change`'s new exit-rules branch (PR 3 replaces it)
  and the docstrings of `execution/rule_studies.py` / `rule_study_promotion.py`.

## Verification

Results are in the hand-off report (targeted tests, the origin/main failure check, the quick local CI profile,
the ruff gate, vitest, typecheck and the Playwright browser check).
