# Paper stale-quote reject hygiene: implementation plan (backlog D5)

The coordinating session's brief was approved as the plan (no plan mode).

## Goal
This change touches logging and telemetry only; which orders fill or reject is unchanged.
1. Log a repeated stale-quote reject for the same (symbol, side) at ERROR the first time in an
   ET session and at INFO with a running count after that. The state is thread-safe, bounded
   and keyed by the session date.
2. Surface "stuck exits" in existing paper telemetry: open `main_pipeline` positions whose SELL
   was rejected for a stale quote this session, with the quote age and the reject count.

## Design
- `execution/stale_quote_rejects.py` holds a module dict `{(et_session_date, SYMBOL, side): entry}`
  behind one lock. Entries are replaced, never mutated in place, so the test-suite container
  restore stays exact. A new session drops the old session's keys, and the dict is capped at
  `_MAX_ENTRIES`=1000. It exposes `record`, `count`, `session_rejects`, `stuck_exits` and `reset`.
- `execution/fmp_paper_broker.py` calls `record(...)` at the stale reject, with the measured
  `quote_age` (None if unknown). Its WARNING becomes INFO on a repeat.
- `execution/order_manager.py`: for a result whose message starts with `Stale quote` and whose
  count is >1, the "Order not accepted" line is logged at INFO with `#N this session`.
- `main_orchestrator.py`: a new top-level snapshot field `paper_stuck_exits`, filled by
  `_paper_stuck_exits_for_snapshot()` (`[]` none, `None` unreadable). It is pinned
  orchestrator-only in `tests/test_state_snapshot_parity.py`.
- The tally is registered `RESETTABLE` in `tests/_process_global_caches.py`.

## Out of scope / off-limits
- Pricing a stale exit off the ExtendedQuoteBook bid/ask: it changes fills. Written up as a
  PR proposal.
- The Robinhood queue, the risk_gate decisions, the kill switch, DANGEROUS_KEYS, and real-money
  defaults are not touched.

## Tests
- New: `tests/test_fmp_paper_broker_stale_quote_reject_hygiene.py`, run both before and after
  the fix.
- Existing: `test_fmp_paper_broker*.py`, `test_order_manager_*.py`,
  `test_state_snapshot_parity.py` and `test_process_global_cache_isolation.py`.
- Gate: `scripts/local_ci.py --profile quick`.

## Documentation step
- `docs/known_issues/paper_stale_quote_reject_log_spam_2026_11.md` plus a README row.
- A bullet for the new module in `docs/architecture/execution.md`.
- CLAUDE.md is unchanged: no rule changed.
