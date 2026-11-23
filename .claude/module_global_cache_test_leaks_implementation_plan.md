# Implementation plan: stop module-global caches leaking between tests

Tier: test-only (root `conftest.py`, tests, docs), so low-risk. No product code changes and
no setting defaults change. Shipped as a PR because the operator asked for one.

## Problem
Under `pytest -n auto --dist loadgroup` each xdist worker is one process that runs many
tests, so a value cached in a module global survives into later tests unless something
puts it back. The root `conftest.py` already resets many such caches; the question is
which ones it misses, and whether any of them actually changes a later test's result.

## Steps
1. **Inventory** (AST scan of non-test, non-`legacy/` code): `global X` rebinds in
   functions, `lru_cache`/`cache` decorators, module-level containers written by
   functions. Record the list (109 entries).
2. **Sweep** the whole offline suite with two throwaway plugins (scratchpad, not
   committed): one flags any inventoried global left holding a `Mock` or a test class
   after teardown; one records every inventoried global changed and not restored, with
   its DB path or URL.
3. **Prove** each suspect: a temporary probe test under `tests/`, run alone and right
   after the suspect (`pytest -p no:randomly <suspect> <probe>`). Only a changed result
   counts as a leak. Delete the probes.
4. **Fix** with the smallest correct change:
   - many tests reach the cache → a root `conftest.py` autouse fixture, reusing the
     module's own reset function where one exists;
   - one file builds state outside function scope → fix that file.
   Never skip, xfail or quarantine a test.
5. **Check dependents**: run every touched or dependent test file alone and in reverse
   order.
6. **Guard**: a targeted regression file (`tests/test_module_global_cache_isolation.py`)
   that pins each proven leak, mutation-checked. A blanket "no global changed" guard is
   rejected (too much intentional, harmless state changes; see the known-issue doc).
7. **Verify**: `python3 scripts/local_ci.py --profile pr` all green; table in the PR.

## Documentation
- `docs/known_issues/module_global_cache_test_leaks_2026_11.md` (new): method, proof
  tables, fix, mutation checks, why no general guard, the full inventory with verdicts.
- `docs/known_issues/README.md`: index row.
- `docs/architecture/testing.md`: entry for the new test file.
- `CLAUDE.md` / `AGENTS.md` (mirrors): one sentence in the test-isolation rule naming the
  new fixture and where a new cache's reset goes.
