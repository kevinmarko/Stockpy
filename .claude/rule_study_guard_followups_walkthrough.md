# rule-study-guard-followups: walkthrough

Follow-ups to #1439, which disclosed two open items.

1. **Rule Tests UI**: #1452 (another session) already shows `guard_blocked_per_arm` on the S2 table.
   Nothing to do.
2. **V3X replay** (`validation/paper_rules_replay.py`): it counted every guard skip but not which ones
   mattered. Now `stop_guard_blocked_days` / `stop_guard_blocked_positions` count the low-side blocks of
   a stop that would have fired (the same definition as `rule_shadow.guard_blocked_stop`), and each
   trade and open-at-end row carries `guard_blocked_days` / `guard_min_price_ratio`. The tail
   attribution's sensitivity rows pass `stop_guard_blocked_positions` through.

**Simulation unchanged.** The new code only reads values the stop branch already had and writes
disclosure fields. A parity script ran every variant on 12 random markets with crashes below half,
against an `origin/main` worktree: 120 runs, 0 differences in returns, trade P&L or existing counters.
12 runs recorded blocks, and `origin/main` produced none of the new keys.

Tests: `tests/test_paper_rules_replay.py::TestGuardBlockedStopDisclosure` (4 tests, all failed before).
