# Robinhood auto-refresh login limits: task tracker (2026-12-21)

- [x] Trace the hourly 04:14..08:14 login timeouts to Tier 3 + ROBINHOOD_AUTO_REFRESH_ENABLED (read-only)
- [x] Operator decision: limit the attempts (keep auto-refresh on)
- [x] Plan approved
- [x] `_auto_refresh_login_allowed` + state record/clear + `_now_utc` seam in data/robinhood_portfolio.py
- [x] Settings field description
- [x] Tests: TestAutoRefreshLoginLimits (11); existing tier tests clock-independent
- [x] Docs: data-layer.md, RUNBOOK 5.1a, known-issues doc + README row
- [ ] Quick local-ci gate, PR, merge
- [ ] Deploy (operator OK, one restart outside 08:35-08:55 ET), then check the next trading morning
