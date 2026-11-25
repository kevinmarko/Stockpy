# Paper stale-quote rejects: one ERROR per cycle, and stuck exits nobody could see (2026-11)

**Status: Fixed (2026-11-25).** The first fix (logging and telemetry only)
left fills unchanged; the follow-up below prices a stale order off a fresh
bid/ask. Branch `paper-stale-quote-reject-hygiene` (backlog item D5).

## Symptom

The operator's daemon log for 2026-11-21..25 had 17 paper ERRORs, most of them
the same rejection repeated every cycle:

- `sell CRAC` was rejected 8 times, with FMP quotes 3.7–5.2 hours old. That
  `main_pipeline` exit stayed stuck all day, and the only trace was the repeated
  ERROR line. Nothing in the paper telemetry said "this position cannot be closed".
- NTDOY buys were rejected at quote ages of 902–993 s against the 900 s maximum
  (`PAPER_FILL_MAX_QUOTE_AGE_SECONDS`).

## Root cause

`FMPPaperBroker.submit_order` (`execution/fmp_paper_broker.py`) rejects a fill
whose FMP quote is older than `PAPER_FILL_MAX_QUOTE_AGE_SECONDS`, or of unknown
age, when no fresh fallback price is found. That rejection is correct (CONSTRAINT
#6, fail closed). But `OrderManager.submit_order_with_idempotency`
(`execution/order_manager.py`) logged every non-accepted result at ERROR. A
symbol whose quote stays frozen is retried every cycle, so it produced one
ERROR per cycle. The repeats buried the first, useful ERROR, and nothing gave a
per-session count or put the stuck exit into a state file.

## Fix

- New `execution/stale_quote_rejects.py`: a per-ET-session tally keyed by
  `(et_session_date, SYMBOL, side)`, holding the count, the last quote age (None
  when the age is unknown, never a made-up age), the reason, the first and last
  reject times, and the strategy ids. One lock guards it. A new ET session drops
  the old session's entries, and the tally is capped at 1000 keys. Every write
  path swallows its own errors.
- `FMPPaperBroker` records each stale-quote reject there. Its own line stays a
  WARNING the first time and is INFO with the count after that.
- `OrderManager` logs a `Stale quote` result at ERROR the first time per
  (symbol, side) in a session, then at INFO with `stale-quote reject #N this
  session`. Every other non-accepted result still logs at ERROR.
- `output/state_snapshot.json` has a new top-level field, `paper_stuck_exits`.
  It lists the open `main_pipeline` long positions whose SELL was rejected for a
  stale quote this session, each with `symbol`, `reject_count`,
  `quote_age_seconds`, `reason`, `first_rejected_at` and `last_rejected_at`.
  `[]` means nothing is stuck. `null` means the positions could not be read; it
  is never a fabricated "nothing stuck". The field is pinned as orchestrator-only
  in `tests/test_state_snapshot_parity.py`.
- The tally is registered as `RESETTABLE` in `tests/_process_global_caches.py`.

Regression tests: `tests/test_fmp_paper_broker_stale_quote_reject_hygiene.py`.
5 of its 12 tests fail on `origin/main`: the ERROR→INFO level, the broker
recording, and the three snapshot-field tests.

## Follow-up fixed: stale orders priced off a fresh bid/ask (2026-11-25)

Branch `paper-stale-exit-bid-ask`. **Paper behaviour changed**: which orders
fill. When the FMP quote of a regular-session paper order is stale (or of
unknown age) and the cycle's shared `ExtendedQuoteBook` holds a FRESH bid/ask
for the symbol (the book's own rules, and its timestamp within
`PAPER_FILL_MAX_QUOTE_AGE_SECONDS`, and printed at or after today's 09:30 ET
open), `FMPPaperBroker._bid_ask_fallback` fills a SELL at the bid and a BUY at
the ask. Kill switch: `PAPER_FILL_STALE_QUOTE_BOOK_FALLBACK_ENABLED` (default
true, paper only; `.env.example`, `shared/env_io.py` `ALLOWED_KEYS`).

- the cost model runs once with `spread_paid=True` (as on the extended-hours
  path), so the real spread is not charged a second time as a modelled
  half-spread plus slippage;
- a LIMIT order is still checked against that bid/ask: the limit bounds the
  fill, never sets it;
- **entry drift bound:** an entry (an order that does not reduce a held
  position) fills this way only within 100 bps
  (`_BID_ASK_FALLBACK_MAX_ENTRY_DRIFT_BPS`) of the stale FMP price it was
  sized and risk-gated on, and the fill records `drift_bps`; past it the entry
  is rejected (`; quote book: entry_drift`). Exits are not bounded;
- **session floor:** the book is asked only for quotes printed at or after
  today's 09:30 ET regular open; on a holiday or an unknown calendar there is
  no floor, so no fill (`ext_window_unknown`);
- **reject reason:** when the book cannot rescue the order, the reason ends in
  `; quote book: <why>`, so `paper_stuck_exits` says why it is still stuck;
- the fill records `price_source: "bid_ask_fallback"` and the quote's age in
  `OrderResult.quote_context` and in the entry snapshot / exit context;
- the fill clears this session's reject entry for the (symbol, side)
  (`stale_quote_rejects.clear`), so `paper_stuck_exits` stops listing it.

No book, nothing fresh, a book that raises or a bad bid/ask: the order falls
through to the opt-in yfinance fallback and is otherwise rejected exactly as
before. Extended-hours (pre/post) orders already priced off the book and are
unchanged. To make a book available in the regular session,
`_record_broker_market_clock` now builds the cycle's book in "regular" too, and
`main_orchestrator` and the three sleeve runners pass it to the broker in every
session; every other book consumer is gated on the extended session. In the
regular session the book only fetches the symbols whose FMP quote was stale.

Not verified live: whether FMP's `/aftermarket-quote` serves a fresh bid/ask
during regular hours for a name like CRAC, whose `/quote` was frozen for
hours. If it does not, the book returns `ext_stale_quote` / `ext_no_quote` and
the order is rejected as before (fail closed). The first regular-session
cycles' `bid_ask_fallback` log lines will show which. Regression tests:
`tests/test_fmp_paper_broker_stale_bid_ask_fallback.py`. The kill switch,
session floor and reason suffix were ported from PR #1455
(`paper-stale-exit-quote-book-pricing`, exits only), closed in favour of this one.

## Note

The tally is per process: it lives in the daemon, which both trades and writes
the snapshot. A daemon restart starts the count over, so after a restart the
first repeat logs at ERROR once more.
