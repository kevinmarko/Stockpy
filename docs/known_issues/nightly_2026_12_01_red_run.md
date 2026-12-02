# Nightly 2026-12-01: first full run since 11-29 is red (9 failed, 2 errors)

The 2026-12-01 20:30 ET nightly (`--profile nightly` on the Mac, head f4b8a50e) was the
first one to run since 2026-11-29: the 11-30 run deferred on its memory precheck and ran
nothing. It ended `exit=2`: 9 failed, 2 errors, 25,626 passed in 2 h 10 min. The quick
pre-merge tier does not run the offline suite, so most of these had slipped in with
runtime PRs merged on targeted tests. One fix PR (branch `nightly-2026-12-01-fixes`).

## What failed and why

| Failure | Cause | Fix |
|---|---|---|
| `test_execute_broker_orders_flat_probe::test_only_the_paper_path_and_its_writers_name_the_key`, `test_execute_broker_orders_s5_exit_rules::test_only_the_paper_path_and_its_writers_name_the_keys` | Both scanners walked the repo with `_REPO.rglob("*.py")` and so entered the agent worktrees under `.claude/worktrees/` in the live checkout (full, older copies of the repo). The `tests/test_repo_walk.py` guard missed them because it only recognised `Path(__file__)`, not `pathlib.Path(__file__)`. | Both scan through `tests._repo_walk.iter_repo_files`; the guard now also recognises `pathlib.Path(...)` (two new detection cases). Proven by planting a stale worktree with an extra key-naming file: both pass. |
| `test_gui_env_io::test_every_settings_field_is_classified` | Four settings from #1613 / #1615 were never classified in `shared/env_io.py`: `ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY`, `BARS_INTRADAY_REFRESH_MINUTES`, `YAHOO_RSS_MIN_REFETCH_HOURS`, `YAHOO_RSS_MAX_SYMBOLS_PER_CYCLE`. | All four are non-secret download-volume tunables: added to `ALLOWED_KEYS`. |
| `test_bar_store_scale_check_backfill::TestCleanHistory::test_partial_bar_refresh_also_runs_the_deep_check` | #1613 refetches an in-progress bar at most every `BARS_INTRADAY_REFRESH_MINUTES` (180). The test's second call is 2 h after the first, so no fetch ran (intended behaviour). | The test sets the window to 0 (the pre-#1613 "refresh on every call" behaviour, as `test_historical_store_integrity_fixes` already does) so it still pins that the refresh carries the deep check. |
| `test_validation_lgbm_ranker_registry` (3 tests, network) | Audit group F (#1579) made `_build_lgbm_ranker_adapter` return `(strategy_fn, t1)` as its third element so CPCV purges the real 21-day label end; this network-marked file still treated it as a bare callable. | Unpack the tuple, pass `t1` to `harness.run`, assert `t1` is aligned with `X`. |
| `test_registry_yaml_comment_preservation` (2 tests) | **Real bug.** `ml/registry_io.load_registry` merges the repo `ml/registry.yaml` with the machine-global `LOCAL_DATA_ROOT/ml_models/registry.yaml`; on an equal-or-newer local `trained_date` the local copy won every field. The local copy still held the `options_meta_labeler` note truncated in 2026-09 (both copies say `trained_date: '2026-08-22'`), so the 2026-12-01 04:02 monthly retrain mirrored the truncated note back into the live checkout's `ml/registry.yaml`, which the tests read. | Documentation fields (`notes`, `owner`, `materiality_tier`, `role`) are owned by the git-tracked file and now always come from it when it has them; trained values still follow the newer source. The merge's self-sync heals the machine-global copy on the next load. New test: `tests/test_registry_load.py::test_repo_notes_win_over_a_stale_local_copy_with_the_same_trained_date`. |
| `test_validation_xsec_momentum_registry` (2 errors, network) | Yahoo throttling: only SPY of 9 tickers downloaded in the module fixture (the lgbm file's 10 downloads in the same run succeeded). | None: an external flake, not skipped. Re-run in the PR's verification. |

## Operator note

After this merges and the daemon restarts, one `load_registry()` call on the Mac heals the
machine-global copy; the live checkout's `ml/registry.yaml` note is restored by the next
registry write (or by re-dumping through `ml.registry_io` once). Until then the two
comment-preservation tests keep reading the truncated working file on the Mac.
