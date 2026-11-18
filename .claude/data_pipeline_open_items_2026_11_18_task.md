# Task tracker — data-pipeline open items (2026-11-18, follow-up to #1185)

Plan: `.claude/data_pipeline_open_items_2026_11_18_implementation_plan.md`.
Walkthrough: `.claude/data_pipeline_open_items_2026_11_18_walkthrough.md`.

## Agents (one git worktree each)
- [x] Agent A (Sonnet) — item 1: after-close mid-session bar disclosed (`PARTIAL_BAR_ATTR`, funnel `partial_last_bars`)
- [x] Agent B (Opus) — item 2: automatic one-time scale check repairs old splices (`price_bars_scale_check`)
- [x] Agent C (Sonnet) — item 3: backtest Sahm previous-12-month window + UNRATE publication lag in signal replay

## Parent
- [x] Branch restarted from origin/main (fe48e90); plan copied to `.claude/`
- [x] Previous tracker's last two boxes ticked (on this branch, not a direct push to main)
- [x] Merge the three branches (clean); parent fixes: partial bars leave the freshness marker unstamped (26bf0ba), drift re-backfill sized to the stored span + partial mark on the repair path (fb85cf0)
- [x] Docs: known-issue docs + README rows, `docs/architecture/data-layer.md` (Agent C: fix log, `docs/signals/macro_regime.md`)
- [x] Walkthrough
- [ ] Full-diff review; `python scripts/local_ci.py --profile pr` green
- [ ] Push, draft PR, subscribe; squash-merge; fast-forward local main
- [ ] Operator: harness re-run for `macro_regime_pit` and `signal_replay_balanced_blend` (no keys here)
