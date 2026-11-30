# Sweep fixes (webapp, group C): implementation plan

Scope: six webapp findings (sw291, sw292, sw101, sw049, sw212, sw102), no backend change.
Files: LiveTradeApprovals, Observability, EquityOrderTicket, RetrospectiveJournal, SymbolDetail,
ExecutionModeContext (+ TopStatusBar poll removal). One new or extended vitest file per fix.
Docs: `docs/known_issues/sweep_webapp_fixes_2026_11.md`, its README row, one bullet in
`docs/architecture/webapp-and-gui.md`. CLAUDE.md unchanged (no rule or command changed).
Gate: typecheck, targeted vitest, `make local-ci --profile quick`, mock-mode browser check.
