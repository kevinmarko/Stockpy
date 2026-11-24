# Test-suite speed: thread caps + cheaper hooks (implementation plan, 2026-11-24)

Scope: test infrastructure only (conftest, local_ci, Makefile, `.claude/hooks`), no engine/signal/
execution/sizing/validation code. Measure first, change second: baseline with and without the caps.

1. Measure: `pytest -m "not network and not slow" -n 4 --dist loadgroup` uncapped vs the four caps.
2. `conftest.py` sets OMP/OPENBLAS/MKL/OMP_THREAD_LIMIT=1 via `setdefault` before heavy imports.
3. `scripts/local_ci.py` `XDIST_ENV` + `tests/test_local_ci.py` pins; `Makefile` ci `-q -p no:cacheprovider`.
4. Guard test `tests/test_conftest_thread_caps.py` (static order check + behavioral subprocess).
5. Hooks: shared `_verify_lib.sh` (mapping, pass cache, interpreter probe); Stop gate guarantees unchanged.
6. Docs: `CLAUDE.md`/`AGENTS.md` (mirrors) hook + `make ci` lines; `docs/known_issues/module_global_cache_test_leaks_2026_11.md`.
7. Verify: touched tests under the project venv; repo lint gate (`ruff --select=F821,F822,F823,E9`).
Out of scope (follow-ups): heavy-tail test shrinking, collection profile, duplicate parametrization.
