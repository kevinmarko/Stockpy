# Task tracker: test-suite speed PR (2026-11-24)
- [x] Baseline measured: uncapped stalls at 44% after 20+ min; capped 7m26s, 18,720 passed
- [x] conftest thread caps + guard test (mutation-checked)
- [x] local_ci XDIST_ENV + Makefile ci
- [x] Hooks: mapping, pass cache, interpreter probe (30 regression tests)
- [x] Docs: CLAUDE.md/AGENTS.md, known-issues note
- [ ] Next PRs: heavy-tail shrink, collection profile, parametrize duplicates
