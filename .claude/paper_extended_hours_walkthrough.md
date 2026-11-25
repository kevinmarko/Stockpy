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
  `ctx.context_extras[CTX_BOOK_KEY]` and passes `paper_session` + `quote_book` to
  `_execute_broker_orders` (the step itself does not prefetch: each consumer prefetches its own
  names, see Review fixes). `_clock_kwargs` hands only the shared book to the forward-test and
  module sleeves (they read a fresh clock themselves; it does NOT pass the broker step's `now` /
  `market_open`), the rule-arm step passes the book, `RuleShadowStep` passes `paper_session` + book.
- **main_pipeline** (`main_orchestrator._execute_broker_orders`): opens in regular/pre/post. In
  pre/post: prefetch held, then BUY candidates (order: see Second review fixes), BUY sized off
  the ask as a LIMIT ask x (1 + buffer) with `session`, stop rows get Price = bid (NaN without
  one), exits/stops LIMIT bid x (1 - buffer), `RiskContext.paper_session`, shared book into
  `FMPPaperBroker(quote_book=)`. No usable ask -> skipped with the book reason (after the entry
  rules, before the probe); no usable bid -> exit not sent, retried. `_gate_reason_from_result`
  maps per-symbol broker ext rejects to their `ext_*` reason.
- **Decision log** `data/entry_decision_store.py`: `session` column (`_ADDED_STRING_COLUMNS`);
  pre/post `decision_price` = ask, `price_source` `ext_ask` (the S3 arm-only entry price), set
  only for a name whose ask the book served (second review).
