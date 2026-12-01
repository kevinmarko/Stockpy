# FMP outage Yahoo fills — task tracker

- [x] Worktree `fmp-outage-yahoo-fills` from origin/main
- [x] fmp_client: kinds, is_outage, "limit reach" quota handling (no dead latch)
- [x] Broker: `_yahoo_outage_quote` for submit_order + get_live_quote_price
- [x] Memo (60 s) + per-cycle fetch cap; caches registered in tests/_process_global_caches.py
- [x] Split guard (held symbol, no split check today, >30% deviation)
- [x] quote_source on every regular fill; Yahoo fills fail closed on tagging
- [x] Settings (default on / 400), ALLOWED_KEYS, .env.example
- [x] Tests: new file + targeted existing broker/client/settings/sleeve tests on the Mac
- [x] Docs: FMP_INTEGRATION, RUNBOOK §3.33, known issue + README, incident log, architecture, experiments
- [ ] Quick local-ci in the cloud container (result in the PR)
- [ ] Operator review and merge; deploy with PR #1590
- [skipped] A6 yfinance market-cap fallback (documented caveat)
- [deferred] data_health rule, price_provider mark counter
