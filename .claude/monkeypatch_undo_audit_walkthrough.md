# Walkthrough: mid-test `monkeypatch.undo()` audit (2026-11-24)

## Problem

`monkeypatch.undo()` reverts every patch made through the test's `monkeypatch`
fixture. The root `conftest.py` autouse fixtures make their patches with that
same fixture: the features-off settings baseline (`_FEATURES_OFF_BASELINE_FOR_TESTS`)
and the DB / `OUTPUT_DIR` / store isolation redirects. Anything that ran after a
mid-test `undo()` saw real settings and could reach the operator's live stores
(`docs/known_issues/pr872_live_db_test_contamination_2026.md`).
`tests/test_paper_pipeline_regime_skip.py::test_real_macro_check_blocks_a_buy_with_skip_off_not_on`
passed as part of its file and failed alone because of it.

## Audit (`grep -rn "monkeypatch.undo()" tests`, 15 calls in 9 files)

| File | Calls | What ran after the undo | Fix |
|------|-------|-------------------------|-----|
| `test_paper_pipeline_regime_skip.py` | 3 | `_execute_broker_orders` (settings, stores) | removed; `_run` re-patches everything it needs. Same removals as the Stage 3 branch's commit 4d2e2785c (identical hunks, merge-clean) |
| `test_production_steps_input_coverage.py` | 1 | `StrategyEvalStep` (settings) | legacy run in `with monkeypatch.context()` |
| `test_production_steps_edge_ratio_missing_is_nan.py` | 1 | `StrategyEvalStep` | same |
| `test_execute_broker_orders.py` | 1 | `_execute_broker_orders`; it re-applied the features-off baseline by hand but not the DB/`OUTPUT_DIR` redirects | first cycle in `monkeypatch.context()`, manual restore removed |
| `test_mcp_oauth_store.py` | 1 | `store.is_locked_out()` on real time | frozen clock in `monkeypatch.context()` |
| `test_receipts_store.py` | 3 | ledger reads and a real `append_placed` | failing `os.*` patch in `monkeypatch.context()` |
| `test_rule_arm_sleeves.py` | 1 | `_append_jsonl` | failing `os.replace` in `monkeypatch.context()` |
| `test_dividend_growth_rate_cagr.py` | 1 | only `time.tzset()` (harmless) | `TZ` set in `monkeypatch.context()`, `tzset()` in `finally` |
| `test_agentic_timer_installer.py` | 3 | only `time.tzset()` (harmless) | same |

`tests/test_universe.py`'s `mp.undo()` is on its own `pytest.MonkeyPatch()` in a
module-scoped fixture: correct, left alone.

## Guard

`tests/test_monkeypatch_undo_guard.py` walks every function under `tests/` and
fails on `undo()` called on the `monkeypatch` fixture parameter, a simple alias
of it, or `<obj>.monkeypatch`. It forbids the call outright rather than only
"undo followed by statements": a trailing undo does nothing fixture teardown
doesn't already do. `ALLOWLIST` is empty; a stale entry fails. A self-test pins
what the detector flags and what it leaves alone (own `MonkeyPatch()` instances,
`monkeypatch.context()`).

## Docs

CLAUDE.md/AGENTS.md test-isolation bullet, `docs/BUG_HUNTING_PROCESS.md` Phase 4,
`docs/architecture/testing.md`.

## Verification

Each changed test passed alone (`-p no:randomly`), and the nine files plus the
guard passed together (368 passed). `make local-ci` table is in the PR.
