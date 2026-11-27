# Repo-scanning test guards descend into agent worktrees (2026-11-26)

**Status: Fixed (2026-11-26).** Test-infrastructure only; no runtime behavior changed.

## Symptom

A full `make local-ci` run on the UI-rewire PR (#1490) failed one offline test,
`tests/test_risk_gate_missing_price_invariant.py::TestEveryRiskContextBuilderIsReviewed::test_no_unreviewed_builder`
(1 failure out of 22,004), listing ~260 "unreviewed" `RiskContext` builders such as
`.claude/worktrees/agent-a094…/execution/queue_builder.py`. The same test passed once the
merged agent worktrees were removed.

## Root cause

Claude Code and Antigravity create git worktrees **inside** the main checkout
(`.claude/worktrees/<agent>/`, `.gemini/worktrees/…`). Each is a full copy of the repo,
and an agent's worktree can sit on a much older commit (in #1490 two sat ~130 PRs behind).
Whole-repo test guards walked `REPO_ROOT` with a bare `rglob`/`os.walk`, so they scanned those
copies too:

- an **allowlist** guard reports every copy as an unknown file (the RiskContext scan);
- a **"no file may do X"** guard trips on another checkout's *outdated* code.

Each guard kept its own skip list (`.claude`, `.gemini`, `worktrees`, every dot-dir, or
nothing at all), so coverage depended on which folder names a given author thought of.
#1495 fixed the RiskContext scan alone by adding `.claude`/`.gemini` to its own list.

Reproduction (2026-11-26, on `main` after #1495): one probe worktree on an old commit under
`.claude/worktrees/` and one current probe under `.gemini/worktrees/` made **four more**
guards fail — `test_store_isolation_contract.py` (`test_every_store_file_is_classified`,
`test_sql_backed_store_init_resolves_via_db_config`),
`test_no_direct_yfinance_in_feature_code.py`, and
`test_strategy_forward_test.py::test_only_forward_test_sleeves_pass_risk_skip` (it skipped
`.claude/` but not `.gemini/`).

## Fix

- **`tests/_repo_walk.py::iter_repo_files(pattern, root)`** — one walker for whole-repo scans.
  The rule is structural, not a list of names: a nested directory with its own `.git` entry
  (a worktree's `.git` file or a clone's `.git` directory) is a different checkout and is never
  entered; `.git`, `node_modules` and `__pycache__` are always skipped. Each caller keeps its
  own exclusions on top.
- The nine whole-repo scanners use it: RiskContext builders, store isolation, direct yfinance,
  hard-coded DB path defaults, missing call timeouts, pipeline smoke, process-global caches,
  forward-test `risk_skip`, synthetic-data-gate keyless.
- **`tests/test_repo_walk.py`** pins the walker (worktree `.git` file, clone `.git` dir,
  ordinary dot-dirs still walked, root walked, name patterns) and AST-guards that no test
  walks the repo root directly with `rglob`/`os.walk` (`REPO_ROOT`, a local alias,
  `Path(__file__).parent.parent` or `.parents[1]`), with a self-test of the detector.

## Verification

- With both probe worktrees present, the 14 scanner test files: 4 failed before, **209 passed,
  0 failed** after.
- On a clean checkout the walker returns exactly the same `*.py` set as `REPO_ROOT.rglob("*.py")`
  (0 added, 0 dropped), so no guard loses coverage.
- Full `make local-ci` (the PR adds a `tests/_*.py` helper).
