# Paper stale-quote rejects: one ERROR per cycle, and stuck exits nobody could see (2026-11)

**Status: Fixed (logging and telemetry only, 2026-11-25).** Which orders fill or
reject is unchanged. Branch `paper-stale-quote-reject-hygiene` (backlog item D5).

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

## Follow-up: stale exits priced off the quote book (2026-11-25)

The proposal from this PR was built in `paper-stale-exit-quote-book-pricing`
(`PAPER_FILL_STALE_EXIT_QUOTE_BOOK_ENABLED`, default on, paper only). A
position-reducing regular-hours order whose FMP `/quote` is stale is now filled
at the real bid (SELL) / ask (BUY to cover) of an `ExtendedQuoteBook`, when that
quote passes the book's rules and `PAPER_FILL_MAX_QUOTE_AGE_SECONDS`. When it
cannot, the reject stays and its reason names the book's verdict
(`...; quote book: ext_stale_quote`), which `paper_stuck_exits` shows. See
`docs/known_issues/fmp_quote_frozen_paper_close_rejected_2026_11_16.md`
("Added 2026-11-25").

## Limits

The tally is per process: it lives in the daemon, which both trades and writes
the snapshot. A daemon restart starts the count over, so after a restart the
first repeat logs at ERROR once more.
