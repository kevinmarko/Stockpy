# Rule-study auto-adoption applied an arm when the paper sleeve could not decide (2026-11)

**Status: Fixed (2026-11-25), operator-directed (improvement wave, backlog F2 / execution sweep P8).**
Paper only: the writer can only touch its `PAPER_PIPELINE_*` keys (six when this was written; seven since 2026-11-29, when S6 added
`PAPER_PIPELINE_FLAT_PROBE_SIZING`, kevinmarko/Stockpy#1548). Branch
`rule-study-adoption-and-stop-guard`.

## What happened

`execution/rule_study_promotion.py` is the one automated writer of the runtime-flags store. For an
entry study (S3) it adopts the frozen shadow read's ADOPT arm only after the frozen paper-sleeve read
for that arm is checked (`_sleeve_state`). The sleeve read gives `sleeve_contradicts`:

- `True`: the real paper sleeve went the other way. Adoption was refused (veto).
- `False`: the sleeve agrees. Adoption went ahead.
- `None`: the sleeve **could not decide** (capacity-bound, runner coverage short, fewer than 4
  divergent weeks, degenerate SE, lost evidence, shadow mean D unmeasured or zero...).

`_sleeve_state` treated `None` like `False`: state `ok`, and the arm was written with a
`sleeve: not checked — <reason>` note in the audit row and the alert. Any other non-bool value fell
through to the same branch. It also trusted the file's own `not_run_sizing_only` marker without
checking the registry.

## Why it matters

A backstop that cannot be evaluated was counted as passed. That is fail-open for an automated store
writer (CONSTRAINT #6). It was documented as a design choice (the sleeve is a backstop, not a second
test), but the operator directed that paper be "perfected and trustworthy", and making the writer more
conservative is in scope without a further sign-off. Many of the `None` causes (capacity-bound,
coverage gaps, too few divergent weeks) are exactly the conditions under which the sleeve check is
least informative, so the old behaviour adopted on the weakest evidence.

## Fix

- `_sleeve_state` now has four states. `sleeve_contradicts is False` is `ok` ("sleeve: agreed").
  `True` is `veto`. A sizing-only arm (D, E) is `ok` ("no sleeve (sizing-only arm)") **only when
  `execution.rule_arm_sleeves.sizing_only_arms(study)` confirms it**. Everything else is `undecided`:
  `None`, a non-bool value, a sizing-only claim the registry does not confirm, or a registry check that
  raised.
- `undecided` → `refused`, reason `sleeve_undecided: <detail>; decide by hand`. It goes through
  `_record_open`, so the reason is stored in the `rule_study_promotions` row (one alert per distinct
  reason) and logged at WARNING. A frozen sleeve read never changes, so the refusal stands until the
  read expires (`PROMOTION_MAX_READ_AGE_SESSIONS`, a terminal `expired` row) or the operator applies or
  rejects the arm by hand.
- The interrupted-apply recovery path is unchanged: a write there may already have landed, and
  recovery only finishes the audit.

**Paper behaviour changed:** auto-adoption no longer proceeds when the sleeve state can't be
determined. Expect more S3 promotions to need a hand decision. Exit studies (S2) have no sleeve check
and are unaffected.

## Tests

`tests/test_rule_study_promotion.py::TestSleeveUndecidedFailsClosed` (None with and without a reason,
a non-bool, an unconfirmed sizing-only claim, a dry run, a failing registry check) and
`TestSleeve::test_none_blocks`. All failed before the fix (the arm was applied). The old
`test_none_and_false_do_not_veto[None]` and the two "not checked" cases in
`TestAlertContents` pinned the fail-open behaviour and were replaced.

## Docs

`docs/RUNBOOK.md` §3.21 (`refused: sleeve_undecided`), `docs/experiments/s3_entry_rules.md` (dated
amendment to "Stage 3 vetoes on `sleeve_contradicts` True"), `docs/architecture/execution.md`.
