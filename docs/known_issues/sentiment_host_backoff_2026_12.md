# Sentiment ingestion re-paid dead-host timeouts every hourly cycle (2026-12-03)

**Status: fixed on branch `sentiment-host-backoff`** (enhancement of the existing GDELT and Yahoo RSS
cooldowns in `data/sentiment_sources.py`; ships on).

## Symptom

The operator's Mac log (about ten hourly cycles) showed, every cycle, `data.sentiment_sources`
logging `GDELT cooldown active for another Ns after N consecutive failed requests`, Yahoo RSS
answering HTTP 429 (`skipping Yahoo RSS for Ns`), and then `CompositeSentimentSource: per-cycle
wall-clock budget (60 s) exceeded`. The strategy step spent its sentiment budget on hosts that had
failed the cycle before too.

## Root cause

Both per-host breakers used a FIXED 300 s cooldown held in process memory. The daemon is one long-lived
process (`desktop/daemon_runtime.py` runs every cycle in-process), so the state does persist, but with
a cycle every hour the 300 s cooldown has always expired by the next cycle. Each cycle then sent a
fresh request at the dead host:

- GDELT: the breaker was already on probation (one failure re-opens it), so the cost was one read
  timeout per cycle, not three. The log's `after N consecutive failed requests` is a cumulative count
  across cycles (the base-branch test log shows 4, 5, 6, 7 in a row), which is why it reads as "4-5
  failures". Concurrent workers could still each send one probe in the same instant.
- Yahoo RSS: a cooldown expiry gave a full `_YAHOO_RSS_COOLDOWN_THRESHOLD` (3) fresh 429s before the
  breaker re-opened.

## Fix

- **Exponential backoff.** The nth cooldown in a row lasts `base * factor**(n-1)`, capped
  (`_backoff_cooldown_seconds`): 300 s, 600, 1200, 2400, 4800, 9600, 19200, then 21600 s (6 h) with
  the defaults. The count (`_gdelt_cooldown_trips`, `_yahoo_rss_cooldown_trips`) goes up each time a
  cooldown opens, including when a probation probe fails, and restarts at 0 once the host is trusted
  again (GDELT: `GDELT_COOLDOWN_CLEAR_SUCCESSES` successes in a row; Yahoo: any served 2xx/3xx). A lone
  GDELT success on probation followed by a failure does not reset it, so a flapping host keeps
  backing off.
- **One probe per expiry.** After a cooldown expires, a single request may be in flight
  (`_gdelt_claim_probe` / `_yahoo_rss_acquire`); concurrent callers are skipped (`GDELTCooldownOpen`)
  until it returns. Yahoo now has probation too: a 429 on the probe re-opens the longer cooldown at
  once instead of needing three more.
- `_gdelt_get` stays the single entry point and the shared throttle is unchanged. Missing sentiment
  stays missing: a skipped GDELT call still gives `[]` / `{}` and a skipped Yahoo fetch `None`
  (the symbol stays due), never a 0.
- **State is in process memory only.** The daemon outlives the gaps between cycles, so no JSON file is
  written. A daemon restart or a standalone `main_orchestrator.py` run starts from a clean breaker (it
  re-discovers an outage with `GDELT_COOLDOWN_THRESHOLD` failures once).
- Wikimedia (`data/attention_sources.py`) is not changed: its breaker already trips on the first 429
  and a 429 comes back fast, so it never cost a timeout.

## Settings (all non-secret, GUI-writable via `shared/env_io.py::ALLOWED_KEYS`)

| Setting | Default |
|---|---|
| `GDELT_COOLDOWN_BACKOFF_FACTOR` | 2.0 (1.0 = the old fixed cooldown) |
| `GDELT_COOLDOWN_MAX_SECONDS` | 21600 |
| `YAHOO_RSS_COOLDOWN_BACKOFF_FACTOR` | 2.0 |
| `YAHOO_RSS_COOLDOWN_MAX_SECONDS` | 21600 |

## Expected effect

At steady state with a dead GDELT: one probe per cooldown expiry, so about one read timeout (3 s
connect + `GDELT_REQUEST_TIMEOUT_SECONDS`, 15 s on the operator's Mac per the log) every 6 h instead
of every cycle: roughly 15 s per hourly cycle becomes about 2.5 s on average. Yahoo goes from three
429 round trips per cycle to one probe every few hours (about 1 s). Not measured on the Mac.

## Tests

`tests/test_sentiment_host_backoff_2026_12.py` (fake clock, no network): second simulated cycle makes
1 GDELT request instead of 3, escalation 300 to 600 to 1200, zero requests inside an escalated cooldown
across an hourly gap, the cap, success resets, the single-probe slot, `GDELTSource` / `GDELTVolumeSource`
/ `YahooRSSSource` still returning empty or `None`, and the Yahoo equivalents. Registered new
module-level state in `tests/_process_global_caches.py` (reset by the existing `reset_*_limiter`
functions the root conftest already calls).
