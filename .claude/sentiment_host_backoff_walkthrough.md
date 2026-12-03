# Sentiment host backoff: walkthrough

## What changed
- `data/sentiment_sources.py`: `_backoff_cooldown_seconds`; GDELT `_gdelt_cooldown_trips` /
  `_gdelt_probe_in_flight` with `_gdelt_claim_probe` / `_gdelt_release_probe`, `_gdelt_get` split into
  admission plus `_gdelt_get_admitted`, `_gdelt_note_failure` escalating, `_gdelt_note_success`
  restarting the count when the host is trusted; Yahoo RSS `_yahoo_rss_cooldown_trips`, probation and
  one probe slot.
- `settings.py` (+ `shared/env_io.py::ALLOWED_KEYS`): `GDELT_COOLDOWN_BACKOFF_FACTOR` 2.0,
  `GDELT_COOLDOWN_MAX_SECONDS` 21600, `YAHOO_RSS_COOLDOWN_BACKOFF_FACTOR` 2.0,
  `YAHOO_RSS_COOLDOWN_MAX_SECONDS` 21600. Defaults changed: these four ship on, so a `git pull` changes
  cooldown lengths after repeated failures (first cooldown still 300 s).
- `tests/_process_global_caches.py`: four new module-level names registered as rate-limit state.
- Docs: `docs/known_issues/sentiment_host_backoff_2026_12.md`, README row, `docs/architecture/data-layer.md`.

## Review fix (straggler over-escalation)
`_gdelt_note_failure` and `_yahoo_rss_note_status` ignored failures that arrive while the cooldown is
still open (in-flight requests from before it opened); previously each one bumped the trip count, so one
burst went 300 to 600 to 1200 in seconds. Escalation now needs a closed breaker reaching the threshold
or a failed probe after expiry. Three new tests, each failing on 5c982e5a.

## Verification
- New tests: 28 in `tests/test_sentiment_host_backoff_2026_12.py`; on origin/main 25 fail and 3 pass
  (the unit-level cases that need no new code path).
- Targeted family (new file, GDELT, Yahoo, sentiment sources/ingest, cache isolation, settings census,
  env_io, keysets, settings meta, attention): `498 passed, 2 skipped`.
- `scripts/local_ci.py --profile quick`: lint PASS 0.2s, webapp-typecheck PASS 16.3s, webapp-test PASS
  162.2s, webapp-build PASS 24.8s, bandit PASS 16.4s, ml-audit SKIPPED, ml-lookahead SKIPPED.
- Settings census/liveness artifacts are regenerated nightly on main, not in PRs, so not regenerated.

## Not verified
Seconds saved on the Mac are an estimate from the log, not a measurement. The "4-5 timeouts per cycle"
reading is, from the code, the cumulative failure count in the cooldown log line; the old breaker was
already on probation (one timeout per cycle).
