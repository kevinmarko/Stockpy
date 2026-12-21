# Limit unattended Robinhood auto-refresh logins

## Context

`ROBINHOOD_AUTO_REFRESH_ENABLED` is on for the live deployment. That is an operator opt-in; the
default is off. When the cached account snapshot is older than 20 h,
`data/robinhood_portfolio.py::fetch_account_snapshot()` Tier 3 starts a live device-approval login
for any caller that doesn't opt out. The daemon's data-fetch step
(`pipeline/production_steps.py`, `main_orchestrator.fetch_account_snapshot`) is one such caller.

After a weekend the snapshot was 67 h old, so on Mon 2026-12-21 each pre-market cycle at 04:14,
05:14, 06:14, 07:14 and 08:14:
- started a login, which likely sent an approval push to the phone at 4 am;
- waited the full 180 s (`RobinhoodLoginTimeout`);
- fell back to the stale cache.

The scheduled 08:40 login also timed out. Since 12-15 the log shows 0 such timeouts on 12-15..19,
1 on 12-20 and 5 on 12-21.

**Operator decision (2026-12-21):** keep auto-refresh on, but limit the attempts. The intended
outcome: no unattended logins before the operator's morning login, and no hourly retries after one
has gone unanswered. Everything explicit is unchanged: `force=True`, the webapp's Refresh, and the
daemon's scheduled login.

## Approach

Add one gate inside `fetch_account_snapshot` Tier 3, on the **non-forced** path only. When the gate
says no, behave exactly like today's `allow_live_fetch=False` branch: return the best cached
snapshot, stale or not, and log why. Rules, in order:

1. **No auto-refresh login on non-trading days.** Use `shared/market_hours.py::is_nyse_trading_day`
   with `et_session_date(now)`. `None` (calendar unavailable) means no login: fail closed, since the
   cost of skipping is only a stale cache.
2. **No auto-refresh login before the scheduled login time.** This applies on ET trading days when
   `ROBINHOOD_SCHEDULED_LOGIN_ENABLED` is on, before `ROBINHOOD_SCHEDULED_LOGIN_TIME_ET`, parsed with
   the existing `settings.py::parse_scheduled_login_time`. The scheduled login is the designated
   morning prompt. With scheduled login off, rule 2 doesn't apply.
3. **One failed unattended attempt per ET day.** When a non-forced Tier-3 login raises, record the
   ET date. The gate then refuses further non-forced attempts that day. A successful live fetch from
   any path, forced included, clears the record.

State for rule 3:
- A small JSON file, `OUTPUT_DIR/robinhood_auto_refresh_state.json`, holding
  `{"failed_et_date": "YYYY-MM-DD", "reason": "...", "at": "..."}`.
- Written with `reporting/atomic_write.py::atomic_write_json`, like the scheduled-login state in
  `desktop/daemon_runtime.py`, so it survives daemon restarts and is shared with the Pilots API
  process.
- Read and write failures never raise. An unreadable file is treated as "no failure recorded": rule
  1 still bounds the attempts, and only one more attempt can happen.

No new settings: the gate is part of `ROBINHOOD_AUTO_REFRESH_ENABLED`'s behaviour, documented on
the field.

## Files

- `data/robinhood_portfolio.py`:
  - a new private `_auto_refresh_login_allowed(now_utc) -> tuple[bool, str]`;
  - the record/clear helpers;
  - wired into the Tier-3 `if not force:` block and the live-fetch success/failure paths;
  - the `fetch_account_snapshot` docstring.
- `settings.py`: the `ROBINHOOD_AUTO_REFRESH_ENABLED` description states the three limits.
- `tests/test_robinhood_portfolio.py`: new `TestAutoRefreshLoginLimits` class. Time is pinned and
  `_fetch_live_snapshot` is stubbed, so no network and no real login.
- `tests/_process_global_caches.py`: only if a module-level cache is added. The plan keeps the state
  in the file, so none is expected.
- Docs:
  - `docs/architecture/data-layer.md`, the Robinhood section: the gate;
  - `docs/RUNBOOK.md`, Robinhood login: what to expect and how to clear the day's record (delete the
    state file);
  - a `docs/known_issues/robinhood_auto_refresh_prompts_2026_12.md` write-up with its README row;
  - `.claude/robinhood_auto_refresh_login_limits_{implementation_plan,task,walkthrough}.md`.

## Verification

- **Unit tests:**
  - Saturday: no login, cache returned.
  - Trading day 04:14 with the scheduled login at 08:40: no login.
  - 09:14: one login attempt.
  - After a timeout at 09:14, a 10:14 call makes no login.
  - The next ET day: allowed again.
  - A successful forced refresh clears the record.
  - `force=True` is never gated.
  - Scheduled login off: rule 2 is skipped.
  - Calendar unavailable: no login.
  - Unreadable state file: no raise.
  - Existing `TestFetchAccountSnapshot` tests still pass, with time pinned to an allowed window where
    they expect a live call.
- **Targeted:** `tests/test_robinhood_portfolio.py`, every test file importing `robinhood_portfolio`,
  and `tests/test_daemon_scheduled_robinhood_login*.py`.
- **Gate:** `local_ci.py --profile quick`, the runtime tier. This is not a `DANGEROUS_KEYS` or
  order-gating change; it is account-data fetch only.
- **Live, after merge:** a deploy needs the operator's OK, plus one restart outside 08:35–08:55 ET.
  Then on the next trading morning, check that `investyo.log` shows no `Live Robinhood fetch failed`
  lines before 08:40, and at most one per day after that.
