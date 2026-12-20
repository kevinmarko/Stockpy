# GDELT TLS-handshake timeout — implementation plan

**Problem.** Every GDELT request has failed since about 2026-11-23 with `Read timed out. (read
timeout=3.0)`. Measured 2026-12-20 on the Mac: GDELT's TLS handshake takes 10-12.7 s, and urllib3
applies the connect timeout (fixed 3 s) to the handshake, so no request can complete.

**Change (small, data layer only).**
1. `data/sentiment_sources.py`: `_GDELT_CONNECT_TIMEOUT_SECONDS` 3.0 → 20.0, comment with the
   measurement; docstring of `_gdelt_get`.
2. `settings.py`: `GDELT_REQUEST_TIMEOUT_SECONDS` default 5.0 → 20.0, description updated.
3. Tests: update the two pinned timeout tuples; add `TestGDELTTimeoutCoversTheHandshake`.
4. Docs: addendum in `docs/known_issues/gdelt_persistent_429_cycle_budget_2026_12.md`;
   `docs/architecture/data-layer.md` timeout line.

**Not changed.** Breaker, retries, spacing, `SENTIMENT_SOURCES` (gdelt stays out: GDELT still
returns 429 to most requests). No new setting.

**Defaults changed.** `GDELT_REQUEST_TIMEOUT_SECONDS` 5 → 20 (and the fixed connect timeout 3 → 20).

**Gate.** Targeted GDELT/sentiment/settings tests + `make local-ci ARGS="--profile quick"`.
