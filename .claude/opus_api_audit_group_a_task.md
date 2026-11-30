# Opus API audit, Group A: task tracker

- [x] Worktree `audit-fixes-safety-gates` from `origin/main` `a45f024b`
- [x] f0640 correlation check skips risk-reducing orders (test first)
- [x] f0571 OrderManager fails closed on a missing risk_context (callers checked)
- [x] f0652 verified inert; reported, not changed
- [x] f0792 validate_order_sizing fails closed on non-finite input
- [x] f0190/f0191 portfolio_vol_target undefined risk -> NaN; gross cap falls back
- [x] f0589 launch_orchestrator: no subprocess on refusal / unconfirmed trigger
- [x] f0036 FMP macro fallback staleness bound
- [x] f0716 /settings/* writes sync a stored runtime-flags override; webapp parity + typecheck
- [x] f0643 abandon/deadline re-check before submit in module, lab, rule-arm, forward-test sleeves
- [x] Docs (architecture x4, known_issues write-up + README row, fred macro note)
- [x] Targeted tests for every importer of a changed module
- [x] `scripts/local_ci.py --profile pr`
- [x] Commit (no push, no PR: the operator reviews and merges)
