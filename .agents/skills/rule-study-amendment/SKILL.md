---
name: rule-study-amendment
description: >-
  Amend a pre-registered paper rule study (S1/S2/S3 in docs/experiments/ and
  execution/rule_studies.py). Use when asked to "add S3 amendment N", move a
  study's start date, change a sleeve/shadow read rule or threshold, fix a
  rule-arm or sleeve bug mid-study, or change when an arm skips/blocks an
  entry. Covers the append-only dated amendment entry, the "what is
  unchanged" statement the pre-registration rules require, the registry test
  pins, why a PR no longer regenerates the settings census/liveness files,
  and the PR evidence (`Defaults changed`, `make local-ci`).
---

<!--
  Ported from this repo's Claude Code sibling skill (`.claude/skills/rule-study-amendment/SKILL.md`)
  to Antigravity's skill format. Frontmatter and body content are carried over verbatim --
  Antigravity's own `google-antigravity-sdk` skill uses
  the same minimal `name` + `description` frontmatter shape Claude's SKILL.md already
  used here, so no restructuring was required for this port beyond this note.
-->

# Amending a pre-registered rule study

Seven S3 amendments have landed (#1355 start moved, #1356 stale-quote per
symbol, #1359 sleeve seeding and voids, #1362 unpriced legs, plus three before
the start). Each repeated the same checklist. The rules live in
`docs/experiments/README.md` ("Rules": register before looking, append-only,
one primary metric). This skill is the mechanical part.

## 1. Decide what the amendment is allowed to touch

Read `docs/experiments/README.md` and the study file's `## Amendments` section
(`docs/experiments/s3_entry_rules.md`, ~line 661) first. Then classify:

- **Before any leg opened / before any sleeve read** (amendments 4, 5, 6, 7 all
  stated this): arms, metric or thresholds may change if the entry says so and
  why. Check that nothing was read: `rule_study_runs` empty for a start move;
  no sleeve return seen for a sleeve-read change.
- **After data exists**: the shadow study, its arms, metric, read point and
  decision rule must be unchanged. Say so explicitly. Stage 2 (paper sleeves,
  `execution/rule_arm_sleeves.py`, `execution/rule_study_read.py`) is a
  backstop outside the pre-registered test and may be amended; the shadow read
  (`execution/rule_shadow.py`) may not, and a bug fix there must leave the
  shadow book byte-identical on the test fixtures (amendment 6 checked this
  against the old functions).
- Anything that changes a threshold needs a measured basis (amendment 6:
  `SLEEVE_CONTRADICT_SE` 1.0 to 0.5 from simulated false-veto and power rates;
  amendment 7 reports 400-trial rates). Put the rates in the study file and in
  the simulation test's docstring.

## 2. Append the amendment to the study file

Edit `docs/experiments/<study>.md`, `## Amendments`. Dated, append-only, never
rewrite an earlier entry (a correction is a new dated note, or a dated
correction inside the old entry as amendment 3 got on 2026-11-24).

Entry shape (copy amendments 5 and 7):

`- **YYYY-MM-DD, amendment N: <one-line what> (operator; <when: before any leg
opened / Stage 2 only, before any sleeve read>).**` then:
1. What was observed (the real incident: NTDOY stale quote at 993 s vs 900 s;
   CBOE/RNR/CVX bought by sleeves C/F/G; one halted loser vetoing ~99%).
2. What now happens, as bullets.
3. What is unchanged (arms, metric, read point, decision rule, shadow read).
4. Measured rates, if a threshold or read rule moved.

Also update the header line `Status: registered ... amended N times` at the top
of the file, and any body section the change contradicts (amendment 6 and 7
edited the sleeve sections near lines ~500-580). Update the Index row in
`docs/experiments/README.md` only if the status/date changed.

## 3. Change the code and pin it

- Registered values live in `execution/rule_studies.py` (`RULE_STUDIES`,
  `RuleStudy`). Comment the change at the field with the amendment number, as
  `start_date` does for amendment 4.
