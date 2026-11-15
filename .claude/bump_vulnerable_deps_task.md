# Bump vulnerable dependencies: task tracker

- [x] List the vulnerable packages and what pulls each in
- [x] Raise the mcp floor (keep <2.0.0); add transitive security floors
- [x] Fresh worktree venv from requirements.txt; pip-audit: no known vulnerabilities
- [x] `make local-ci` on the fresh venv
- [ ] Live venv upgrade + orphan uninstall + daemon restart (operator's call, after merge)
