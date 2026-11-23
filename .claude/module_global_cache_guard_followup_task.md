# Module-global cache guard follow-up: task tracker

- [x] Re-probe the claimed leaks on main d4b0d791 (FinBERT, `_readonly_engine` with db3, `_default_provider`)
- [x] Trim `RESETTABLE` to caches #1310 does not reset; classify the rest as `_CONFTEST`
- [x] Retarget the guard's pair and pristine-value tests to `RESETTABLE` caches
- [x] Wire the root conftest fixture
- [x] Mutation checks: fixture missing -> pair test fails; entry removed -> inventory test fails
- [x] Docs: known-issue follow-up, README row, testing.md, CLAUDE.md/AGENTS.md rule
- [ ] `scripts/local_ci.py --profile pr` green, PR opened, merged
