# Batch review 16 follow-ups: implementation plan

Operator-approved 2026-12-02. Branch `batch-review-16-followups`. Tier: runtime (lab builder, scheduler, registry
merge), so the quick local-ci tier plus targeted tests.

## br011 registry tombstone (`ml/registry_io.py::load_registry`)
A repo-owned field (`notes`, `owner`, `materiality_tier`, `role`) the repo sets to `null` is removed from the merged
entry; a missing key keeps today's behavior; non-repo-owned nulls are untouched. `update_model_metrics` and
`_dump_registry` write the merged entry back, so the key simply disappears from the file (no crash, no resurrection).

## br016 stale-bar streak alert (`scripts/lab_sleeve_build.py::load_family`)
The hold is unchanged. State design: no existing append-only record carries the stale-hold reason, so a small JSON
file `lab_sleeves/stale_holds/<family>.json` ({count, first_end, last_end, pushed, stale}) is replaced atomically.
One count per pinned session (`last_end`), reset (file removed) when the family passes the stale check, nothing read
for writing on a dry run. The third consecutive held pass emits one `error` event (the scheduler pushes kind `error`
at high priority), once per streak (`pushed` latch).

## br018 L4 without L9 (`scripts/lab_scheduler.py::finish_group`)
Verified first: `scripts/lab_guards.py::guard_report` takes the `l4_random_rules_guard` branch for L4 and never calls
`read_lottery_window`. So L4 skips `freeze_window`; the frozen-read readability check and the dry-run stop stay.

## br002 comment only
Comments in `engine/advisory.py` and `pipeline/production_steps.py`.

## Documentation step
`docs/architecture/ml-and-reports.md` (registry editing rule), `docs/architecture/execution.md` (lab section),
`docs/architecture/testing.md` (new tests), `docs/experiments/lab_README.md` and `docs/experiments/l4_etf_trend.md`
(new dated 2026-12-02 notes, append-only). Not edited on purpose: `docs/known_issues/batch_review_16_fixes_2026_12.md`
and its README row (another open PR); replacement rows are in the walkthrough.
CLAUDE.md is unchanged (no rule, command or top-level fact changed).
