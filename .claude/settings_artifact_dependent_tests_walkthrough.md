# settings-artifact-dependent-tests: walkthrough

Branch `settings-artifact-dependent-tests`. Follow-up to PR #1462.

## Problem
Tests that read `docs/settings_liveness.json` / `docs/settings_field_census.json` ran on every PR
with no freshness guard once the freshness tests became nightly-only. A PR could promote a no-op
setting and pass, and the nightly push gate could land artifacts that broke them on main.

## Change
- `tests/_live_settings_artifacts.py` (new): process-cached `live_liveness_analysis()` /
  `live_liveness_report()` built with the generator's own `build_report`.
- `tests/test_settings_keysets.py`: `TestLivenessCrossReference` uses the live report; the
  committed-census cross-check test is removed (redundant with the live-scan test); docstrings fixed.
- `tests/test_settings_reference.py`: `test_no_no_op_promoted_to_tunables` uses the live report; new
  `test_no_no_op_in_reference_write_index_live`, plus two proofs (a promoted no-op fails without
  regenerating; a stale committed file cannot make it fail).
- `tests/test_settings_liveness.py`: reuses the shared scan (no second 12 s scan).
- `scripts/regenerate_settings_artifacts.py`: `DEPENDENT_TESTS` / `VERIFY_TESTS`; staleness decided by
  `FRESHNESS_TESTS`, the pre-push gate runs `VERIFY_TESTS`.
- `tests/test_regenerate_settings_artifacts.py`: pins the gate contents, that node ids exist, and that
  no other test reads the committed files.
- `docs/known_issues/generated_settings_artifacts_pr_conflicts_2026_11.md`: follow-up section.

Artifacts were not regenerated or committed.
