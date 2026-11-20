# Google Trends rate-limit phase lock — task tracker

- [x] Diagnose from the live DB (read-only MCP queries): failure reasons, per-term 7-day record, hourly pass timeline
- [x] `TrendsStore.last_attempts()` reports `rate_limited` for the latest attempt; `RATE_LIMIT_REASON` constant
- [x] `_google_trends_due_terms`: rate-limited terms due at once and first
- [x] Daemon builds rate-limit reasons from the constant
- [x] `stale_after_hours()` made public in `data/trends_view.py`
- [x] Dashboard ASVI NaN for stale or unknown-age series
- [x] Tests: store, scheduler (pure plus 3-day simulation, shown to fail under the old rule), daemon pass, dashboard ASVI
- [x] Docs: new known-issue write-up, README index, 2026-10 write-up "Still open", signal doc
- [x] `make local-ci` run; table in the PR (1 failure also on main, documented)
- [ ] Operator: restart daemon; optionally set `GOOGLE_TRENDS_MAX_TERMS_PER_PASS=5`
- [ ] About 1 week later: re-run the verification query
