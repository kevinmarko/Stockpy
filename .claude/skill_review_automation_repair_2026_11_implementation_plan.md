# Skill review + automation repair (2026-11-25): implementation plan

Operator request: run the skill-review over stockpy, add automations and repair old ones,
using 3 agents and Opus only for the most complex work; a second round of 2 agents fixed
the follow-ups.

## Scope split (non-overlapping write scopes, coordinator commits)

| Round | Agent | Model | Write scope |
|---|---|---|---|
| 1 | Doc auditor | Sonnet | existing `.claude/skills`, `.agents/skills`, `.claude/agents`, `.claude/commands` |
| 1 | Automation repairer | Opus | `.claude/hooks`, `.claude/settings.json`, launchd plists, `deploy/`, `Makefile`, their tests |
| 1 | Gap finder | Sonnet | new skill directories only |
| 2 | Safety fixes | Opus | cron/daemon overlap, Bash `.env` guard, permission allowlist audit |
| 2 | Maintenance | Sonnet | `verify.command`, `.claude/` archive, hardcoded operator paths |

Opus went to hooks/deploy because they are executable and partly safety-critical
(`guard_agentic_orders.sh` gates live Robinhood orders).

## Verification plan
- Every hook executed with synthetic stdin, both allowed and blocked cases; the
  coordinator re-probed the git and `.env` guards with its own bypass attempts.
- Targeted suites: parity, hook guards, deploy config, order guard, allowlists, census,
  agent-docs sync, artifact naming.
- `make local-ci` on the final tree as the pre-merge gate.

## Documentation
- Skills/agents/commands updated in place; `docs/RUNBOOK.md` §3.19 duplicate renumbered to §3.23.
- Three known-issues write-ups (cron/daemon overlap, Bash `.env` bypass, allowlist audit).
- CLAUDE.md/AGENTS.md rule 6 points at `.claude/archive/`.
