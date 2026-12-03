# Sentiment host backoff: task tracker

- [x] Worktree `sentiment-host-backoff` from origin/main
- [x] `_backoff_cooldown_seconds` helper
- [x] GDELT escalation + single probe in `_gdelt_get`
- [x] Yahoo RSS escalation + probation + single probe
- [x] Four settings with working defaults; `ALLOWED_KEYS`
- [x] Tests (`tests/test_sentiment_host_backoff_2026_12.py`), verified failing on origin/main first
- [x] Register module-level state in `tests/_process_global_caches.py`
- [x] Docs: known issue, README row, data-layer architecture bullet
- [x] `local_ci.py --profile quick` green (result in the walkthrough)
- [x] Push branch; no PR opened (operator decides)
