# Batch review #12 fixes: walkthrough

Branch `batch-review-12-fixes`, off `origin/main` 60a1c46d (#1559, D2 S5 PR 3). Every finding was
verified by a reviewer and by the lead. For each code fix, a regression test was written first and
shown to FAIL on the old code, then the fix, then the test shown to pass.

## Findings and fixes

### F1 (important, live no-peek leak): S2's detail page showed per-entry counts before the read

`pilots/rule_study_lab.py::_withheld_fields` returned `["per_arm"]` for kind `exit` (S2), so `counts`
stayed visible. S2's arms (A 2.5×, B 2.0×, C 3.5× ATR) are nested stops off the same entry price, ATR,
guard and row, and a SELL signal closes all three in one cycle, so `{closed: 1, open: 2}` can only mean
B stopped out. That is an arm outcome before the read, which S2's registration forbids.

- Fix: `_EXIT_WITHHELD = ("counts", "per_arm")` for kind `exit`, with its own `_withheld_reason`
  (S5-style wording). S3 (`entry`) and S6 (`sizing`) are unchanged; after the freeze nothing is
  withheld (counts and per-arm status shown).
- Webapp: `webapp/src/api/mock.ts` S2 detail now matches the API (`withheld_fields: ["counts",
  "per_arm"]`, `counts: null`, S2's reason). `EntriesTab` already drops withheld columns.
- Docs: `api/pilots_api.py` detail docstring, `docs/architecture/observability-and-apis.md`,
  `docs/architecture/testing.md`, and a dated correction note under the "Before the read" table in
  `.claude/rule_study_detail_queued_studies_walkthrough.md` (the table itself is left as written).

### F2 (important, behind S5's keys, which are off by default): exit-state seeds stamped `now`

`_plan_exit_rule_stops` seeds never passed `high_water_at`, so `_seed_exit_state` stamped `now`.
`_adjust_exit_state_for_split` divides only marks with `high_water_at < ex`. A pre-ex position first
seeded after the ex-date start but before the split was applied (FMP late) kept mark 100 while
`avg_entry_price` went to 25 after a 4:1 split, and the next cycle closed it on a false `stop_trailing`.

- Fix: the planner passes `"high_water_at": entry_ts` (`main_orchestrator.py`), and
  `_seed_exit_state` defaults `high_water_at` to the row's `entry_ts`, not `now`
  (`data/paper_account_store.py`). The seed value is the entry price as of entry.
- Double division: a seed written after the split is applied is seeded at the new-basis avg; the
  `paper_corporate_actions` event row stops the same split being applied again (tested).

### F3 (minor): split adjustment moved marks for positions the split did not adjust

`apply_split` called `_adjust_exit_state_for_split` unconditionally. A spin-off (e.g. CTVA 1333:200)
skipped the position (`not_a_split:spin-off`) but still divided the mark by 6.665. A strategy whose
position was skipped (FILLED orders after the ex-date that cannot be replayed) also had its mark moved.

- Fix: skipped entirely when `not_a_split`; otherwise the UPDATE takes a `strategy_id IN (...)` filter
  of the strategies in `out["applied"]` (empty list → no update).

### F3b (pre-existing, same code): `_adjust_shadow_legs_for_split` ran on not-a-split events

It divided open rule-shadow legs' `source_entry_price` / `entry_atr` / `last_price` / `high_water_price`
(and multiplied `qty`) on spin-offs too, corrupting S2/S3/S5 shadow legs.

- Fix: skipped when `not_a_split` (the same condition the position path uses; `shadow_legs` = 0).
  Real-split behavior is unchanged (tested).

### F4 (nit): the trailing ADOPT alert could be wrong

`execution/rule_study_promotion.py::_first_cycle_note` said no position closes on the trailing stop
alone because marks start at entry. Exit-state rows survive from a period when the time-stop key was
on (the mark is raised while either key is on), so that is not always true.

- Fix: `_first_cycle_trailing_note` reads main_pipeline's exit-state rows read-only. Any row whose
  stored mark is above its position's entry is named (up to 25) with the explanation that its first
  trailing level is that stored mark minus the multiple × ATR. Otherwise the old sentence. An
  unreadable ledger says so (check by hand); it never raises.

### F5 (docs/wording): stale "report-only" for S5 after #1559

- `execution/rule_study_read.py`: S5's `adoption_note` names the keys from the registered exit
  profiles ("arm B writes PAPER_PIPELINE_TRAILING_STOP_ENABLED=True; arm C writes
  PAPER_PIPELINE_TIME_STOP_SESSIONS=20; paper only ... via rule_study_promotion, with an audit row and
  --rollback"), built inline (a new module-level helper would break the re-export AST guard in
  `tests/test_rule_study_read_module.py`). Module docstring and the "Exit-rules studies" comment updated.
  No S5 frozen read exists yet (S5 is queued), so no frozen file carries the old note.
- `scripts/rule_study_report.py` docstring (the S5 paragraph).
- `webapp/src/screens/RuleTests.tsx` S5 kind label: "(report-only)" dropped (S4's stays).
- `docs/experiments/README.md` (the S5 bullet and the S5 table row).
- `docs/experiments/s5_exit_rules.md`: a dated note on the stale bullet; registered text not rewritten.
- `execution/rule_studies.py:27-31`: not changed. That paragraph is S4's; the S5 paragraph below it
  already says S5's ADOPT writes one paper-only key.
- `docs/known_issues/paper_corporate_actions_2026_11.md`: a 2026-11-29 follow-up for F2/F3/F3b.

## Tests

- `tests/test_pilots_rule_study_lab.py::test_no_peeking_before_frozen`: now asserts `counts` null,
  `withheld_fields == ["counts", "per_arm"]` and S2's reason (failed on old code);
  `test_frozen_shows_per_arm_status` also asserts the counts are back after the freeze.
- `tests/test_paper_position_exit_state.py` (6 new; 5 failed on old code, the "not divided twice" one
  is a regression guard passing on both):
  `test_a_seed_written_after_the_ex_date_before_the_split_moves_with_the_split` (the reviewer's repro,
  through the real planner), `test_a_seed_with_no_high_water_at_defaults_to_its_entry_time_not_now`,
  `test_a_seed_written_after_the_split_is_applied_is_not_divided_twice`,
  `test_a_spin_off_moves_neither_the_position_nor_its_mark`,
  `test_only_the_strategies_the_split_applied_to_get_their_marks_moved`,
  `test_a_spin_off_leaves_open_shadow_legs_alone` (also pins a real split still moving the leg).
  `test_seed_is_insert_or_ignore_and_skips_unusable_rows` now pins the new default (`ENTRY`, not `NOW`).
- `tests/test_rule_study_promotion.py`: 3 new (stored mark above entry named / no raised mark keeps
  the sentence / unreadable exit state says so; 2 failed on old code).
  `test_the_trailing_alert_says_no_position_closes_on_its_first_cycle` now creates the paper ledger
  first (a read-only store cannot open a DB file that does not exist; the note then says "could not
  be read", fail closed).
- `tests/test_rule_study_read_s5.py`, `tests/test_rule_study_report.py`
  (`test_main_s5_freezes_the_read_once_and_names_the_adoption_key`): the note names the keys, no
  "report-only".
- `webapp/src/screens/RuleTests.test.tsx`: S2 pre-read entries tab has no Open/Closed/Lost columns and
  shows S2's notice; post-read shows per-arm columns; S5 pane is not "report-only".

## Verification

All run in this worktree on 2026-11-29 and shown green:

1. Every `tests/*.py` that names a changed module (`rule_study_lab`, `paper_account_store`,
   `main_orchestrator`, `rule_study_promotion`, `rule_study_read`, `rule_study_report`, `pilots_api`):
   268 files, `pytest -n 4 -m "not network"`: **9351 passed, 7 skipped, 0 failed** (436 s). The
   first run of it found two failures this change caused (the re-export AST guard and the CLI's
   "report-only" check), fixed before the re-run.
2. `npm run --prefix webapp typecheck` clean; `RuleTests.test.tsx`, `RuleStudiesPanel.test.tsx`,
   `StrategyReportCard.test.tsx`: 118 passed.
3. `scripts/local_ci.py --profile quick`:

   | step | result |
   |---|---|
   | lint | PASS 0.4s |
   | webapp-typecheck | PASS 24.3s |
   | webapp-test | PASS 155.3s |
   | webapp-build | PASS 26.8s |
   | bandit | PASS 19.6s |
   | ml-audit | SKIPPED (no watched path changed) |
   | ml-lookahead | SKIPPED (no watched path changed) |

No `npm run dev` browser check was run (container session); the UI change is a label string and the
mock fixture, covered by the vitest renders.

## Defaults changed

None. S5's keys stay off; F2-F4 affect behavior only while they are on (F3b also affects the shadow
ledger on a not-a-split event).

## Not repaired by this change

- Rule-shadow legs already divided by a past spin-off's factor (a `paper_corporate_actions` split row
  for a `spin-off` with `shadow_legs_adjusted` > 0) are **not** repaired here. The lead checks the
  live DB separately.
- Exit-state marks already moved by a past not-a-split event: none can exist yet (the table and keys
  landed in #1559 and the keys are off), but nothing here repairs one either.
