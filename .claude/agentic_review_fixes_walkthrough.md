# Agentic code-review fixes — walkthrough

Plan: `.claude/agentic_review_fixes_implementation_plan.md`. Fixes the 14 findings of the
2026-11-16 xhigh review of the Robinhood agentic work (#1155–#1157), done by four parallel
agents on disjoint files, then combined, documented and verified in one session.

## What changed

| # | Finding | Fix |
|---|---|---|
| 1 | `quotes_from_mcp` dropped a list of quote pages (→ every order vetoed, holdings saved with no prices, no exits) | `_quote_pages()` accepts a list of page responses or bare `{"results":…}` payloads; a symbol on several pages keeps its freshest row (`execution/agentic_preflight.py`) |
| 2 | Cycle gate treated a stale ledger `pending` approval as handled forever (deadlock) | `handled_intent_keys` counts `pending` only when recorded today (UTC) (`execution/agentic_cycle.py`) |
| 3 | `assemble` merged other sessions' / other accounts' MCP calls | `ACCOUNT_SCOPED_TOOLS`: mixed or missing `account_number` → exit 2; `session_id` recorded and reported; agent docs pass `--where account_number=…` (`execution/agentic_inputs.py`, rh-risk-manager / rh-agentic-cycle docs) |
| 4 | Daily-loss veto mismarked today's buys | Per-position estimate splits `intraday_quantity` (today's shares vs `intraday_average_buy_price`, else `avg_cost` when wholly bought today, else the conservative `max(avg_cost, previous_close)`); a portfolio previous-close basis is used if Robinhood ever returns one (the live MCP `get_portfolio` does not — checked 2026-11-16); `limits.daily_pnl_source`, `limits.daily_pnl_intraday_known` |
| 5 | Holdings saved with all-null prices | `agentic_holdings save` exits 2 and keeps the previous file when quotes were given but no held symbol got a price |
| 6 | Reviewer treated a partial raw `orders.json` as full history | Fallback is complete only when that day's fetch was full (`_fetch_was_full`) |
| 7 | Unlisted terminal order states pinned the Reviewer's `since` forever | Reuses the preflight's `_CLOSED_ORDER_STATES` + `_order_state`; open orders older than 30 days → full fetch with a reason; `since_age_days` |
| 8 | Pending approvals card never refreshed on its own | Card auto-polls; header **Reload** re-reads without a Robinhood login; failed Refresh Data still reloads |
| 9 | Two unknown-sector holdings vetoed every BUY | Unknown-sector exposure is its own bucket |
| 10 | Unpriced open order vetoed every BUY with no hint | `limits.open_orders_unpriced`; Risk Manager quotes open-BUY symbols too and fetches open orders before quotes |
| 11 | `dividends_received=0.0` fabricated | `None` (unknown); `PortfolioPosition.dividends_received` is `Optional[float]`; advisory treats None like $0 for the decision and says "unknown" in the rationale; MCP server shows "unknown" |
| 12 | Cycle line said "manual run" for an unknown launcher and "running" for a dead cycle | "launcher unknown"; `last_cycle.stalled` → "never finished" warning |
| 13 | `--max-drift-pct` help described the old rule | Help text fixed |
| 14 | Duplicate atomic-write helpers | Kept local on purpose: the shared helper lacks temp cleanup, `default=str`, `sort_keys` and list payloads (comments say why) |

Also: a symbol repeated in a positions response now makes positions unreadable (fail closed),
and the webapp mock re-dates its fresh pending rows to today so it matches the backend's day rule.

## Verification

- Targeted pytest across every touched module (agentic preflight/inputs/holdings/review/cycle/approvals,
  advisory, robinhood portfolio, historical store, pilots API, e2e) — green.
- `npm run --prefix webapp typecheck` clean; vitest `PendingApprovalsSection.test.tsx` + `AgenticTrading.test.tsx` 42 passed.
- Browser (mock mode): Agentic Trading renders the Reload button, "2 waiting / 1 unconfirmed",
  the "Unconfirmed since Nov 7" chip; no console errors.
- `make local-ci` — table in the PR.

## Not done / follow-ups

- Realized P&L from positions sold today is still not in the day-P&L estimate (disclosed in code).
- Whether the MCP returns `intraday_average_buy_price` is unconfirmed (the Agentic account held
  nothing to inspect); without it the conservative cost basis is used.
