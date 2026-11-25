# Skill review + automation repair (2026-11-25): task tracker

## Round 1
- [x] Inventory skills (both trees), agents, commands, hooks, plists, cron, Makefile
- [x] New skills: `rule-study-amendment`, `webapp-test-flake-fix` (+ `.agents` mirrors)
- [x] Port `bug-hunting`, `incident-triage` into `.claude/skills`
- [x] Doc audit: 23 skill/agent/command files corrected
- [x] Hooks: git guard bypasses, newline-less stdin, typecheck stderr, perl timeout fallback,
      `CLAUDE_PROJECT_DIR` command paths
- [x] VPS: systemd write paths, DB backup, cron hour, setup scripts; Makefile `_check_env`
- [x] RUNBOOK duplicate §3.19 → §3.23

## Round 2
- [x] `verify.command` env-key list
- [x] Cron/daemon overlap → `deploy/run_daily_pipeline.py`
- [x] Bash `.env` write guard (+ coordinator fix: curl/wget/touch)
- [x] Permission allowlist audit (nothing removed; read-only Robinhood tools added)
- [x] Archive 758 old `.claude/` artifacts; naming test
- [x] Hardcoded operator paths in skills

## Gate
- [x] Targeted suites green
- [ ] `make local-ci` table pasted into the PR
