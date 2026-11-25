# Skill review + automation repair (2026-11-25): walkthrough

## What was found and fixed

**Skills and docs.** Every path, symbol, line number and count in the skills, agents and
commands was checked against the code. Most consequential corrections: `STRATEGY_REGISTRY`
has 37 entries (docs said 20); deployability also needs `universe_coverage_ok`; Robinhood
orders are gated in code (`guard_agentic_orders.sh`, `agentic_order_guard.py`, trade
approvals), not prose-only; the `hmm_regime` veto fires only in `HMM_REGIME_GATE_MODE=block`.
References to retired features (pilot follow, options pilots, follow/portfolio widgets,
Streamlit command center) were removed. Two new skills were distilled from recurring work
(S3 amendments 4-7; webapp flakes #1352/#1353/#1360), and `bug-hunting`/`incident-triage`
were ported into `.claude/skills`, so the parity test now covers 14 mirrored skills.

**Hooks.** `git_bash_guard.sh` let multi-line commands, `git -C dir stash`, `(git stash)`,
`a;git stash`, `commit -anm` and `commit --all` through; it now reads the whole command and
skips git global options. Four hooks treated newline-less JSON as empty input and allowed
everything. `webapp_typecheck.sh` printed errors on stdout, which Claude Code drops on a
PostToolUse exit 2. `_verify_lib.sh` had no timeout on macOS without coreutils, so the Stop
gate could outlive its hook timeout and silently not block. A new
`block_env_bash_write.sh` covers `.env` writes through Bash (redirections, tee, sed -i,
cp/mv/ln destinations, rm/truncate, dd, curl -o, wget -O, touch). The order guard and its
matcher were verified unchanged.

**VPS deploy.** Under `ProtectSystem=strict` the daemon could not write
`LOCAL_DATA_ROOT`; the nightly backup copied a DB path that no longer exists with errors
discarded; the 21:00 UTC pipeline ran at the close in EST. The cron cycle now goes through
`deploy/run_daily_pipeline.py`, which triggers the daemon (POST /run, attach on 409) when one
exists and runs standalone otherwise, so the two can no longer write the queue and DB at once.

**Clean-up.** 758 old plan/task/walkthrough files moved to `.claude/archive/` (renames only;
anything still referenced stayed). RUNBOOK's duplicate §3.19 is now §3.23 (main added its own §3.22 during this PR).

## Behaviour changes
- VPS: a daemon refusal (kill switch, auth) now skips that day's cron cycle and briefing
  instead of running standalone.
- Daily VPS pipeline 21:00 → 22:00 UTC.
- No paper or live trading defaults changed.

## Known limits
- Guards are token heuristics: `git commit -m x && ls -la` and a commit message mentioning
  `> .env` ask for approval (fail-safe). Interpreter writes (`python -c`) to `.env` are not
  caught.
- Archived files' links to each other use their old `.claude/<name>.md` paths.
- `docs/` incident records still name the operator's real checkout path (accurate history).
