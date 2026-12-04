# Task tracker: Kelly cycle-cache ownership after a step timeout (batch review 24 br002 + br007)

Plan: `.claude/kelly_cycle_cache_ownership_br24_implementation_plan.md` (approved by the operator, including the one
existing-test amendment). Walkthrough: `.claude/kelly_cycle_cache_ownership_br24_walkthrough.md`.

- [x] Sync with `origin/main` (branch was already up to date at 0b545c4f).
- [x] Baseline: the three existing Kelly cache test files, 30 passed.
- [x] Write `tests/test_kelly_cycle_cache_ownership_br24.py` first; run it on the unchanged `kelly.py`
      (5 of 9 failed: br002, drop-every-scope, br007 caching, br007 warn-once, handover-to-newest).
- [x] `sizing/kelly.py`: `abandon_open_scopes()`; close path hands over to the most recently opened remaining scope
      under a fresh epoch; `_CYCLE_OWNER` comment rewritten.
- [x] `pipeline/cycle_abandon.py`: `mark_cycle_abandoned` calls it through `sys.modules` (stdlib-only leaf kept).
- [x] Run the existing br001 test unchanged against the new rule: fails as predicted (unannounced older scope
      inherits and plants the frame). Amend it with the one `abandon_open_scopes()` line the runner now performs.
- [x] Mutation check: removing the epoch bump from the handover fails the in-flight guard test; restored.
- [x] Targeted tests: 238 passed across the 11 affected files; the two Kelly files 5x for thread flakiness (22 passed each).
- [x] Docs: `docs/known_issues/batch_review_24_fixes_2026_12.md` (rows, intro, footer `fixed=7 open=0`),
      `docs/known_issues/README.md` index row. CLAUDE.md / AGENTS.md untouched (no rule, command or top-level fact changed).
- [ ] `make local-ci ARGS="--profile quick"`: result pasted in the PR.
- [ ] Commit, push `goteamgo/relaxed-clarke-9qitwe`, open a draft PR, subscribe to PR activity.
