# Agentic order guard — close the open issues (2026-11-18) — implementation plan

Follow-up to #1198 (`.claude/agentic_agent_review_2026_11_18_fixes_*`). The live check
of the guard measured what the PreToolUse hook receives: `agent_type: "rh-trader"` inside
the Trader subagent, `null` in the top-level session (where the headless coordinator
runs). Operator asked to fix the open issues. Bug/safety fixes only (feature freeze);
code constants, no settings flags.

| # | Open issue | Fix |
|---|---|---|
| 1 | The guard could not tell the coordinator from the Trader | During a cycle `place_equity_order` requires `agent_type == "rh-trader"` (or `…:rh-trader`); missing → deny `not_trader_agent` |
| 2 | `account_number` not checked against the Agentic account | The order's account must equal the single `account_number` recorded by `assemble` (verified manifest entries, `--where account_number=…`) for this run's account-scoped inputs; none / several / unverified → deny `agentic_account_unknown`; different → deny `account_not_agentic` |
| 3 | The FMP market-hours call could stall past the hook's 10 s | 4 s budget (`MARKET_CHECK_BUDGET_S`); on timeout use `shared.market_hours.offline_us_market_open` (the helper's own FMP-down fallback, extracted) |
| 4 | An unlistable `agentic/` folder or unreadable recent `cycle.json` read as "no cycle" (allow) | Deny in-scope tools with `cycle_state_unknown` |

Not fixable in code (stay disclosed): Antigravity has no PreToolUse interception; an agent
that writes both raw captures and the manifest can forge a cite source.

## Files
`execution/agentic_order_guard.py`, `shared/market_hours.py` (extract
`offline_us_market_open`), `tests/test_agentic_order_guard.py`, new
`tests/test_agentic_order_guard_open_issues_2026_11_18.py`.

## Documentation step
`docs/RUNBOOK.md` (guard denial codes), `docs/architecture/execution.md` (guard bullet),
`docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md` (identity now enforced), `CLAUDE.md`/`AGENTS.md`
(Robinhood bullet), `.claude/commands/rh-agentic-cycle.md` + `.claude/agents/rh-risk-manager.md`
if the account rule needs saying, `docs/architecture/testing.md`; walkthrough + tracker.

## Verification
`tests/test_agentic_order_guard*.py`, `tests/test_market_hours*.py`, the agentic suites,
then `make local-ci`; the live probe re-run (fake cycle + a decline and a place attempt).
