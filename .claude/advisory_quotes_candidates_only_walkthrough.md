# Walkthrough: advisory live quotes for candidates only

Files: `settings.py` (`ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY`, default True), `pipeline/advisory_quote_set.py` (new),
`engine/advisory.py` (`live_quote` kwarg, `price_source`/`price_as_of`, `_latest_bar_close`),
`pipeline/production_steps.py` (`AdvisoryOverlayStep`: set, log line, `live_quote=False` only outside the set,
last-cycle save), `execution/queue_builder.py` (`CONTEXT_KEYS` + `price_source`/`price_as_of`),
three golden fixtures (only the two new context keys added), docs, `tests/test_advisory_quotes_candidates_only.py`.

Change from the brief (coordinator, 2026-12-01): a bar-priced rec is NOT blocked from `allow_place`; the trader and
`agentic_preflight` price from a live Robinhood quote. `price_source` is informational in the queue context.

Score invariance: `test_score_invariance_same_close_as_quote` evaluates the same inputs with quote == last bar close,
once with `live_quote=True` and once with `False`; the two Recommendations are identical except `price_source`.
Price is the only differing input, `is_stale` stays False and no partial flag is added.

Queue pin: `test_order_fields_do_not_depend_on_the_advisory_price` shows qty, target_notional, limit_price, order type,
gating and client_order_id are identical when the advisory price differs. Found: `context.decision_price` (and
`forecast_30d_pct`, `buy_range`, `sell_range`) derive from the advisory price; `agentic_preflight` reads
`decision_price` for its 3% ask-drift veto only, so a stale bar price can only over-veto a BUY (fail closed).

Defaults changed: `ADVISORY_LIVE_QUOTE_CANDIDATES_ONLY=True` (paper and advisory behaviour; no real-money switch).
Verification: brief's suites with `-n 4` green; goldens regenerated and diffed (additions only).
