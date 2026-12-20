# GDELT persistently throttled: the dead host kept eating the cycle budget (2026-12)

Status: **fixed in code (2026-12-04, branch `gdelt-cooldown-persist`); effect not yet measured.**
Related: `sentiment_host_backoff_2026_12.md` (PR #1649, the in-process escalation this builds on).

## Live evidence (measured 2026-12-04 on the Mac, read-only)

- GDELT (`api.gdeltproject.org`) has returned 0 documents to us since 2026-11-23
  (`sentiment_ingestion_audit`: last gdelt row 2026-11-23).
- Two manual requests 30 s apart both got HTTP 429, body "Please limit requests to one every 5
  seconds ... All high-traffic users should switch to our ngrams dataset": our IP is persistently
  throttled, not just briefly over a limit.
- Logs since then: 939 x HTTP 429 and 946 x "Read timed out. (read timeout=3.0)" from GDELT.
- Each hourly daemon cycle still spent the whole `SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE` (60 s)
  budget, mostly on GDELT. At 07:09 ET the step opened with timeouts and then logged "GDELT cooldown
  active for another 300s after 5 consecutive failed requests": the first-level cooldown, i.e. no
  escalated state was carried in.
- When the composite's 60 s deadline is hit, ingestion stops for ALL remaining symbols and ALL
  sources (EDGAR, FMP news, Yahoo), so the dead source starved live ones.
- Budget-exceeded warnings: 1-6 per day before 11-25, 13-20 per day since.
- Live settings: `GDELT_REQUEST_TIMEOUT_SECONDS=5.0`, `GDELT_MIN_REQUEST_INTERVAL_SECONDS=5.0`,
  `GDELT_MAX_RETRIES=2`, `GDELT_COOLDOWN_THRESHOLD=3`, `GDELT_COOLDOWN_SECONDS=300`,
  `GDELT_COOLDOWN_MAX_SECONDS=21600`.

## Root cause

Read from `data/sentiment_sources.py` at origin/main 3b9d7970 (post PR #1649):

1. **The dead-host state was in memory only.** `_gdelt_cooldown_until` (a `time.monotonic` deadline),
   `_gdelt_cooldown_trips` (escalation level) and `_gdelt_consecutive_failures` were module globals.
   Escalation across hourly cycles does work inside one process (the existing
   `tests/test_sentiment_host_backoff_2026_12.py::TestGdeltAcrossCycles` proves it, and a failed
   probe on probation re-opens with `trips + 1`, `_gdelt_note_failure`). But any daemon restart
   (deploy, crash, launchd bounce) reset all of it: the next cycle paid `GDELT_COOLDOWN_THRESHOLD`
   (3) failed requests, each up to 3 s connect + 5 s read, plus 429 retries, and the cooldown began
   again at 300 s. A deploy of #1649 itself restarts the daemon, so the 07:09 ET "300 s" line is
   what a fresh process logs. The "5 consecutive failures" (threshold 3) are in-flight requests
   from other worker threads that failed after the breaker opened (stragglers count but never
   re-trip). From here I cannot tell whether the 07:09 daemon was a restart onto #1649 or still the
   pre-#1649 fixed 300 s code; both give the same log line, and in both the fix below applies.
2. **A skipped request could still wait.** `_gdelt_in_cooldown`, `_gdelt_note_failure`,
   `_gdelt_note_success` and `_gdelt_claim_probe` all took `_gdelt_throttle_lock`, the same lock
   `_gdelt_throttle` holds across its `time.sleep` of the 5 s spacing. A thread that only wanted to
   learn "the breaker is open, skip" queued behind whoever was sleeping its slot.
3. **A waiter did not re-check the breaker.** A caller admitted before the breaker opened went on
   to sleep its spacing slot and issue the request anyway (`_gdelt_get_admitted` checked the
   breaker once, before the throttle).
4. `GDELTVolumeSource` (sector heat, `SECTOR_HEAT_ENABLED`) goes through the same `_gdelt_get`, so
   removing `gdelt` from `SENTIMENT_SOURCES` does not stop its calls; it pays the same cost each
   cycle, and after a restart it was the first to rediscover the outage.

## Fix

- The breaker mirrors itself to `OUTPUT_DIR/gdelt_cooldown_state.json` when it opens
  (`_gdelt_persist_locked`: wall-clock deadline `cooldown_until_epoch`, `trips`,
  `consecutive_failures`; atomic temp + `os.replace`) and removes the file when it clears (the
  existing `GDELT_COOLDOWN_CLEAR_SUCCESSES` successes). It is read once per process on first use
  (`_gdelt_load_persisted_locked`): an unexpired deadline stays open, an expired one comes back as
  probation (one probe, escalation level kept). A missing, corrupt, wrong-version or implausible
  file, or an unwritable directory, leaves the in-memory behaviour and logs a warning; it never
  raises (CONSTRAINT #6). A restored deadline is capped at `GDELT_COOLDOWN_MAX_SECONDS` against
  clock skew, and the file is ignored while `GDELT_COOLDOWN_THRESHOLD` is 0. No new setting.
- Breaker state now has its own `_gdelt_state_lock`; `_gdelt_throttle_lock` guards only the spacing
  clock and sleep. A skipped request costs ~0 s.
- `_gdelt_throttle(..., skip_if_tripped=True)` (every caller except the probation probe) re-checks
  the breaker before sleeping, after sleeping and after the cross-process wait, and raises
  `GDELTCooldownOpen` instead of issuing the request.
- The probation probe runs with `max_retries=0`: one request, bounded by the `(3, GDELT_REQUEST_TIMEOUT_SECONDS)`
  timeout tuple, no retry-backoff sleep. (`requests` applies the read timeout per socket read, so a
  host that trickles bytes could exceed it; GDELT's 429 and timeout modes do not.)
- `reset_gdelt_rate_limiter(keep_persisted=True)` clears only memory (a restart simulation); the
  default also deletes the file. The root conftest points the state file at a per-test directory.

Expected outcome, **an ESTIMATE, not a measurement**: with the host still dead, a restart costs one
probe (up to roughly 8 s) instead of three failed requests plus retries, and a steady-state hourly
cycle costs at most one probe on the cycles where a cooldown has expired (about 12 probes in 48 h
once escalated to the 6 h cap, per `test_dead_host_with_a_restart_each_cycle_still_escalates_toward_the_cap`)
and ~0 s otherwise, versus most of the 60 s budget now. Measure with the `cycle-profile` skill after
deploy: the sentiment step's seconds and the budget-exceeded warning count per day.

## Stop-gap (operator, 2026-12-04)

`gdelt` was removed from `SENTIMENT_SOURCES` (written to the runtime flags store and `.env` on
2026-12-04 with the operator's OK). That stops the per-symbol article source only; sector heat
still calls GDELT through the shared limiter until this fix is deployed. Once GDELT recovers, add
`gdelt` back to `SENTIMENT_SOURCES`; the limiter itself recovers without help (a probe per cooldown
expiry, two successes clear it).

## Tests

`tests/test_gdelt_cooldown_persistence.py` (escalation across restarts, restart inside and after a
cooldown, success clears the file, corrupt and missing file, unwritable path, clock-skew cap, both
consumers, skipped request cost, waiter re-check, probe bound). On origin/main sources 28 of its 30
tests fail; the two that pass there are pins of fail-open behaviour.

## Measured after deploy (2026-12-04, 09:09 ET cycle, run 66931abd)

First cycle on 8ef97fb4 + #1659, cold (CNN-LSTM refit) and under memory pressure "warn" (2.9 GiB free).

- No `GDELTSource` call in the cycle (the stop-gap holds), and the cooldown state file
  `OUTPUT_DIR/gdelt_cooldown_state.json` was written for the first time at 09:14 (trips 1). A
  "restored" log line can only appear after a later restart.
- The sentiment ingestion budget (60 s) was **still exceeded**, so GDELT was not its only cause.
  The second cause is EDGAR: the submissions download per symbol (serialized behind the SEC
  throttle) used the rest of the budget, and when the deadline hits every remaining symbol loses
  every source. Fix in [#1662](https://github.com/kevinmarko/Stockpy/pull/1662) (stop EDGAR
  downloads at the cycle deadline or at a budget share, one summary line per cycle); nothing is
  lost by a skipped download because the archive's high-water mark sets the next `since` window.
- Strategy step 239 s; its feeds phase 123 s, of which attention (Wikipedia/pytrends, mostly 429s)
  58.8 s and FMP analyst 41.0 s (37 of 84 symbols deferred by the analyst budget). The post phase
  (40 s) is mostly 92 serial FMP `/quote` calls opening a new TLS connection each, addressed in
  [#1661](https://github.com/kevinmarko/Stockpy/pull/1661) (keep-alive session).
- Cycle wall 581 s (08:09: 383 s); 0 errors, 0 tracebacks.

## Addendum 2026-12-20: every request was cut off at the TLS handshake

Measured from the Mac with curl's per-stage timers (read-only, a handful of requests):

| stage | seconds |
|---|---|
| DNS | 0.003-0.03 |
| TCP connect | 0.05-0.07 |
| TLS handshake done | 9.95-12.67 |
| first byte | 11.7-14.1 (one 200 at 15.7 total) |

urllib3 times the TLS handshake against the **connect** timeout, and a handshake that runs out is
reported as `Read timed out. (read timeout=<connect timeout>)`. Our connect timeout was a fixed 3 s,
so since at least 2026-11-23 no GDELT request could complete, even when GDELT would have answered
200. Every GDELT failure in the log said `read timeout=3.0` (the read setting is 5 s), and the
persisted breaker had reached `consecutive_failures` 40 and escalation level 38 with no success in
between.

**Fix:** `_GDELT_CONNECT_TIMEOUT_SECONDS` 3 → 20, and the `GDELT_REQUEST_TIMEOUT_SECONDS` default
5 → 20 (the live `.env` does not set it, so the default applies). Pinned by
`tests/test_sentiment_ingest_bottlenecks_2026_11_24.py::TestGDELTTimeoutCoversTheHandshake`.

**What it does not fix:** GDELT is still throttling us. Of about 20 hand-timed requests on
2026-12-20 (spaced 6-30 s apart, with and without a reused connection, with three different
User-Agents), 2 returned 200 and the rest 429 ("Please limit requests to one every 5 seconds"),
each 429 also taking ~10 s. So expect sector heat to fill in only occasionally: the breaker sends
one probe per cooldown expiry (up to 6 h apart at the cap), two successes in a row clear it, and a
day's sector values are cached once they arrive (`SECTOR_HEAT_CACHE_TTL_SECONDS`).

**Cost:** a probe now waits for GDELT's real answer (~10-16 s, at most 20 + 20 s) instead of
failing at 3 s, about once per cooldown expiry while the host keeps refusing us. The per-symbol
`gdelt` source stays out of `SENTIMENT_SOURCES` (the 12-04 stop-gap): with these timeouts one
request could take up to 40 s of the 60 s sentiment budget, so add it back only once GDELT answers
reliably again.
