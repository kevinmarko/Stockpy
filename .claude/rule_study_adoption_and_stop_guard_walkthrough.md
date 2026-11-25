# rule-study-adoption-and-stop-guard: walkthrough

Two backlog items from `.claude/improvement_backlog_2026_11.md`, both from the execution sweep
(`.claude/bug_sweep_execution_2026_11_findings.md`). Plan:
`.claude/rule_study_adoption_and_stop_guard_implementation_plan.md`.

## F2 (P8): an undecided sleeve read now blocks auto-adoption

**Before.** `_sleeve_state` returned `ok` for `sleeve_contradicts is None` (and for any non-bool), so
an S3 ADOPT arm was written to the runtime-flags store with a "sleeve: not checked — <reason>" note.
It also trusted a file's `not_run_sizing_only` marker on its own say-so.

**After.** Four states. `False` → ok ("sleeve: agreed"); `True` → veto; a registry-confirmed
sizing-only arm → ok ("no sleeve"); everything else → `undecided`, which `_decide_inner` turns into
`refused: sleeve_undecided: <detail>; decide by hand` with `alert=True`. It is recorded by
`_record_open` (audit row, one alert per distinct reason) and logged at WARNING. Recovery of an
interrupted apply is untouched.

**Why "refuse" and not "wait".** A frozen sleeve read is write-once. Waiting would re-alert every five
runs for a state that can never change. A refusal states the reason once and lets the 30-session expiry
settle it if nobody decides.

**Paper behaviour changed:** auto-adoption no longer proceeds when the sleeve state can't be
determined.

## F3 (P7): guard-blocked ATR stops are recorded and disclosed

**Before.** `evaluate_atr_stop`'s `STOP_MIN_PRICE_RATIO` (0.5) guard held a long down >50%, and the
shadow ledger kept the leg open with no trace.

**After.** The guard and every exit are unchanged. When the low side of the guard blocks a stop that
the arm's multiple would otherwise have fired, the leg records `guard_blocked_cycles`,
`guard_min_price_ratio` and `guard_first_blocked_at` (new nullable columns, migrated idempotently).
The S2 report adds `guard_blocked_per_arm` (`legs`, `cohort`, `cohort_pairs`), printed by the CLI and
passed through the Pilot progress block.

**Does it change the registered metric?** No. Blocked legs stay in their pairs with their real later
outcome (as the live position is held), so d is unchanged. A test builds the same cohort with and
without blocks and checks that mean d, the lower bound and the verdict are identical. No operator item
was needed. `docs/experiments/s2_atr_stop.md` has a "Guard-blocked stops" section and an amendment line.

## Verification

- 28 new or replaced regression tests. All failed on `origin/main` (run in a detached worktree with
  the branch's tests) and pass on the branch.
- Targeted suites and `local_ci.py --profile quick`: results in the PR body.

## Left alone (disclosed)

- `validation/paper_rules_replay.py` applies the same guard and does not record blocks (a backtest,
  not S2's evidence source).
- The webapp Rule Tests screen does not display `guard_blocked_per_arm` yet.
