# Alert commentary reused another alert's text (2026-12-10)

**Status: fixed in code (2026-12-10, branch `alert-commentary-offcycle`); live after the next daemon
restart. Old cache entries simply miss once.**

## Symptom

Since LLM commentary was switched on (2026-12-09) the second push of a same-day pair for one
symbol could carry commentary describing the first move. The log shows 15+ same-day pairs of
opposite direction, for example OKTA on 12-09 (`BUY -> HOLD` then `HOLD -> BUY`) and MPC on 11-27
(`BUY -> HOLD` then `HOLD -> SELL`).

## Root cause

`llm/commentary.py::generate_alert_commentary` built its cache key through
`llm/cache.py::make_cache_key` from provider, schema, symbol, score bucket (always 0 for alerts),
rule type and date. It did not include the trigger detail, the template text or the model. Two
alerts for the same symbol and rule on the same day therefore shared one key, and the second one
was served the first one's text. That is confident text that is false (CONSTRAINT #4).

## Fix

The alert key now carries a `variant` (the field `make_cache_key` already offers for a prompt
dimension its base key misses): a hash of the model (when the provider is Claude), the rule type,
the trigger detail and the template. The same alert twice still hits the cache; a different
alert, or the same alert on a different model, misses. Nothing to migrate.

Same change set: alert commentary uses a cheaper Haiku-tier model
(`LLM_COMMENTARY_ALERT_CLAUDE_MODEL`) and is generated and sent from a background thread
(`watch_engine.submit_watch_alerts`), so the cycle no longer waits on the LLM. In the 10:06 ET
cycle of 12-10 `agentic_queue` took 66 s for 38 alerts (about 1.7-2 s per serial call).

## Known limit

Provider status recording (`llm/status_store.py`) is shared by the alert and rationale jobs under
one "claude" status. A bad alert model would flip that shared Claude status. Not changed here.

## Pinned by

`tests/test_watch_alert_background_dispatch.py::TestCacheKey`.

## Verify after deploy

- The log has the `Watch alerts sent: N (C with commentary, ...)` summary line after a busy cycle,
  and `agentic_queue` is back to a few seconds (`cycle_profile`).
- A same-day opposite pair for one symbol shows two different commentary texts on the phone.
