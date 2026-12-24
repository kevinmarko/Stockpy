# Test run speedups: implementation plan

Goal: shorten the pre-merge gate without skipping or weakening a check.

1. `ml-lookahead` step: run on xdist workers, under the thread caps and the suite lock (`scripts/local_ci.py`).
2. Cap joblib with `LOKY_MAX_CPU_COUNT=1` next to the OpenMP/BLAS caps (`conftest.py`, `XDIST_ENV`).
3. Vitest: use every core on machines with 4 or fewer; keep the default above that (`webapp/vite.config.ts`).
4. Build step bundles only (`build:bundle`); the typecheck step already runs `tsc --noEmit`.

Docs: `CLAUDE.md`/`AGENTS.md` command notes and the `local_ci.py` docstring.

Not in scope: the GARCH-fit cache, the `tmp_path` override and the tests that can never fail.
