# Walkthrough: module-global caches leaking between tests

Full write-up, proof tables and the 109-entry inventory:
`docs/known_issues/module_global_cache_test_leaks_2026_11.md`.

## What changed

| File | Change |
|---|---|
| `conftest.py` | New `_ADVISORY_SINGLETONS` tuple and autouse `_reset_advisory_engine_singletons_in_tests` (sets the six `engine.advisory` singletons to `None` per test via `monkeypatch`). `_reset_network_source_caches_in_tests` also calls `reset_econ_calendar_cache`, `_reset_stale_quote_fallback_cache`, `frozen_quote_detector.reset_for_tests` and `alerts.reset_dedup_state`. `_isolate_daemon_control_api_in_tests` also sets `api.control_api._daemon` to `None`. |
| `tests/test_orchestrator_e2e.py` | The module-scoped `orchestrator_run` fixture wraps its cycle in `mock.patch.multiple("engine.advisory", ...=None)`, so the singletons it builds are gone after the module. |
| `tests/test_module_global_cache_isolation.py` | New: 7 tests pinning the six singletons, the four caches and the Control API daemon. |
| docs | Known-issue doc + README row, `docs/architecture/testing.md`, one sentence in `CLAUDE.md`/`AGENTS.md`. |

No product code changed and no setting defaults changed.

## How the leaks were found

1. AST inventory of module-global caches (67 `global` rebinds, 37 memo containers,
   5 `lru_cache`/`cache` decorators).
2. Two throwaway pytest plugins over the whole offline suite: one looked for mocks or
   test classes left in those globals (found one: the Control API daemon), one recorded every global a test
   changed and did not put back.
3. For each candidate, a temporary probe test under `tests/`, run alone and right after
   the test that filled the cache. A leak counts only if the probe's own result changes.

## The proven leaks

| Cache | Probe alone | Probe after the filling test |
|---|---|---|
| `engine.advisory._FORECASTING_ENGINE` | 29 forecast rows in its own tracker DB | 0 (written into the earlier test's DB) |
| `data.fmp_feeds_market._ECON_CALENDAR_CACHE` | its own mocked event | the earlier test's fake CPI/NFP events; its mock never ran |
| `pilots.price_provider._STALE_FALLBACK_CACHE` | `{'ET': 19.5}` | `{}` (cached "price unknown") |
| `data.frozen_quote_detector._STATE` | own report `['MSFT']` | `['ET', 'MSFT']` |
| `observability.alerts._dedup_state` | real alert dispatched | suppressed |
| `api.control_api._daemon` (a `MagicMock` from `tests/test_orchestrator_daemon.py`) | `GET /health` → `daemon_alive: False` | `daemon_alive: True` |

Plus the e2e module fixture leaving three advisory singletons behind (seen with a
module-scoped probe fixture: three before, none after).

## Lessons

- A probe outside the repo does not get the root `conftest.py`, so none of the isolation
  fixtures run. Keep probes under `tests/`.
- "Changed after a test" is not "leaked". Most module-global state that changes is
  harmless (throttle timestamps, warn-once flags, content-keyed memos, caches keyed by a
  per-test temp path). Only a behavioural probe tells them apart, which is also why there
  is no blanket guard.
- A function-scoped reset does not cover module- or class-scoped fixtures: they run
  before it, so they need their own (the e2e fix).
- LightGBM under `-n auto` without `OMP_THREAD_LIMIT=1` stalls (N workers × N threads);
  `scripts/local_ci.py` sets it, an ad-hoc `pytest -n auto` run must too.

## Verification

- Every touched or dependent file passes alone and in reverse order (17 files).
- Mutation checks: each fixture removed → the matching regression test fails, naming
  every leaked value.
- Confirmation sweep with all fixes in: see the known-issue doc.
- `python3 scripts/local_ci.py --profile pr`: table in the PR.
