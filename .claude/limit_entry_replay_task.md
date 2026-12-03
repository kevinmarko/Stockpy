# Limit-entry replay: task tracker

- [x] Read the draft limit-price study plan and its REDESIGN review
- [x] Worktree `limit-entry-replay` from `origin/main`
- [x] Survey signal sources: `entry_decisions`, `paper_orders`, `paper_entry_snapshots`, `rule_shadow_legs`
- [x] Confirm no intraday bars are stored (`price_bars` daily only; FMP intraday never persisted)
- [x] `scripts/replay_limit_entries.py`: sources + coverage, ATR0 before the decision day, arms,
      daily-bar fill rule, expiry at the last session's close, costs, shortfall stats, forward returns,
      markdown + JSON output, CLI, read-only engines
- [x] `tests/test_replay_limit_entries.py`: fill rule, shortfall, perturbation, gaps, read-only, CLI
- [x] Docs: `docs/experiments/limit_entry_replay.md`, README pre-read row, `docs/architecture/testing.md`
- [x] Run the script in the container (empty DB: "no signals" with a reason)
- [x] Gate: targeted tests, guard tests, `make local-ci ARGS="--profile quick"`
- [x] Commit, push, draft PR (not merged)
