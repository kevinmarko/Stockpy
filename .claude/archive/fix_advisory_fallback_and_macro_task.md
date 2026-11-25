# Fix advisory fallback + macro — task tracker

Plan: `.claude/fix_advisory_fallback_and_macro_implementation_plan.md`. Branch `fix-advisory-fallback-and-macro`.

- [x] Verify the four findings in code (all confirmed; live-queue sizing gap confirmed structurally).
- [x] 1. `evaluate(macro_dto=None)` → `build_macro_dto(persist=False)`, fail closed, `macro_unavailable`.
- [x] 1b. `AdvisoryOverlayStep` resolves a missing `ctx.macro_dto` once per cycle (`macro_dto_is_fallback=True`).
- [x] 2. Fallback forecast does not set the bearish/bullish overlay flags.
- [x] 3. Closed trades via `cached_closed_trades`.
- [x] 4. Live-queue sizing gap documented as an open item only (no code change).
- [x] Root-conftest stub `_stub_advisory_macro_resolver_in_tests` + `real_advisory_macro_resolver` marker.
- [x] Regression tests `tests/test_advisory_macro_and_fallback_fixes.py` (fail on old code, pass on new).
- [x] Targeted tests: advisory, MCP, metrics API, overlay-step, llm_commentary, daemon queue (1263 passed before review fixes).
- [x] `/code-review high` — 1 important + 4 nits; important + 2 nits fixed, 1 intended, 1 skipped.
- [x] Fresh Fable subagent review of the diff.
- [x] Docs: known-issues doc + README row, orchestration-entrypoints, testing index, metrics_api docstring.
- [ ] `make local-ci` green; PR opened with the table and review results.
