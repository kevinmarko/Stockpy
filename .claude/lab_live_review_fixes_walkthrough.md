# Lab live review fixes: walkthrough (2026-11-30)

Branch `lab-live-review-fixes`. Paper lab only. Detail and the finding table:
`docs/known_issues/lab_live_review_fixes_2026_11.md`. Dated notes: `docs/experiments/lab_README.md`
(two notes of 2026-11-30, later), `l1_momentum.md`, `l3_quality.md`.

## What changed, by file

- `execution/lab_registry.py`: L3 fidelity/edge reads 2027-04-01 / 2028-01-03 (operator: count
  from its first fill, 2027-01-04). Planned start stays 2026-12-01.
- `data/paper_account_store.py`: `corporate_action_effects_after(ids, after_ex_date)` (read only).
- `scripts/lab_sleeve_build.py`: mark gap after a later corporate action (lr018), fail closed when
  unreadable; `l1_vix_hold_reason` (lr019); `stale_last_bars` + `STALE_LAST_BAR_MAX_FRAC` (lr020);
  `_drop_cache` on a hold (found while testing lr020: the retry read the same incomplete cache back);
  `load_family` refuses an unfinished end; rehearsal cache dir and refusals (lr030).
- `scripts/lab_backtest.py`: `load_bars` never writes or serves a cache short of its end's last
  session (lr030); `freeze` via `lab_files.write_once`, `main` discards a result another run beat
  (lr033); 1e-12 guard on the relative drawdown leg (lr038).
- `scripts/lab_scheduler.py`: freeze line in `freeze_read`, later line `"<group> lottery window"`
  (lr031; hunks identical to held branch `lab-pr4-l7-l8-books`, so its rebase merges cleanly on the
  code; its test hunk will need the obvious union); ET-dated draft note (lr021).
- `scripts/lab_sleeves.py`: status hides the worse-than-control value unless a pause row exists (lr043).
- `execution/paper_lab_ledger.py`: `started` on the ET date (lr034).
- `validation/lab_books.py`: `spy_below_year_ago` (pure extraction from `managed_exposure`);
  `worst_month` / `worst_month_period` in `BookResult.summary` (lr045).

## Mutation proof (each new test fails on the old code)

| Test | Mutation | Result |
|------|----------|--------|
| `test_lab_registry::test_l3_reads_count_from_its_first_fill...` | registry from origin/main | 1 failed |
| `test_lab_sleeve_build::test_a_split_applied_after_the_close_leaves_a_gap_not_a_mark` | skip the late-effect check | failed |
| `test_lab_sleeve_build::test_marks_fail_closed_when_corporate_actions_are_unreadable` | skip the unreadable branch | failed |
| `test_lab_sleeve_build::test_l1_managed_waits_for_the_signal_days_vix...` | `hold = None` | failed |
| `test_lab_sleeve_build::test_targets_are_held_when_universe_names_lack_the_last_bar` | stale check off | failed |
| `test_lab_sleeve_build::test_a_missing_spy_bar_is_refetched...` | no `_drop_cache` on the SPY hold | failed |
| `test_lab_sleeve_build::test_a_rehearsal_never_uses_the_scheduler_cache...` | cache guard off; finished check off | failed (each) |
| `test_lab_sleeve_build::test_the_rehearse_cli_defaults_to_its_own_cache` | old default | failed |
| `test_lab_sleeve_build::test_load_family_refuses_an_unfinished_session` | finished check off | failed |
| `test_lab_backtest::test_bars_that_stop_short_of_the_end_are_never_cached_under_it` | both cache checks off | failed |
| `test_lab_backtest::test_freeze_never_overwrites...`, `test_main_discards...` | old `freeze` and `main` | 2 failed |
| `test_lab_backtest::test_exactly_15_points_deeper_than_spy_passes[-0.18]` | no rounding guard | failed |
| `test_lab_backtest::test_dsr/net_sharpe/absolute_drawdown_boundary_is_strict` | `>`/`<` to `>=`/`<=` | failed (each) |
| `test_lab_books::test_l1_managed_weights_sum_to_the_logged_exposure` | weights ignore exposure; crash halving off | 2 failed; 1 failed |
| `test_lab_sleeves::test_plan_targets_keeps...` + `..._end_to_end` | normalize to fully invested | 2 failed |
| `test_lab_safety_stops::test_the_treatment_is_stopped_against_its_own_control_arm[L1,L3]` | controls only for shared `lab/control/*` ids | 4 failed (every L5 test still passed: the gap) |
| `test_lab_safety_stops::test_status_hides_the_worse_than_control_value_before_a_read` | `scripts/lab_sleeves.py` from origin/main | failed |
| `test_lab_scheduler::test_a_failed_l9_window...`, `test_the_draft_note_is_dated_by_the_et_date` | `scripts/lab_scheduler.py` from origin/main | 3 failed |
| `test_paper_lab_ledger::test_lab_status_started_compares_the_et_date` | `paper_lab_ledger.py` from origin/main | 2 failed |

Mutations were made in place and restored from a scratch copy or with `git checkout -- <file>`.

## Judgment calls

- lr018: the exact check (per sleeve, effects with a later ex-date) rather than a 04:00 ET
  cut-off: one query, and a manual daemon cycle can apply actions at any hour.
- lr019: hold only the managed arm, only when SPY is below its year-ago close; the raw arm and
  rising-market nights never wait. A held target is written late the next night.
- lr020: 2% of universe + held names (10 of 500); a builder constant, recorded in the dated note.
- lr038: the boundary test exposed a real float defect; a 1e-12 guard (the safety stops' own) makes
  the code match the registered wording. Frozen reads are never recomputed, so none changes.
- lr039: behavior kept; the code is stricter than the note's reading for a read frozen before the
  start date's first fill cycle. No group can freeze in that window on main.
