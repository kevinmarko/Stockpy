# Task tracker — data-pipeline open items (2026-11-18, follow-up to #1185)

Plan: `.claude/data_pipeline_open_items_2026_11_18_implementation_plan.md`.
Walkthrough: `.claude/data_pipeline_open_items_2026_11_18_walkthrough.md`.

## Agents (one git worktree each)
- [ ] Agent A (Sonnet) — item 1: after-close mid-session bar disclosed (`PARTIAL_BAR_ATTR`, funnel `partial_last_bars`)
- [ ] Agent B (Opus) — item 2: automatic one-time scale check repairs old splices (`price_bars_scale_check`)
- [ ] Agent C (Sonnet) — item 3: backtest Sahm previous-12-month window + UNRATE publication lag in signal replay

## Parent
- [x] Branch restarted from origin/main (fe48e90); plan copied to `.claude/`
- [x] Previous tracker's last two boxes ticked (on this branch, not a direct push to main)
- [ ] Merge the three branches
- [ ] Docs: known-issue docs, `docs/architecture/data-layer.md`
- [ ] Walkthrough
- [ ] Full-diff review; `python scripts/local_ci.py --profile pr` green
- [ ] Push, draft PR, subscribe; squash-merge; fast-forward local main
