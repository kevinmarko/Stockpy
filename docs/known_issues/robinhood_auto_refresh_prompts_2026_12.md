# Hourly Robinhood approval prompts before the open (2026-12)

**Status:** fixed in code (2026-12-21, branch `robinhood-auto-refresh-login-limits`). Needs a daemon
restart to go live.

## Symptom

On Monday 2026-12-21 the daemon log showed `Live Robinhood fetch failed: Robinhood login did not
receive approval within 180s.` at **04:14, 05:14, 06:14, 07:14 and 08:14 ET**, one per cycle. The
scheduled 08:40 login also timed out at 08:43. Earlier days in the log had 0 (12-15..12-19), then 1
on 12-20.

## Root cause

- `ROBINHOOD_AUTO_REFRESH_ENABLED` is **on** in the live deployment. That is an operator opt-in;
  the default is off.
- With it on, `data/robinhood_portfolio.py::fetch_account_snapshot()` Tier 3 starts a live
  device-approval login for any non-forced caller whenever the cached snapshot is older than 20 h.
  The daemon's data-fetch step (`pipeline/production_steps.py`) is one such caller.
- Nobody logged in over the weekend, so on Monday morning the snapshot was **67 h old**.
- Each pre-market cycle therefore:
  - started a login, which sent an approval push to the phone;
  - waited the full `RH_LOGIN_DEADLINE_SECONDS` (180 s) with the cycle blocked;
  - fell back to the stale cache.
- Nothing stopped it repeating the next hour.

In the same cycle another caller logged `allow_live_fetch=False — skipping`, which is the per-call
opt-out. The data-fetch step does not opt out, so it was the one that logged in.

## Fix

The non-forced Tier-3 path now asks `_auto_refresh_login_allowed(_now_utc())` first:

1. **NYSE trading days only.** It uses `shared/market_hours.py::is_nyse_trading_day`. A calendar
   that is unavailable means no login (fail closed: skipping only costs a stale cache).
2. **Not before `ROBINHOOD_SCHEDULED_LOGIN_TIME_ET`** while `ROBINHOOD_SCHEDULED_LOGIN_ENABLED` is
   on. The scheduled login is the designated morning prompt. An unparseable time skips this rule,
   matching the daemon's own reading of it ("scheduled login disabled").
3. **One unanswered attempt per US/Eastern day.**
   - A failed non-forced login writes `OUTPUT_DIR/robinhood_auto_refresh_state.json` (atomic, shared
     with the Pilots API process).
   - A successful live fetch from any path, forced included, deletes it.
   - An unreadable file counts as "no failure recorded" and never raises.

A refused gate behaves exactly like `allow_live_fetch=False`: the best cached snapshot is returned,
with its true age, and the reason is logged. `force=True` (Settings → Brokers → Refresh, the
scheduled login, the login worker) is never gated. No new settings; the field description of
`ROBINHOOD_AUTO_REFRESH_ENABLED` states the limits.

## Tests

`tests/test_robinhood_portfolio.py::TestAutoRefreshLoginLimits` (11 tests: weekend, NYSE holiday,
before the scheduled time, once per day then the next day again, a forced success clearing the day,
force never gated, the time rule off or unparseable, calendar unavailable, an unreadable state file,
the logged reason). The existing tier tests hold the gate open, with a per-test state file, so they
are clock-independent. Every test file touching the module, the flag or settings: 2,723 passed.

## Follow-up: batch review 32 (2026-12-21)
- **The scheduled login counts as the day's attempt (br001).** Rule 3 only knew the auto-refresh path's
  own failures. If the daemon's 08:40 scheduled prompt went unanswered (`robinhood_scheduled_login_state.json`:
  `last_outcome` timeout, failed or cancelled, `last_attempted_et_date` today), the next cycle at 09:14 found a
  stale snapshot and no marker. It sent a second prompt and blocked the cycle for 180 s. The 12-21 state file
  showed exactly that setup (`timeout` at 08:43). `_auto_refresh_login_allowed` now reads that file and holds
  for the rest of the ET day. Settings → Brokers → Refresh still works.
- **A login already in progress does not use up the day (br004).** `RobinhoodLoginInProgress` means another
  path's login was running and no prompt of ours went out, so it is no longer recorded as a failed attempt.
- **The served snapshot's age is logged (br003).** When no login runs, the cached snapshot served now logs its
  age: a WARNING past 24 h, INFO otherwise. Before, the held path said nothing about how old the holdings were.

## Follow-up: the cycle never logs in (2026-12-21)

The limits above, batch review 32's included, still let one unattended prompt through on a trading
day when the scheduled login had not already gone unanswered. The operator asked for the cycle never to log in at all. `AsyncDataFetchStep` now calls
`fetch_account_snapshot(allow_live_fetch=False)`: the cycle uses the best cached snapshot (stale or
not, with its true age) and never starts a login, whatever `ROBINHOOD_AUTO_REFRESH_ENABLED` says.
That was the only daemon-cycle caller on the default; every other in-cycle reader already opted
out or takes the step's snapshot. The daemon logs in only through the scheduled login and Settings
→ Brokers → Refresh (`force=True`). The live Mac also has the setting turned off in the runtime
flags store since 16:22 ET the same day.

Tests: `tests/test_production_steps_universe.py::TestDataStepNeverLogsIn`. One drives the real
`fetch_account_snapshot` with the setting on, a 67 h old cache and a time the limits would allow,
and asserts no login starts. Both fail with the old call.