- Read rules: `execution/rule_study_read.py`; report CLI:
  `scripts/rule_study_report.py`; sleeves: `execution/rule_arm_sleeves.py`,
  `execution/rule_arm_voids.py`; entry-arm gating:
  `execution/entry_rule_arms.py` (`cycle_block_reason`); live reason
  recording: `main_orchestrator._gate_reason_from_result`.
- Add a registry pin test like `tests/test_rule_studies.py::
  test_s3_starts_2026_11_24_per_amendment_4` for any registered value you move.
- Add tests next to the code: `tests/test_rule_study_report.py`,
  `tests/test_rule_arm_sleeves.py`, `tests/test_entry_rule_arms.py`,
  `tests/test_entry_decision_orchestrator_hooks.py`.
- Walkthrough: append a note to `.claude/s3_entry_rule_arms_walkthrough.md`
  or create `.claude/s3_amendmentN_<slug>_walkthrough.md` (the repo rule in
  CLAUDE.md "PR artifacts & unique naming": never a bare `walkthrough.md`).
- If the architecture docs describe the rule, update
  `docs/architecture/execution.md` (and `docs/architecture/testing.md` for new
  test classes).

## 4. Leave the generated settings artifacts alone

Any edit to `execution/rule_studies.py` shifts the line numbers recorded in the
settings census and liveness files (#1355 and #1362 both changed them). Since
2026-11-25 a PR does **not** regenerate them: every PR that did conflicted with
every other open PR. The nightly job (`scripts/regenerate_settings_artifacts.py`,
RUNBOOK §5.1b) refreshes them on main, and their freshness tests
(`TestCommittedArtifactIsFresh` in `tests/test_measure_settings_census.py` and
`tests/test_settings_liveness.py`) skip unless
`STOCKPY_CHECK_GENERATED_ARTIFACTS=1`. Don't commit
`docs/settings_field_census.{json,md}` or `docs/settings_liveness.json` in the
amendment PR.

## 5. Verify and write the PR

```
.venv/bin/python -m pytest tests/test_rule_studies.py tests/test_rule_study_report.py tests/test_rule_arm_sleeves.py tests/test_entry_rule_arms.py -q -p no:cacheprovider
make local-ci
```

Paste the `make local-ci` summary table into the PR (CLAUDE.md: GitHub Actions
is retired). Every amendment PR body carries: What/Summary, "Paper only" (or
what it touches), **Defaults changed:** line (usually "none"), Tests,
Verification table.

## Gotchas

- **Fixtures calibrated to the old calendar.** Amendment 4 moving the start
  broke synthetic books built on 11-25. `tests/test_rule_study_report.py`
  now pins its copy with `replace(get_study("s3_entry_rules"),
  start_date=date(2026, 11, 25))`; a start change should not touch it, but
  `tests/test_rule_arm_sleeves.py` has a before-start case on a fixed date
  (Monday 11-23) that moves with the start.
- **A registered baseline must match the deployed live settings**, not the
  shipped defaults. #1351: S3 registered `MACRO_REGIME_GATE_ENABLED=True`, the
  operator runs it False, so every cycle logged
  `entry_control_changed:... != registered` and the study paused before
  opening a leg. Check `.env`-level deployment values before registering a
  baseline; `test_s3_shipped_defaults_pause_the_study` pins this.
- **Cycle-wide vs per-symbol blocks.** Amendment 5: a `rejected:<status>` blocks
  the whole cycle (withholds every arm-only entry). One symbol's problem must
  be recorded with its own reason, otherwise one OTC ADR stops the study.
  Keep the "two or more distinct symbols still reads as an outage" rule.
- **"Hidden evidence leans toward the control."** Dropped or unpriced legs
  must never silently convert into a veto or into a pass: the guard may only
  turn False into None ("re-read later"). Unknown notional counts as over the
  10% limit.
- **Measure before and after.** State before/after contradiction rates for
  zero edge, true edge and an overstating shadow (amendment 7's table). A fix
  that only reports "tests pass" is not enough for a read-rule change.
- **Outcome-blind lists** (`rule_arm_voids.py`) must be written before the
  entries' P&L is known and bound by an exact cutoff timestamp, so a same-day
  re-buy is a normal leg.
- Do not run S3 tooling against the live paper account from here; amendments
  are code and docs only. Never touch real-money, Robinhood queue or `.env`.
