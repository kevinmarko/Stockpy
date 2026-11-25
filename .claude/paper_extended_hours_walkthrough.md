# Extended-hours paper trading — walkthrough

## PR-1 (plumbing, inert)
Nothing in production sets `OrderIntent.session` or `RiskContext.paper_session`, so trading is unchanged.
- **Clock** `shared/market_hours.py`: `paper_session`, `paper_session_window`, `nyse_early_close`,
  `is_nyse_trading_day` (cached calendar). Unknown calendar or a regular-hours "closed" reading inside
  09:30–16:00 → None (no trading).
- **Quotes** `execution/extended_quotes.py`: `ExtendedQuoteBook` over `fmp_client.aftermarket_quote`.
  Every unusable quote has a reason; nothing falls back to `/quote`.
- **Broker** `execution/fmp_paper_broker.py::_extended_fill_price`: LIMIT only, ask/bid fills bounded by
  the limit, shared book required, setting + wall-clock session checked; regular path byte-identical
  apart from indentation.
- **Costs** `TieredCostModel.calculate_cost(spread_paid=True)`: no modelled spread/slippage; fees kept.
- **Risk gate**: paper-only extended pass; the Robinhood queue never sets `paper_session`.
- **Settings** (no on/off switch: always on for paper, operator 2026-11-25): `PAPER_EXT_MAX_SPREAD_BPS` (75),
  `PAPER_EXT_LIMIT_BUFFER_BPS` (10), `PAPER_EXT_MAX_QUOTE_AGE_SECONDS` (300).

## Review
Wave 1: Fable (design/maths), honesty auditor, regular-path equivalence (cost model identical over
2,880 input combinations). All findings fixed in commit 10fa16d18.
Wave 2: Fable re-review, honesty re-audit, a 16-thread stress test of the book and the calendar (no
bugs). Fixes: no network I/O in the risk gate (offline calendar), one age-only refetch of a memoized
quote, machine-readable `reject_reason` codes, `prefetch(not_before=)` with a hard lock timeout,
`FMPRequestSkipped` → `ext_fmp_unavailable` (no attempt spent), post-fetch quote age and session-end
check, richer `quote_context`, an atomic market-open cache, negative sizes rejected.

## PR-2 (wiring: turns it on for paper)
- **One clock, one book per cycle** `pipeline/production_steps.py::_record_broker_market_clock`:
  `{"at", "open", "session"}`; in pre/post it creates the cycle's `ExtendedQuoteBook` in
  `ctx.context_extras[CTX_BOOK_KEY]`. `BrokerExecutionStep` prefetches every held paper symbol
  (all strategies) and passes `paper_session` + `quote_book` to `_execute_broker_orders`;
  `_clock_kwargs` hands the same `now` / `market_open` / book to the forward-test and module
  sleeves, the rule-arm step passes the book, `RuleShadowStep` passes `paper_session` + book.
- **main_pipeline** (`main_orchestrator._execute_broker_orders`): opens in regular/pre/post. In
  pre/post: prefetch held + BUY candidates (deadline `prefetch_deadline_seconds`), BUY sized off
  the ask as a LIMIT ask x (1 + buffer) with `session`, stop rows get Price = bid (NaN without
  one), exits/stops LIMIT bid x (1 - buffer), `RiskContext.paper_session`, shared book into
  `FMPPaperBroker(quote_book=)`. No usable ask -> skipped with the book reason (after the entry
  rules, before the probe); no usable bid -> exit not sent, retried. `_gate_reason_from_result`
  maps per-symbol broker ext rejects to their `ext_*` reason.
- **Decision log** `data/entry_decision_store.py`: `session` column (`_ADDED_STRING_COLUMNS`);
  pre/post `decision_price` = ask, `price_source` `ext_ask` (the S3 arm-only entry price).
- **Persistence** `FMPPaperBroker._with_ext_session`: the fill's session and quote go into the
  entry snapshot (`key_indicators_json["session"/"ext_quote"]`, entry contexts only) and the
  closed trade (`exit_context_json["exit_session"/"ext_quote"]`). Lead's addition: a regular
  fill whose caller knew the session (`intent.session == "regular"`, set by main_pipeline and
  every paper sleeve) is tagged `"regular"` the same way; `session=None` (manual, MCP, legacy)
  gets no key, so the UI can tell a new regular trade from an old untagged one
  (`test_regular_fill_with_known_session_is_tagged_regular`).
