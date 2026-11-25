# Agentic order guard — open issues closed (2026-11-18) — walkthrough

Plan: `.claude/agentic_order_guard_open_issues_implementation_plan.md`. Follow-up to #1198.

## What was measured first
A live probe in a cloud container (fake running cycle, a made-up-id
`decline_trade_approval` that the guard denies before Robinhood) recorded what Claude
Code puts in the PreToolUse hook input: `agent_type: "rh-trader"` from inside the
`rh-trader` subagent, and no `agent_type` from the top-level session (where the
headless coordinator runs). Fix 1 rests on that measurement.

## Fixes
1. **Identity.** During a cycle, `place_equity_order` requires `agent_type` `rh-trader`
   (or `…:rh-trader`). A missing one (top-level session) or another subagent →
   `not_trader_agent`. With no cycle running nothing changes (attended path).
2. **Account.** `_agentic_account(run_dir)` reads `inputs/.assembled.json`; for each
   account-scoped input (`portfolio.json`, `positions.json`, `open_orders.json`,
   `approvals.json`) it requires `verify_assembled` to pass, then takes the account from
   the verified raw captures' `tool_input.account_number` (and any `--where
   account_number=`). Exactly one account across them is the run's Agentic account; the
   order's `account_number` must equal it (`account_not_agentic`), and none / several /
   unverified → `agentic_account_unknown`. Reasons name files, never account numbers.
3. **Market hours.** The FMP-backed `is_us_market_open_now` runs in a daemon thread with
   `MARKET_CHECK_BUDGET_S = 4`; on timeout or error the network-free
   `shared.market_hours.offline_us_market_open` (extracted from the helper's existing
   FMP-down fallback, behavior unchanged) decides; both failing → `market_hours_unavailable`.
4. **Unknown cycle state.** `_running_cycle` denies every in-scope tool
   (`cycle_state_unknown`) when the `agentic/` folder exists but can't be listed, or a
   recent run's `cycle.json` exists but can't be read (run ids within
   `MAX_RUNNING_AGE + 2 h`, since a run id is the queue's time, not the start).

## Tests
- `tests/test_agentic_order_guard_open_issues_2026_11_18.py` (14): identity forms,
  decline denied whoever asks, attended path unchanged, other account, no / hand-edited /
  two-account inputs, several inputs for one account, account from captures without
  `--where`, unlistable folder, corrupt recent vs old `cycle.json`.
- `tests/test_agentic_order_guard.py`: the fixture now assembles the Agentic account's
  `get_portfolio` capture and `decide()` defaults to the `rh-trader` identity; the old
  "market error denies" test became fallback / both-fail / bounded-stall tests.
- End-to-end through the real shell hook (sandbox, fresh-timestamped cycle): every
  scenario as designed, including `not_trader_agent` for the top-level session and
  another subagent and `account_not_agentic` for another account.

## Still not fixable in code (disclosed)
- Antigravity has no PreToolUse interception.
- An agent that can write both `inputs/raw/` and the assemble manifest could forge an
  account-scoped input; the guard trusts verified captures.
- If the Risk Manager must hand-write an account-scoped input (`assemble` exit 2), the
  preflight still runs but every placement that cycle is denied
  (`agentic_account_unknown`) — fail closed, stated in its instructions and the runbook.

## Docs
`docs/RUNBOOK.md`, `docs/architecture/execution.md`, `docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md`,
`docs/architecture/testing.md`, `CLAUDE.md`/`AGENTS.md`, `.claude/commands/rh-agentic-cycle.md`,
`.claude/agents/rh-risk-manager.md`.
