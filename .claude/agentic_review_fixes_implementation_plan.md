# Agentic code-review fixes — implementation plan

Branch `agentic-review-fixes`. Source: the 2026-11-16 xhigh code review of the
Robinhood agentic work (#1155–#1157) and its webapp card (14 findings). The
operator asked for every finding to be fixed ("fix all issues found with 4
agents"); bug fixes are allowed under the feature freeze. No new settings flags.

## Work split (disjoint files, four parallel agents)

| Agent | Files | Findings |
|---|---|---|
| A — preflight | `execution/agentic_preflight.py`, `tests/test_agentic_preflight.py` | 1 quote pages, 4 daily P&L, 9 unknown-sector lockout, 10 unpriced open orders (code), 13 `--max-drift-pct` help, plus duplicate symbols across position pages |
| B — capture + holdings | `execution/agentic_inputs.py`, `execution/agentic_holdings.py` (+ `data/robinhood_portfolio.py`, `engine/advisory.py` only if needed for #11), their tests, `.claude/agents/rh-risk-manager.md`, `.claude/commands/rh-agentic-cycle.md`, `.claude/agents/rh-research-scout.md`, `.claude/agents/rh-strategy-analyst.md` | 3 cross-session/cross-account merge, 5 all-null holdings, 11 fabricated `dividends_received`, 14 atomic-write reuse (inputs), 10 doc (quote open-order symbols) |
| C — reviewer | `execution/agentic_review.py`, `tests/test_agentic_review.py`, `.claude/agents/rh-reviewer.md` | 6 partial cache treated as complete, 7 non-final states pin `since`, 14 atomic-write reuse (review) |
| D — gate + webapp | `execution/agentic_cycle.py`, `tests/test_agentic_cycle.py`, `shared/agentic_approvals.py` + its tests, `webapp/src/**` (PendingApprovalsSection, AgenticTrading, api types/mock/client) | 2 stale-pending gate deadlock, 8 approvals card never refreshes, 12 cycle-line labels / stalled cycle |

Shared docs (`docs/architecture/execution.md`, `docs/architecture/webapp-and-gui.md`,
`docs/architecture/testing.md`) are edited once, by the coordinating session, from
each agent's report — never by the agents (avoids concurrent edits).

## Decisions

- **#1** every quote parser accepts a list of page responses (`_pages`), like the other parsers.
- **#2** a `pending` approval event counts as "handled" for the gate only when recorded today (UTC); the approvals view flags older pending rows as unconfirmed instead of counting them as waiting.
- **#3** `assemble` refuses (exit 2) to merge calls of an account-scoped tool whose `account_number` differs unless `--where account_number=…` selects one; the agent docs always pass it.
- **#4** day P&L prefers the portfolio's own equity vs. its (adjusted) previous-close equity; the per-position estimate is a disclosed fallback (`daily_pnl_source`).
- **#5** `agentic_holdings save` refuses to overwrite the file when a quotes payload was given but no held symbol got a price.
- **#9** unknown-sector exposure is its own bucket; it no longer counts against every known sector.
- **#11** the Agentic position's unknown dividends are `None`, not a fabricated `0.0`, with an unchanged decision outcome.

## Documentation step

`docs/architecture/execution.md` (agentic_preflight / agentic_inputs / agentic_holdings /
agentic_review / agentic_cycle entries), `docs/architecture/webapp-and-gui.md` (card
refresh), walkthrough `.claude/agentic_review_fixes_walkthrough.md`.

## Verification

Targeted pytest for every touched module, `npm run --prefix webapp typecheck` + vitest,
a browser check of the Agentic Trading screen, then `make local-ci`; its table goes in the PR.
