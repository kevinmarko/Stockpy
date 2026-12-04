# Walkthrough: Kelly cycle-cache ownership after a step timeout (batch review 24 br002 + br007)

Plan: `.claude/kelly_cycle_cache_ownership_br24_implementation_plan.md`. Tracker: `.claude/kelly_cycle_cache_ownership_br24_task.md`.

## What was wrong

`sizing/kelly.py` caches one closed-trades read and one Kelly memo per cycle, served by one *owning* scope
(`_CYCLE_OWNER`). A step timeout cannot stop the step's worker thread, which stays inside its
`sizing_cycle_cache()` scope.

* **br002**: that leaked scope stayed the owner, so callers outside any cycle (an MCP `get_recommendation`) were served
  the abandoned cycle's frame and memo until another scope opened (never, with `ORCHESTRATOR_INTERVAL_SECONDS=0`).
* **br007**: a leftover thread entering its scope after the live one took ownership, and closing first, dropped ownership
  to None under the live scope: per-symbol table re-reads and `warn_once_per_cycle` stopped de-duplicating.

## Why the brief's two rules could not both hold

An older scope on another thread that stays open while a newer scope closes looks identical whether the older one is a
live step (br007: must inherit the caches) or a leak (review 23 br001: must not). Order, thread and cache state cannot
tell them apart. The runner already raises the one signal that can, `mark_cycle_abandoned`, so the cache is now told.
The operator approved this resolution, including one change to an existing test, in the plan.

## What changed

* `sizing/kelly.py`: `abandon_open_scopes()` (drops every open scope under `_CYCLE_LOCK`, owner None, caches and warn set
  cleared, epoch bumped, compute lock replaced); the close path hands ownership to `max(_CYCLE_OPEN)` on any thread under
  a fresh epoch, else None.
* `pipeline/cycle_abandon.py`: `mark_cycle_abandoned` calls it through `sys.modules` (stdlib-only leaf kept; never raises).
* `tests/test_kelly_cycle_cache_ownership_br24.py`: 9 tests. Five fail on 0b545c4f (br002, drop-every-scope, br007
  caching, br007 warn-once, handover-to-newest); four are controls or guards that pass on both.
* `tests/test_kelly_cycle_cache_epoch_br22.py`: the br001 test gained one line, `kelly.abandon_open_scopes()`, the call
  the runner now makes at a timeout. Run unchanged against the new rule it failed (the unannounced older scope inherited
  the caches and planted a frame). No assertion removed or weakened.
* Docs: `docs/known_issues/batch_review_24_fixes_2026_12.md` (rows, intro, footer `raised=7 fixed=7 open=0`) and its
  `docs/known_issues/README.md` row. CLAUDE.md / AGENTS.md untouched.

## Verification (run this session)

| Check | Result |
|---|---|
| New tests on unchanged `kelly.py` | 5 failed, 4 passed (red, as intended) |
| New tests after the fix | 9 passed |
| Existing Kelly cache tests (3 files) | 30 passed before, all pass after (br001 test with its one added line) |
| Wider affected set (11 files: Kelly, abandon/timeout, advisory, edge-ratio, forecasting step) | 238 passed |
| Thread-flake check: the two Kelly cache files, 5 runs | 22 passed each run |
| Mutation: drop the epoch bump from the handover | in-flight guard test fails; restored |
| `local_ci` lint (ruff) | PASS |
| `local_ci` bandit | PASS |
| `local_ci` ml-audit | PASS |
| `local_ci` webapp-typecheck / webapp-test (202 files, 2762 tests) / webapp-build | PASS, re-run with `--only` after `npm ci --prefix webapp` (the first pass errored: `node_modules` missing in this fresh container; no `webapp/` file is touched) |
| `local_ci` ml-lookahead | **FAIL, not caused by this change**: 14 failed, 86 passed, all 14 in `tests/test_forecast_backfill.py` (FastAPI `TestClient` endpoint tests) |

### The red `ml-lookahead` step

All 14 failures are `TypeError: get_logger() takes 1 positional argument but 3 positional arguments (and 1 keyword-only
argument) were given`, raised in `.venv/.../fastapi/telemetry/_asgi.py`. The container's `.venv` has FastAPI 0.165.1
(`requirements.txt` pins only `fastapi>=0.110.0`), which calls `opentelemetry._logs.get_logger("fastapi", __version__, ...)`,
and the installed `opentelemetry-api` 1.46.0 does not accept that call. The same file on an untouched checkout of
`origin/main` (0b545c4f, separate worktree) gives **14 failed, 51 passed**: the failures exist without this change.
The two other files in the step (`test_lgbm_no_leakage.py`, `test_forecasting_lookahead.py`) pass. Pinning or aligning
the two packages is a dependency change (full `make local-ci` per CLAUDE.md) and is left as a separate follow-up.

So the quick gate is **not fully green** here: six of seven steps pass and the seventh fails on a pre-existing
environment problem that this diff does not touch.

## Disclosed limits (not fixed here)

* A leftover that enters its scope after the abandon call and then leaks again is unknown to the cache and can own it.
  Closing it needs scopes tagged with their cycle's abandon Event at entry.
* A cycle ended by asyncio cancellation, not a timeout, never calls `mark_cycle_abandoned`; `close_cycle` does not touch
  the cache. One line if wanted.
* A late leftover's entry still clears the live scope's warn-once set once (one repeated warning per distinct message).

Defaults changed: none.
