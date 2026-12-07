# Nightly red 2026-12-06: fixes — implementation plan

The nightly local CI on main `d8335ac2` (Sun 2026-12-06 20:30 ET) failed 3 of
26,569 tests. CLAUDE.md: a red nightly is fixed first, before more runtime PRs.

| # | Test | Cause | Plan |
|---|------|-------|------|
| 1 | `test_gui_env_io.py::test_every_settings_field_is_classified` | `CYCLE_QUOTE_REUSE_SECONDS` / `FUNDAMENTALS_QUOTE_REUSE_SECONDS` (quote-reuse PRs, 2026-12-04/06) were never classified in `shared/env_io.py`; the quick gate does not run this test | Add both to `ALLOWED_KEYS` next to `MARKET_DATA_QUOTE_TTL_SECONDS` (non-secret numeric tunables, same class as `FUNDAMENTALS_CACHE_TTL_SECONDS`) |
| 2 | `test_historical_store.py::TestReadonlyGetBarsFallsBackToLive::test_readonly_stale_cache_skips_the_doomed_topup_attempt` | Weekend-only test-fixture bug. The fake top-up `_make_ohlcv(5)` ends at the last weekday, so on Sat/Sun it starts ON the stored last bar with a different Close (100.5 vs 103.4); the drift guard correctly refetches the whole window, giving 2 provider calls instead of 1. Reproduced with `faketime` (fails Sat/Sun, passes Mon). The code is right | Build the top-up from the business days strictly after the stored last bar, prices continuing from the stored close; assert no overlap |
| 3 | `test_robinhood_login.py::TestSingleFlight::test_cancelled_job_frees_the_slot` | Real race in `data/robinhood_login.py::_release_cross_process_lock`: it clears `_xlock_holder` under `_xlock_mutex` but unlocks the fd after leaving it, so a `start_login` in that window refuses itself as "a login in another process (owner unknown)". Reproduced deterministically by delaying the unlock 0.5 s | **Not in this PR.** Robinhood login code needs the operator's explicit OK; reported to them as a follow-up |

## Documentation
No doc owns either change (a key classification and a test fixture); this plan
and the walkthrough are the record. No settings default changed.

## Verification
Targeted: `tests/test_gui_env_io.py`, the `TestReadonlyGetBarsFallsBackToLive`
class under `faketime` on Sat, Sun, Mon and Wed, and every test that walks
`ALLOWED_KEYS`. Runtime tier (`shared/env_io.py`): `local_ci.py --profile quick`.
