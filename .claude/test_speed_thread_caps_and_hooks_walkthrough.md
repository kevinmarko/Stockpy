# Test-suite speed: native thread caps + cheaper hooks (walkthrough, 2026-11-24)

## Why
The offline suite (`make ci`, 18,720 tests) would not finish on a 4-core box under `pytest -n 4`.
Each xdist worker started one OpenMP/OpenBLAS/MKL thread per core, so 4 workers ran ~16 spinning
threads per core group (load average ~16). `scripts/local_ci.py` already worked around this for
LightGBM with `OMP_THREAD_LIMIT=1`, but that does not cap OpenBLAS/MKL, and `pytest -n auto`,
`make ci` and the Claude hooks bypassed `local_ci.py` entirely.

## Measured (this session, 4 cores / 15 GB, `-m "not network and not slow" -n 4 --dist loadgroup`)
| Run | Result |
|---|---|
| Uncapped | killed at 44% after 20+ min, load avg 15.9, `/proc/pressure/cpu` some=97% |
| Four-variable cap | 18,720 passed, 33 skipped, 0 failed, **7m26s** wall (20m user CPU) |

Per-test profile of the capped run (JUnit XML): sum of test times 1,559 s (ideal on 4 workers
~390 s, so scheduling is already balanced); median test 24 ms; the 16.5k tests under 50 ms are 24%
of the time; **the 100 slowest tests are 47%**; `test_pit_hmm_regime` (158 s / 29 tests),
`test_signal_replay_weighting_family` (122 s), `test_production_steps_input_coverage` (69 s),
`test_rule_study_report` (59 s) are the heavy tail.

## What changed
- `conftest.py`: `os.environ.setdefault` for `OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS`,
  `MKL_NUM_THREADS`, `OMP_THREAD_LIMIT` = 1, before any heavy import (an operator-exported value wins).
- `scripts/local_ci.py`: `XDIST_ENV` is the same four variables; `tests/test_local_ci.py` pins the
  full literal tuple (tightened, not loosened).
- `Makefile` `ci`: `-q` and `-p no:cacheprovider`.
- `tests/test_conftest_thread_caps.py`: static AST guard (caps set before the first heavy import)
  + one-subprocess behavioral test; mutation-checked (remove loop, move loop late, plain assignment,
  drop a variable each fail a test).
- Hooks (`.claude/hooks/_verify_lib.sh`, `verify_targeted_tests.sh`, `verify_before_stop.sh`):
  wider module->test mapping (exact, `test_<base>_*`, few importers), pass cache keyed on a
  byte-identical working tree (passes only), cheap pytest flags, interpreter probe so a no-deps
  interpreter is "hook skipped" rather than a failing test, stdin-without-trailing-newline fix,
  pytest exit 5 treated as pass. Gate guarantees unchanged: 2-block cap, fail-open conditions, a real
  failure (assertion, repo-module ImportError, undeclared missing module) still blocks.
  `tests/test_hook_verify_cache.py` (30 tests) runs the real scripts in throwaway git repos.

## Not done / follow-ups
- Heavy-tail shrinking (top ~20 tests), 43 s collection profile, parametrize/merge of duplicate
  clusters (~200-250 tests, ~5% of the suite, readability win more than speed): next PRs.
- Coverage left on (`.coveragerc` measures branch at ~9%, not the 25-40% a static estimate claimed).
- `.agents/hooks/stop_test.sh` (Antigravity, advisory) not ported to the new mapping/cache.
- Hook behavior under the real Claude Code harness, macOS bash 3.2 and `gtimeout` not exercised here.
