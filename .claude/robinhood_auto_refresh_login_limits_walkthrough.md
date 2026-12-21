# Robinhood auto-refresh login limits: walkthrough (2026-12-21)

**Problem.**
- With `ROBINHOOD_AUTO_REFRESH_ENABLED` on and a 67 h weekend-stale snapshot, the daemon's data step
  started an unattended device-approval login at every pre-market cycle: 04:14, 05:14, 06:14, 07:14
  and 08:14 on 12-21.
- Each one sent an approval prompt and blocked for 180 s, then fell back to the cache.

**Change** (`data/robinhood_portfolio.py`). The non-forced Tier 3 asks
`_auto_refresh_login_allowed(_now_utc())`:
- **Trading days only.** An unavailable calendar means no login.
- **Not before the scheduled login time** while the scheduled login is on. An unparseable time skips
  this rule, matching the daemon.
- **One unanswered attempt per ET day.** The state lives in
  `OUTPUT_DIR/robinhood_auto_refresh_state.json`: written atomically on a non-forced failure, deleted
  on any successful live fetch. An unreadable file never raises.

A refusal reuses the `allow_live_fetch=False` branch, with the reason logged. `force=True` is never
gated. `_now_utc()` is the one clock seam, so tests can pin time without changing snapshot ages.

**Tests.**
- `TestAutoRefreshLoginLimits`: 11 tests. On main they error, because the gate doesn't exist there.
- `TestFetchAccountSnapshot` gained an autouse fixture: gate held open, and a per-test state file
  (otherwise one test's recorded failure gated the next, as first seen).
- Only two test files turn auto-refresh on, and `test_brokerage_connect.py` only reports the flag,
  so `conftest.py` was not touched.
- 46 test files touching the module, the flag or settings: 2,723 passed.

**Not changed.** The scheduled login, `force=True` paths, `allow_live_fetch=False` callers, and any
order or execution code.
