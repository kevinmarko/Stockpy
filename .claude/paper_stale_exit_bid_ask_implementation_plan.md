# Paper stale-quote → bid/ask fallback: implementation plan

Branch `paper-stale-exit-bid-ask`. Operator-approved brief (coordinating session, 2026-11-25);
follow-up to `docs/known_issues/paper_stale_quote_reject_log_spam_2026_11.md` (#1430).

## Problem

`FMPPaperBroker.submit_order` rejects a regular-hours fill when the FMP `/quote` is older than
`PAPER_FILL_MAX_QUOTE_AGE_SECONDS` (900 s) or of unknown age. On 2026-11-21..25 `sell CRAC` was
rejected 8 times in one day (FMP quote 3.7–5.2 h old), so a paper exit was stuck all day, and
NTDOY buys were rejected at 902–993 s.

## Design

1. **Broker fallback** (`execution/fmp_paper_broker.py`, stale-quote block only). When the FMP
   quote is stale or of unknown age, ask the broker's injected `ExtendedQuoteBook` for the
   symbol (`book.get`, bounded by `FILL_QUOTE_WAIT_SECONDS`):
   - usable only when the book itself calls it fresh (its own age / spread / crossed rules)
     AND its own timestamp is within `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` (the same rule as FMP);
   - SELL fills at the bid, BUY at the ask; MARKET and regular LIMIT orders alike — for a LIMIT
     the existing marketability check runs against that bid/ask, so the limit bounds the fill
     and never sets it;
   - cost model applied once with `spread_paid=True` (the extended-hours path's rule: the half
     spread and market slippage are 0 because the fill already crossed the real spread;
     commission/SEC/TAF unchanged);
   - an entry (an order that does not reduce a held position) is also bounded by a drift check:
     the book price may differ from the stale FMP price it was sized on by at most
     `_BID_ASK_FALLBACK_MAX_ENTRY_DRIFT_BPS` (100 bps), else it is rejected as today. Exits are
     not drift-bounded (they reduce risk);
   - no book, no fresh quote, a raising book, a bad quote → the yfinance fallback (unchanged,
     opt-in, reducing orders only) and then the same stale-quote rejection as today.
   - The fill records its source: `OrderResult.quote_context = {"price_source":
     "bid_ask_fallback", bid, ask, sizes, quote_ts, quote_age_s, spread_bps, fill_side,
     fmp_quote_age_s, fmp_stale_reason}`, and the same dict goes into the ledger's entry snapshot
     (`key_indicators_json["fill_price_source"/"fallback_quote"]`) / exit context
     (`exit_context_json[...]`). `paper_orders.order_kind` is NOT touched (it drives the
     pre/post session classification in `pilots/paper_sessions.py`).
   - Extended-hours (pre/post) intents never read FMP `/quote`; they already price off the book.
     Unchanged.
2. **#1430 telemetry**: new `stale_quote_rejects.clear(symbol, side)`; a fallback fill clears the
   session's reject entry for that symbol/side, so `paper_stuck_exits` no longer lists it, and
   a fallback fill never records a reject.
3. **Wiring**: today the cycle's book exists only in pre/post. Build it in the regular session too
   (`pipeline/production_steps.py::_record_broker_clock`) and pass whatever book the caller holds
   to `FMPPaperBroker` in every session (`main_orchestrator._execute_broker_orders`, module /
   forward-test / rule-arm sleeves). Every other book consumer is already gated on the
   extended session, so the regular path gains only the fallback. Callers with no book in the
   regular session (manual/MCP) keep rejecting.

## Off-limits

Robinhood queue, agentic modules, risk-gate/kill-switch, `DANGEROUS_KEYS`, real-money defaults,
`cost_model.py` and the fill-quantity logic (another worker).

## Verification

- New `tests/test_fmp_paper_broker_stale_bid_ask_fallback.py` (before/after fixtures: stuck SELL
  fills at the bid; BUY with a 950 s quote fills at the ask; no fresh book → rejected; LIMIT
  bounds; cost model once; entry drift bound; telemetry clear; extended path unchanged).
- Every test importing `fmp_paper_broker` / `extended_quotes`, plus the stale-reject tests.
- `.venv/bin/python scripts/local_ci.py --profile quick`.

## Documentation

`docs/architecture/execution.md`, `docs/known_issues/paper_stale_quote_reject_log_spam_2026_11.md`
("follow-up fixed"), CLAUDE.md runtime line ("stale quotes rejected") if wording needs it.
