# O1 quote logging: implementation plan

**Problem.** Every SPY option snapshot on 2026-12-28 was rejected as `underlying_quote_incomplete`, and the log did
not say which of price, bid or ask was missing, so the cause could not be established the next day.

**Changes.**
1. One warning line in `execution/options_shadow.py::_fetch_snapshot` with the values Yahoo sent.
2. Rule change before any trade: `execution/options_shadow_rules.py::quote_spot` (the snapshot's own bid/ask mid)
   replaces the live last price for strike selection, delta and the near-spot snapshot check. Yahoo's option quotes
   and bid/ask are delayed while the last price is live. Picked by the coordinating session on 2026-12-29.

No reason code, stored column or setting changes.

**Docs.** Dated notes in `docs/experiments/o1_options_shadow.md`, including the measured delay of Yahoo's bid/ask
and why no live fallback source is added.

**Tests.** `tests/test_options_shadow.py::test_a_rejected_quote_logs_the_values_yahoo_sent` and, in
`tests/test_options_shadow_rules.py`, the `quote_spot` tests (all fail without the source change).
