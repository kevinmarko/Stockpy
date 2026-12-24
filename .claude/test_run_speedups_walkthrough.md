# Test run speedups: walkthrough

Measured on a 4-core cloud container, same four steps of `scripts/local_ci.py`, back to back:

| Step | Before | After |
|---|---|---|
| webapp-typecheck | 27.4 s | 28.0 s |
| webapp-test (203 files, 2768 tests) | 163.7 s | 138.9 s |
| webapp-build | 31.7 s | 3.1 s |
| ml-lookahead (71 tests) | 313.7 s | 76.9 s |
| total | 536.5 s | 246.9 s |

A Mac with more than 4 cores keeps its Vitest worker count, and its other figures will differ.

## Behaviour changes to know about
- `ml-lookahead` now holds the machine-wide suite lock, so a quick run that touches ML paths waits for a
  running nightly. It takes the same memory-sized worker count as the other suites.
- Tests now see one joblib CPU (`setdefault`, so an exported value wins).
- `webapp-build` no longer typechecks by itself; `webapp-typecheck` runs before it in every profile
  (pinned by a test). `npm run build` by hand still typechecks.
