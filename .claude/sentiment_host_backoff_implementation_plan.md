# Sentiment host backoff: implementation plan

## Context
Hourly daemon cycles re-paid a GDELT read timeout and Yahoo RSS 429s every cycle because the per-host
cooldown is a fixed 300 s (see `docs/known_issues/sentiment_host_backoff_2026_12.md`). Enhancement of
existing behavior; "Everything else" tier (data ingestion), so branch `sentiment-host-backoff` and a PR.

## Design
- `_backoff_cooldown_seconds(base, factor, cap, trips)`: `base * factor**(trips-1)` capped; bad inputs
  degrade (non-finite or non-positive base = no cooldown, factor < 1 = 1, exponent bounded).
- GDELT: `_gdelt_cooldown_trips` (increments each time the cooldown opens, restarts when trusted again),
  `_gdelt_probe_in_flight` (one request on probation). `_gdelt_get` remains the single entry point and
  splits into admission + `_gdelt_get_admitted`; the probe slot is released in `finally`.
- Yahoo RSS: same trip count, probation (a 429 on the probe re-opens at once) and one probe slot.
- Process memory only: the daemon runs every cycle in-process, so no JSON file.
- Not changed: Wikimedia (`data/attention_sources.py`), first 429 already trips and 429s are fast.

## Settings (defaults on)
`GDELT_COOLDOWN_BACKOFF_FACTOR` 2.0, `GDELT_COOLDOWN_MAX_SECONDS` 21600,
`YAHOO_RSS_COOLDOWN_BACKOFF_FACTOR` 2.0, `YAHOO_RSS_COOLDOWN_MAX_SECONDS` 21600. Added to
`shared/env_io.py::ALLOWED_KEYS`. The settings census/liveness artifacts are regenerated nightly on
main, not in PRs.

## Documentation step
`docs/known_issues/sentiment_host_backoff_2026_12.md` (new) and its row at the top of
`docs/known_issues/README.md`; `docs/architecture/data-layer.md` GDELT bullet. CLAUDE.md unchanged (no
rule, command or top-level fact changed).

## Verification
`tests/test_sentiment_host_backoff_2026_12.py` (must fail on origin/main), the GDELT / Yahoo / sentiment
test family, `tests/test_process_global_cache_isolation.py`, then
`scripts/local_ci.py --profile quick`.