- **Persistence** `FMPPaperBroker._with_ext_session`: the fill's session and quote go into the
  entry snapshot (`key_indicators_json["session"/"ext_quote"]`, entry contexts only) and the
  closed trade (`exit_context_json["exit_session"/"ext_quote"]`: merged into an exit context that
  was built; a sleeve close that never builds one (`{"kind": "exit", "close_reason"}`) gets a fresh
  one with just the session; a failed build (key present, None) stays NULL = "context
  unavailable"; an opening BUY never gets one). Lead's addition: a regular
  fill whose caller knew the session (`intent.session == "regular"`, set by main_pipeline and
  every paper sleeve) is tagged `"regular"` the same way; `session=None` (manual, MCP, legacy)
  gets no key, so the UI can tell a new regular trade from an old untagged one
  (`test_regular_fill_with_known_session_is_tagged_regular`).
- **Sleeves** forward-test / module / rule-arm: `extended_quotes.resolve_paper_session(now,
  market_open)` (forward-test and module read a fresh clock: see Review fixes), LIMIT intents at the book's ask/bid with `session`, `RiskContext.paper_session`,
  names without a usable quote skipped with the book reason; reports carry `paper_session`.
  Once-per-session state stays keyed by ET date (first tradable cycle may be 04:00 pre-market).
  Rule arms: exits/stops on bid rows; the wall-clock re-check requires the cycle's own session.
- **Shadow** `run_rule_shadow(paper_session=, quote_book=, main_ext_quotes=)`: runs in pre/post,
  open legs priced at the bid, unpriced legs held (`ext_unpriced`), so after-hours main entries
  get legs; legs on main_pipeline-held names use main's decision-time bids (second review).
- **S3 outage rule** `entry_rule_arms.cycle_block_reason`: >= 2 symbols with
  `ext_fetch_failed`/`ext_fmp_unavailable` -> `live:ext_quote_outage`; other ext reasons per symbol.
- **Docs**: CLAUDE.md/AGENTS.md daemon-step line, `docs/architecture/execution.md`, S2 and S3
  amendments ("extended-hours sessions"), `docs/RUNBOOK.md` §3.22, settings census regenerated.
- **Tests**: `tests/test_execute_broker_orders_extended.py`,
  `tests/test_paper_extended_sessions_sleeves.py`, `tests/test_rule_shadow_extended_main_quotes.py`,
  additions to `tests/test_fmp_paper_broker_extended.py`; `tests/test_execute_broker_orders.py` now pins the
  session clock too (no wall-clock dependence).

## Review fixes (bottleneck + correctness reviews of 66213b631)
- **Bounded prefetch**: one prefetch per consumer, in priority order (main_pipeline: its held
  names, then its sizable BUY candidates; since the second review no sleeve-held names, each
  sleeve prefetches its own), then memo-only reads (`peek`,
  `extended_quotes.prefetch_then_peek`); no BUY prefetch while a rule withholds every BUY or for
  a Kelly-0 / no-probe row (names a cap/run-up/cooldown will skip stay: the S3 arms need their
  ask); `prefetch(may_continue=)` stops an abandoned cycle's FMP calls; the step-level held
  prefetch is gone (it ran before the broker gates and opened a store per cycle); book stats
  (fetches, refetches, symbols, reasons) logged after every paper step. Each consumer keeps its
  own per-consumer cap (`prefetch_deadline_seconds`, a quarter of the step timeout, at most 120 s,
  fresh memo hits are free) and, since the second review, all of them also share one cycle budget.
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

## Second review fixes (refetch budget, cycle budget, wait caps)
- **Cycle quote budget**: `ExtendedQuoteBook(cycle_budget_seconds=)` (the step passes
  `PAPER_EXT_CYCLE_QUOTE_BUDGET_SECONDS`, 240) records one absolute monotonic deadline at
  construction. `prefetch_deadline_seconds(book)` = `min(per-consumer cap, book.cycle_remaining_seconds())`,
  floored at 0.0 (no book / no budget = the per-consumer value); `prefetch` also clamps itself to
  it. A prefetch with deadline 0 fetches nothing and marks unmemoized symbols `ext_prefetch_deadline`.
  The module, rule-arm and forward-test sleeves pass the book (`prefetch_then_peek` does it for
  forward-test/module).
- **Refetch rules** (`_refetch_ok`): a refetch inside a deadline-bounded `prefetch` no longer
  counts against `max_refetches` (before, one refetch per symbol per cycle was shared by every
  consumer, so by the module / rule-arm step an aged quote was `ext_stale_quote`: exits held an
  hour, S3 arm entries dropped); the cap stays only on the unbounded `get` path (fresh exits, the
  broker's per-fill read). Either path skips a refetch when the symbol's last fetch (success or
  failure) is under `min(60 s, max_age / 2)` old, or when the quote's own age at its last fetch was
  already over `max_age / 2` (an illiquid name returns the same print). Test: prefetches at t+0,
  t+330 and t+660 each get a fresh quote.
- **`get(wait_seconds=)`**: a wall-clock cap on a `get` that needs the network (the fetch finishes
  in a daemon thread and still memoizes). The broker's per-fill read uses
  `FILL_QUOTE_WAIT_SECONDS` (30 s) and rejects with `ext_get_timeout`; `fresh_exit_limit` uses
  `FRESH_EXIT_WAIT_SECONDS` (20 s) and, on a timeout, falls back to the book's memoized quote only
  if it is still within the age limit (`peek`), else returns the book's reason. Never a guessed price.
- **Forward-test across the close**: the run re-reads the session right before every order (run
  start + monotonic elapsed) and uses that wall time as `RiskContext.timestamp`; a changed session
  skips the order with `ext_session_ended` (never a regular MARKET after 16:00).
- **One clock fallback** `extended_quotes.paper_session_or_regular`: used by the forward-test,
  module and rule-arm sleeves, same rule as main and the broker step (a raising `paper_session`
  -> "regular" when the market is open, else closed). The forward-test / module call runs in
  `asyncio.to_thread` (it can reach FMP market hours).
- **Bounds**: `PAPER_EXT_LIMIT_BUFFER_BPS` and `PAPER_EXT_EXIT_LIMIT_BUFFER_BPS` are `0 <= x <= 500`
  (10000 bps would make a SELL limit <= 0).
- **main_pipeline's prefetch order**: its held names, then its BUY candidates sorted by Kelly
  Target, then Score (both descending), then symbol, so a deadline cut drops the weakest BUYs; no
  sleeve-held names (each sleeve prefetches its own when it runs). Held names that come back
  `ext_fetch_failed` get one bounded second pass (within what is left of main's deadline and the
  cycle budget), so one transport blip does not hold an exit an hour; `ext_fmp_unavailable` (the
  client refused the call) and BUY candidates are not retried.
- **Honest ext decision price**: in pre/post the entry-decision `decision_price` (and
  `price_source` `ext_ask`) is set only for a name whose ask the book served. A BUY never priced
  (every BUY withheld by a rule, a Kelly-0 row with no probe, no usable ask) has none, never the
  stale dashboard close labelled as an ask; the S3 arms open nothing on it.
- **Shadow uses main's bids**: `_execute_broker_orders(ext_quotes_out=)` copies main_pipeline's
  decision-time quotes (`{"session", "bids", "reasons", "not_sent"}`) to
  `ctx.context_extras["main_ext_quotes"]`; `RuleShadowStep` passes them as
  `run_rule_shadow(main_ext_quotes=)` (used only when the session matches). Legs on main-held
  names are priced from them via `_MainDecisionQuotes` (memo only, never refetched, so arm A exits
  where main_pipeline did; an exit main could not send or that was not marketable holds the legs
  too; `summary["ext_main_priced"]`); only the other leg symbols are prefetched from the book.
  Test: `tests/test_rule_shadow_extended_main_quotes.py`.
- **Sleeve closes tagged** (integrator): with "merge only into a built exit context", forward-test
  / module closes (`{"kind": "exit", "close_reason"}`, no `exit_context_json` key) lost their
  `exit_session`. `_with_ext_session` now gives such an exit a fresh exit context with just the
  session; a failed build (key present, None) still stays NULL.

## Changed defaults (say so in the PR)
- Paper trades in pre/post sessions (always on): main_pipeline, every sleeve, the shadow.
- `PAPER_EXT_EXIT_LIMIT_BUFFER_BPS` = 50 (new).
- `PAPER_EXT_CYCLE_QUOTE_BUDGET_SECONDS` = 240 (new; paper only, in `ALLOWED_KEYS`).
- Start-of-day equity: the paper day now starts at the first tradable cycle, usually 04:00 ET
  pre-market, so the daily-loss limit is measured from that cycle's prior-close marks and
  includes the overnight / pre-market gap.
- Regular fills by main_pipeline and the sleeves are tagged `session`/`exit_session` "regular".

## Disclosed limits (unchanged from the plan)
Marks still use `/quote` outside RTH; forward returns stay close-to-close; aftermarket size
units unverified (no size cap).
