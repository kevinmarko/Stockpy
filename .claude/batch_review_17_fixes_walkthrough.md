# Batch review 17 fixes: walkthrough (2026-12-03)

Base `origin/main` cd54cc3f. For each code fix the new test was run on the unchanged source first (fail-before),
then the fix was applied (pass-after). Known-issues doc: `docs/known_issues/batch_review_17_fixes_2026_12.md`.

| Finding | Change | Fail before | Pass after |
|---------|--------|-------------|------------|
| br001 | `scripts/lab_sleeve_build.py::l1_vix_hold_reason` asof at `s`, not `s - 1 day` | `test_br17_001_vix_fallback_staleness_is_measured_as_the_builder_measures_it`: gate returned None (released) for a print 6 sessions old: 1 failed | 3 passed (new test + the two existing L1 VIX tests) |
| br002 | `execution/queue_builder.py::_warn_held_non_live_decisions`, called once in `build_execution_queue` | `TestHeldNonLiveWarning::test_one_warning_names_every_held_symbol...`: no warning logged: 1 failed (the two no-warning controls pass on both) | 15 passed in the file |
| br003 | `ml/registry_io.py::_strip_repo_tombstones` on every `load_registry` return path | `test_br17_003_*`: 5 failed | 30 passed in `test_registry_load.py` |
| br006 | `scripts/lab_sleeve_build.py::prune_l7_event_caches`, called from `_l7_rows` (not in a dry run) | `test_br17_006_*`: 4 failed | 18 passed in `test_lab_sleeve_build_l7_l8.py` |
| br007 | `data/fundamentals_fallback.py`: `PER_SHARE_KEYS` NaN and empty dividends on basis dropped | `test_br17_007_split_fill...` and the updated `test_split_sized_move_or_no_close...` (2 params): 3 failed, 20 passed | 23 passed in `test_fundamentals_first_cycle_fallback.py` |
| br008 | doc sentence in `fundamentals_first_cycle_timeout_2026_12.md` | n/a (doc) | n/a |

Raw outputs: saved under the session scratch as br00N_before.txt / br00N_after.txt.

br007 also updated the `_prepare_info` module docstring field table and the per-field table in
`.claude/fundamentals_first_cycle_fallback_walkthrough.md`. Not changed: `sharesOutstanding` (read only with the
same-basis `sharesShort` fields for a display-only proxy), the 25% guard (br009 open).

Gate: targeted tests for each touched module plus the files importing them (2591 passed, 48 files),
the doc parser tests (`test_pilots_testing_health.py`, `test_pilots_api_testing_health.py`), the naming test and
the agent docs sync test (272 passed in the first targeted run), then `local_ci --profile quick` (table in the PR).
