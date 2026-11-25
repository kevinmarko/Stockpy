# Extended-hours stops on thin names — walkthrough

Operator, 2026-11-25: "fix the after-hours stop gap for thin names".

## What was wrong

The first after-hours session (16:00–16:42 ET) placed no orders. In each cycle only
4–5 of main_pipeline's 21 held names had a fill-usable aftermarket bid; the rest logged
`ATR stop not evaluated for SYM: price_unavailable` (CRAI, DINO, DIV, FIX, KNSL, MFIN,
MPC, PBF, PK, PSX, RNR, SHEL, VLO, WTM). A sample at 17:31 ET of FMP `aftermarket-quote`
for all 21 held names:

- 11 names had a real current-session quote whose timestamp was 15–48 min old: thin
  names' after-hours quotes stand unchanged for long stretches, so they failed the
  300 s fill age (`PAPER_EXT_MAX_QUOTE_AGE_SECONDS`).
- FIX 87, VLO 108, DINO 227, SHEL 278 bps were recent enough but wider than the 75 bps
  cap (`PAPER_EXT_MAX_SPREAD_BPS`), a cap set for entries that also blocked exits.
- `aftermarket-trade` returned no prints for any of them, so a last-trade price was not
  an option.

Without a price the stop was never judged, so a thin name could fall through its stop
after hours with nothing logged except `price_unavailable`.

## The fix (paper only, every paper path alike)

1. **Exit spread cap.** An order that reduces a held position may fill against a
   spread up to `PAPER_EXT_EXIT_MAX_SPREAD_BPS` (300; never below the 75 bps entry
   cap). The fill is still at the real bid, and the age limit is unchanged. These use
   it:
   - `ExtendedQuoteBook.get/peek(exit=True)` re-judges, from the memo only, a quote
     rejected only for its spread;
   - `fresh_exit_limit`;
   - `ext_price_rows(exit=True)`;
   - `FMPPaperBroker._extended_fill_price`, but only when `_reduces_existing_position`
     is true (it records `quote_context["exit_spread_cap"]`).

   Entries, adds and flips keep 75.
2. **Stop check (detection only).** `ExtendedQuoteBook.peek_stop_check` judges the
   memoized quote under `PAPER_EXT_STOP_CHECK_MAX_AGE_SECONDS` (7200, still printed in
   the current session) and `PAPER_EXT_STOP_CHECK_MAX_SPREAD_BPS` (500). It is never
   tighter than the fill caps and never fetches. `ext_price_rows(stop_check=True)`
   adds `Price_Stop_Check` and `Stop_Check_Quote`.
   - main_pipeline (`_execute_broker_orders`) and the rule-arm sleeves (`_exit_for`)
     judge a stop on that bid when no fill bid exists.
   - The stop is SENT only with a fresh fill-usable bid from `fresh_exit_limit` at
     submission (the rule-arm path now always asks, and remembers a failure per symbol
     for the rest of the exit loop).
   - Otherwise it is logged not-sent at INFO and re-checked next cycle. The stop-check
     bid never prices an order.
3. **Shadow ledger.**
   - main_pipeline records a stop it sent on a submission bid in
     `ext_quotes_out["sent_bids"]`, and `_MainDecisionQuotes` reads it; a not-sent exit
     still wins.
   - Open legs are priced with the exit cap.
   - The shadow does not use the stop check itself, because a virtual exit needs a
     fill-usable price. This is disclosed in the S2 amendment.

## Disclosed limit

At submission a stop judged on its stop-check bid gets ONE forced refresh of its quote (`fresh_exit_limit(force_refresh=True)`, once per symbol per cycle book); it is sent only if that current print is fill-usable AND its bid is still at or below the stop level (else `stop_not_confirmed`, held). Disclosed limit: a thin name whose quote keeps standing unchanged past the 300 s fill age is judged and logged every cycle but not sent until a fresh print or the open; filling against an old standing quote is an operator fill-realism decision, not made here. Module-sleeve closes also read held bids with the exit cap. Found by the pipeline test-writer (finding 1).

## Studies

- S3: an exit change applied identically to every arm's sleeve and to live (amendment
  2026-11-25, thin-name stops).
- S2: live gains stop-check detection; the shadow's arms share live's submission bid
  and the exit cap; there is one disclosed asymmetry (amendment).
- No arm, metric, read point or threshold changed.

## Defaults changed

None of the existing defaults changed. Three new paper-only settings ship on:

| Setting | Default |
|---|---|
| `PAPER_EXT_EXIT_MAX_SPREAD_BPS` | 300 |
| `PAPER_EXT_STOP_CHECK_MAX_AGE_SECONDS` | 7200 |
| `PAPER_EXT_STOP_CHECK_MAX_SPREAD_BPS` | 500 |

## Reviews

Two independent reviews: correctness (Opus) and efficiency/concurrency (Sonnet). The
efficiency review found serial 20 s waits per sleeve on a hung symbol in the rule-arm
exit loop; fixed by remembering the failure per symbol for the rest of that loop.

## Tests

- `tests/test_ext_hours_thin_name_stops.py`: book, broker and shadow units.
- `tests/test_ext_hours_thin_name_stops_pipeline.py`: `_execute_broker_orders` and the
  rule-arm sleeves.
- Every existing extended-hours, broker, orchestrator, sleeve and shadow test still
  passes.

## Follow-up: old-quote stop exits (operator, 2026-11-25: "Allow old-quote exits")

After #1466, a triggered stop on a quote that stood unchanged past 300 s was still not sent; the operator chose to let it fill.
- `PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED` (on) switches it.
- `ExtendedQuoteBook.peek_stop_exit` reads the session's standing quote: memo only, up to the stop-check age, within the 300 bps exit cap.
- `fresh_exit_limit(old_quote_ok=True)` falls back to it after the forced refresh.
- `OrderIntent.ext_old_quote_exit` is set on ATR-stop intents only.
- The broker uses the fallback only for a flagged order that reduces a held position, at the bid; the fill records `quote_context["old_quote_exit"]`.
- Main_pipeline and the rule-arm sleeves use it, and the shadow mirrors live's sells through `sent_bids`.
- The shadow ledger's unpriced legs judge their ATR stop on the same standing quote (signal exits never; a name main held with its exit not sent stays held).
- Disclosed: the fill can be far larger than the displayed bid size (`qty_over_touch_size`).

### Reviews of the follow-up
- Correctness (Opus): (1) a failed forced refresh made live hold while the rule arms, reading the memo later, sold: the fallback now applies whatever the refresh's outcome, in `fresh_exit_limit` and the broker; (2) the shadow's own legs had no old-quote stops (S2 tighter/looser arms): added; (3) a stop triggered on a fill-usable prefetch bid skipped the stop-level re-check: every extended stop now gets it; (4) setting wording fixed.
- Efficiency (Sonnet): no new vendor calls or blocking; `_reduces_existing_position` now read once per order; `_old_ok` bound once; an unused fixture argument removed; gap tests added (flagged BUY, spread past the exit cap).