- **Sleeves** forward-test / module / rule-arm: `extended_quotes.resolve_paper_session(now,
  market_open)` (forward-test and module read a fresh clock: see Review fixes), LIMIT intents at the book's ask/bid with `session`, `RiskContext.paper_session`,
  names without a usable quote skipped with the book reason; reports carry `paper_session`.
  Once-per-session state stays keyed by ET date (first tradable cycle may be 04:00 pre-market).
  Rule arms: exits/stops on bid rows; the wall-clock re-check requires the cycle's own session.
- **Shadow** `run_rule_shadow(paper_session=, quote_book=)`: runs in pre/post, open legs priced
  at the bid, unpriced legs held (`ext_unpriced`), so after-hours main entries get legs.
- **S3 outage rule** `entry_rule_arms.cycle_block_reason`: >= 2 symbols with
  `ext_fetch_failed`/`ext_fmp_unavailable` -> `live:ext_quote_outage`; other ext reasons per symbol.
- **Docs**: CLAUDE.md/AGENTS.md daemon-step line, `docs/architecture/execution.md`, S2 and S3
  amendments ("extended-hours sessions"), `docs/RUNBOOK.md` §3.22, settings census regenerated.
- **Tests**: `tests/test_execute_broker_orders_extended.py`,
  `tests/test_paper_extended_sessions_sleeves.py`, additions to
  `tests/test_fmp_paper_broker_extended.py`; `tests/test_execute_broker_orders.py` now pins the
  session clock too (no wall-clock dependence).

## Review fixes (bottleneck + correctness reviews of 66213b631)
- **Bounded prefetch**: one prefetch per consumer, in priority order (main_pipeline held, its
  sizable BUY candidates, then sleeve-held), then memo-only reads (`peek`,
  `extended_quotes.prefetch_then_peek`); no BUY prefetch while a rule withholds every BUY or for
  a Kelly-0 / no-probe row (names a cap/run-up/cooldown will skip stay: the S3 arms need their
  ask); `prefetch(may_continue=)` stops an abandoned cycle's FMP calls; the step-level held
  prefetch is gone (it ran before the broker gates and opened a store per cycle); book stats
  (fetches, refetches, symbols, reasons) logged after every paper step. Not done: one absolute
  deadline shared by every caller, because main_pipeline's paced order loop can take minutes and
  would starve the sleeves; each consumer has its own `prefetch_deadline_seconds` instead, and
  fresh memo hits are free.
- **Exits on a gap**: every extended exit / stop is re-priced from a FRESH `book.get` right
  before submission (`fresh_exit_limit`) with the wider `PAPER_EXT_EXIT_LIMIT_BUFFER_BPS` (50,
  new setting, paper only, `ALLOWED_KEYS`); the fill stays at the bid, bounded by the limit;
  `ext_not_marketable` on exits is counted and logged separately.
- **Fresh clock for sleeves**: `_clock_kwargs` hands only the shared book; the forward-test and
  module sleeves read the clock themselves, so a sleeve started after 16:00 never sends a
  regular order on the broker step's "15:59" reading. Rule-arm sleeves keep the broker clock for
  the candidates' session but re-check the wall-clock session (must be the same) at start and
  before every order. The shadow places no orders and keeps the broker clock (same session as the
  orders it mirrors).
- **Clock failure**: `paper_session` raising falls back to the regular reading ("regular" when
  open, else closed), in the broker step and in `_execute_broker_orders`.
- **Decision-log reasons**: broker `ext_wrong_session` -> `ext_session_ended` (cycle-wide for the
  S3 arms); the probe runs before the extended-hours skip, so a BUY the probe refuses keeps the
  probe's reason (a probe weight given to a BUY then skipped for its quote is returned).

## Changed defaults (say so in the PR)
- Paper trades in pre/post sessions (always on): main_pipeline, every sleeve, the shadow.
- `PAPER_EXT_EXIT_LIMIT_BUFFER_BPS` = 50 (new).
- Start-of-day equity: the paper day now starts at the first tradable cycle, usually 04:00 ET
  pre-market, so the daily-loss limit is measured from that cycle's prior-close marks and
  includes the overnight / pre-market gap.
- Regular fills by main_pipeline and the sleeves are tagged `session`/`exit_session` "regular".

## Disclosed limits (unchanged from the plan)
Marks still use `/quote` outside RTH; forward returns stay close-to-close; aftermarket size
units unverified (no size cap).
