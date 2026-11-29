# Study automation D2 / S6 PR 2: read, adoption key, switch-on (walkthrough)

Plan: `.claude/study_automation_d2_s6_implementation_plan.md` (APPROVED 2026-11-28), sections 3, 4, 5 "PR 2",
6 and "Operator answers". PR 1 (collection, `.claude/study_automation_d2_s6_pr1_walkthrough.md`) is merged.
Modelled on S4 PR 2 (`.claude/study_automation_d2_s4_pr2_walkthrough.md`).

**Defaults changed:** one new setting, `PAPER_PIPELINE_FLAT_PROBE_SIZING` = False (the control: today's
sizing). Paper orders are unchanged by default (pinned byte-identical). **Behaviour that changes on
`git pull`:** S6 is now activatable. With `RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED` on (the default), the
daily queue pass activates it behind S4 (strict order) when a slot frees. It writes nothing outward:
shadow legs and sizing rows only. An S6 ADOPT, once frozen, is applied by the rule-study promotion as
`PAPER_PIPELINE_FLAT_PROBE_SIZING=True` (paper only, audit row, alert, `--rollback`).

## What was built

| File | Change |
|---|---|
| `execution/rule_studies.py` | `KIND_SIZING` in `SUPPORTED_KINDS`; `STUDY_QUEUE[1].definition` is the registered S6 (the plan's table, as in `tests/test_rule_shadow_s6_sizing.py::s6_definition`, which a test now pins equal). Validates at import. S5 stays `collection_not_built`. |
| `execution/rule_study_read.py` | The "Sizing studies" section: `sizing_entries`, `_sizing_weight_totals`, `_sizing_exploratory`, `_build_sizing_report`, `_load_sizing`, `_sizing_pending_reason`; constants `VERDICT_NOT_COMPARABLE`, `SIZING_DIVERGENT_TOL`, `SIZING_PROGRESS_KEYS`, `SIZING_IDENTITY_KEYS`; `_deferral_mark` generalised to `_mark_leg` (alias kept); `build_report` dispatch (kwargs `sizing`, `sizing_error`); `read_pending_reason` sizing branch; `freeze_identity` / `_frozen_is_stale` sizing identity; `freeze_or_load_read` hides a pending sizing read. |
| `scripts/rule_study_report.py` | Re-exports; wrapper kwargs; `main` loads the sizing rows (strict; failure = DATA UNAVAILABLE, exit 2), the decision log (coverage; failure = DATA UNAVAILABLE, as S4) and, only at the read point, the stored closes; `_format_sizing_report`; docstring section. |
| `pilots/rule_studies.py` | Sizing card: `_load_sizing` (unreadable -> `data_unavailable`), sizing `preregistered`, progress block with only `entries`, `legs_per_arm`, `divergent_pairs_in_cohort`, `weeks_elapsed`, `read_point` (+ `read_point_reason`, `hard_stop`, as S4's card), frozen-file sizing identity check. |
| `settings.py`, `shared/env_io.py`, `settings_keysets.py` | `PAPER_PIPELINE_FLAT_PROBE_SIZING: bool = False` (description: paper only, never the advisory path or the Robinhood queue); in `env_io.ALLOWED_KEYS`; in `SAFETY_CRITICAL_KEY_REASONS` (-> `DANGEROUS_KEYS`), matching the six other promotion keys and the probe weight. The auto-adopt flag's reason text names it. |
| `main_orchestrator.py` | The flat-sizing branch in `_execute_broker_orders` (below); `_would_be_weight` gains `flat_base`; one `_sizing_src` per BUY replaces the five repeated sizing-source expressions. |
| `execution/rule_study_promotion.py` | `FLAT_PROBE_SIZING_KEY` in `ALLOWED_KEYS` and `_BOOL_KEYS`; `derive_change(S6, "B") = Change(key, True, False)`; `_baseline_reason` -> `_sizing_baseline_reason` (probe weight and floor flag vs `activation_controls`); every entry study's `control_keys` gains the key; docstring six -> seven. |
| `webapp/` | `types.ts` (`reference_equity`, `max_weight_ratio`, verdict `NOT_COMPARABLE`, kind doc), `RuleTests.tsx` (kind label, "Divergent entries" meter and column, arm rule labels, lost share "at read point", agreement "measured at the read point", live-settings note for the probe weight), `mock.ts` (`s6Study`, `MOCK_RULE_STUDIES.lab_s6_active`, queue rows: S6 no longer `collection_not_built`; the Feature Flags fixture and `MOCK_DANGEROUS_KEYS` gain the key), `RuleTests.test.tsx`. |
| Docs | S6 dated note; experiments README row and method bullet; RUNBOOK §3.29; `execution.md`, `testing.md`; CLAUDE.md / AGENTS.md "six" -> "seven". |

## Flat probe sizing (paper path)

`flat_on = settings.PAPER_PIPELINE_FLAT_PROBE_SIZING is True`. `flat_base` = the probe setting when the
probe can run this cycle (setting > 0, closed-trade count known, equity > 0), else 0. The probe's gross
budget is computed for flat sizing too, also when the probe proper is off (past the cold start with the
floor off, or the floor withheld). In the loop, before the probe branch: a BUY not held whose Kelly > 0
or (Kelly <= 0 and the probe is on) is sized at `_probe_weight_for_row(row, flat_base)` within the
budget; otherwise Kelly is set to 0 (never a Kelly fallback) and the decision row says
`flat_probe_<why>` (`flat_probe_unavailable`, `flat_probe_gross_cap`, `flat_probe_regime_multiplier_not_positive`, ...).
NaN Kelly, non-BUY and held rows are untouched (live never sizes them). `sizing_source = "flat_probe"`
on the decision row, the entry snapshot and `buy_sizing`; `target_qty` = qty.

## Deviations from the plan, and why

1. **Read point vs. marks** (as S4 PR 2): `read_point` is the 100th entry or the hard stop; a missing or
   too-early mark makes a powered read **pend** (`marks_pending`, nothing shown, nothing frozen). Same
   effect as the plan's condition, and the API path (no closes) can still report the read point.
2. **The plan's "≥ 25 divergent" is not part of `read_point`**: with operator answer 3 a complete cohort
   short of 25 divergent is itself the (UNDERPOWERED) read, so the read point is the complete cohort
   either way; `read_point_reason` says which.
3. **Weights-only verdicts read no return.** SHADOW_INVALID, UNDERPOWERED and NOT_COMPARABLE are decided
   before any mark is taken, so they freeze without stored closes and their results carry no d (`pairs`,
   `mean_d` None). ADOPT / KEEP need every mark.
4. **Unreadable weights**: a non-positive `w_a` or a negative `w_b` (never written by the collection) is
   unreadable: the entry stays in the cohort, its pair drops (`weight_unreadable`) and it is left out of
   the guard's sums (`weights.unreadable` counts it). A weight is never guessed.
5. **Floor flag at activation is required** for the adoption baseline: the queue records it (S6's
   `record_settings`); a record without it refuses `baseline_changed` (fail closed).
6. **`DANGEROUS_KEYS`**: the key is a member, matching every other promotion key and the probe weight
   (`settings_keysets` rule; `test_paper_pipeline_probe_weight_needs_typed_confirmation`). The
   registration's Adoption paragraph says an adoption never changes a `DANGEROUS_KEYS` key; that
   conflict is recorded as an open point for the operator in the S6 dated note (a one-line change if
   the literal reading is wanted; it changes only the editor's confirmation prompt).
7. **Decision-log read failure is DATA UNAVAILABLE** (as S4): it only feeds the coverage line, but a
   transient failure must not freeze an "unavailable" line into the one read.
8. **The pre-read weights-only replay** (the plan's "Optional") was not built.
9. **Webapp**: the mock's Feature Flags fixture and `MOCK_DANGEROUS_KEYS` gained the key
   (`tests/test_feature_flags_registry.py::test_mock_ts_feature_flags_parity` requires it).

## Not done (out of scope)

- `pilots/rule_study_lab.py::compute_study_detail` still looks up only `RULE_STUDIES` (S4 PR 2's known
  follow-up): an activated S6's Arms / Entries tabs show the generic error state; the Overview works.
- The stale `settings.py` description of `PAPER_PIPELINE_SKIP_REGIME_GATES` (plan section 6).

## Verification

Results are in the hand-off report (targeted tests, the origin/main failure check for the new read
tests, the default-off orders against origin/main's orchestrator, `local_ci.py --profile quick`, the full
offline suite, typecheck + vitest, a mock-mode Playwright check of the active S6 card with 0 console
errors, and `scripts/rule_study_queue.py --status`).
