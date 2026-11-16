# Scheduled market discovery (option C) - implementation plan

Status: PLAN ONLY (no production code written, no PR). Date: 2026-10-05. Feature freeze is on;
the operator approved planning this. Do not build until the operator signs off on the open
questions at the bottom.

## 1. Goal

Replace the manual, Claude-session-only `agentic-discovery` skill (last effectively run
2026-09-01; the committed `scan_candidates.json` is from 2026-08-20) with a headless, scheduled
job that writes `OUTPUT_DIR/scan_candidates.json` in the schema `pilots/discovery.py` already
reads, using only FMP (and yfinance as fallback), through the existing FMP client and its shared
throttle. Today 25 of 30 universe symbols are held positions, so the universe never widens.

## 2. Feasibility evidence (live probes 2026-10-05, repo client `data/fmp_client.py::_fmp_get`, real key, key never printed)

| Endpoint | Result |
|---|---|
| `search-company-screener` (the path the repo's `company_screener()` uses) | HTTP 404 -> `FMPUnavailable` |
| `company-screener` (the real FMP stable path) | **HTTP 200**. `limit=1000` with `priceMoreThan=5, volumeMoreThan=1e6, marketCapMoreThan=3e8, isEtf=false, isFund=false, isActivelyTrading=true, country=US` returned 1000 rows in 0.79 s; `page=1` returned 250 more, i.e. the whole filtered pool is about 1,250 symbols = 2 calls. Row fields: symbol, companyName, marketCap, sector, industry, beta, price, lastAnnualDividend, **volume, avgVolume**, exchange, exchangeShortName, country, isEtf, isFund, isActivelyTrading. Exchanges NASDAQ/NYSE/AMEX/CBOE |
| `biggest-gainers`, `biggest-losers`, `most-actives` | HTTP 200, 50 rows each |
| `stock-list` | HTTP 200, 40,013 rows (symbol, companyName only) |
| `index-list` | HTTP 200 (428 index symbols; not constituents) |
| `available-sectors` | HTTP 200, 11 sectors |
| `historical-price-eod/dividend-adjusted` | HTTP 200 (per-symbol daily bars; this is the variant `FMP_BARS_ADJUSTMENT` mandates) |
| `batch-quote` | HTTP 402 (already known) |
| `sp500-constituent`, `nasdaq-constituent` | HTTP 402 (not on plan) |
| `etf/holdings` | HTTP 402 |
| `historical-sp-500` | HTTP 404 |

Conclusions:
1. **The screener IS available on this plan - but the repo wrapper is broken.**
   `data/fmp_client.py::company_screener` calls `search-company-screener`, which 404s on this
   account. The correct path `company-screener` works. This also means the existing Symbol
   Screener feature (`data/fmp_screener.py`, `GET /data/screener`, `FMP_SCREENER_ENABLED`
   default True) has been silently degrading to empty. Fixing the path is a **bug fix** (allowed
   in the freeze) and is the prerequisite PR (step 0 below). Docs say the path "has not been
   confirmed against a live account" (`docs/FMP_INTEGRATION.md` section 9); this closes it.
2. No fallback candidate pool is needed: constituent lists are 402, but the screener already
   yields a broad, liquid, US, non-ETF pool in two calls. A static list is not required (a
   committed static S&P/Russell list would be stale and survivorship-biased; avoid).
3. There is no batch quote or batch bars endpoint. Anything needing history costs one FMP call
   per symbol (throttle `FMP_MIN_REQUEST_INTERVAL_SECONDS=0.25`, i.e. 4 calls/s ceiling,
   shared per-account across processes via `data/cross_process_throttle.py`).

## 3. Which scan_configs can be reproduced honestly

Operator configs read from `~/.stockpy_local/output/scan_configs.json` (10 configs, all enabled).

| Config | Filters | Data needed | Verdict |
|---|---|---|---|
| momentum-leaders | rel volume >= 1.5, price >= 5, volume >= 1M | screener `volume/avgVolume`, `price` | Supported, zero extra calls |
| dividend-income | sector in [...], mcap >= 1B | screener `sector`, `marketCap` | Supported, zero extra calls |
| multifactor | mcap >= 300M, ROE >= 0.15, P/E <= 20 | screener mcap, then `ratios_ttm` on survivors | Supported (stage 3) |
| forecast-aligned | analyst rating >= 4.0, price >= 5, volume >= 500k | screener, then `grades_summary` on survivors (same calc the 08-20 run used) | Supported (stage 3) |
| trend-follower | close > SMA200, 12m ROC >= 0.1, price >= 5 | >= 253 daily bars | Supported (stage 2, bars) |
| dip-buyer | RSI(2) <= 10, close > SMA200, price >= 5 | >= 201 daily bars | Supported (stage 2, bars) |
| risk-adjusted | beta <= 1.0, 52w max drawdown >= -0.20 | screener `beta` + 252 daily bars | Supported (stage 2, bars) |
| edge-and-volatility | IV rank >= 50, options volume >= 500 | options IV / volume | **Unsupported**: no FMP/Yahoo source worth building; options desk is archived |
| news-catalyst | unusual volume, social sentiment >= 70 | social sentiment | **Unsupported**: no source (Reddit/Finnhub removed) |
| balanced-blend | composite_score_min 80 | Robinhood proprietary composite | **Unsupported** |

Rule: a config with any unsupported filter is **skipped whole** and reported in the status file
("skipped: unsupported filter iv_rank_min"). Never apply a partial subset and label the hit with
the full config's `scan_name` - that would fabricate provenance (CONSTRAINT #4). Filter keys are
matched against an explicit allowlist of implemented predicates; an unknown key also skips the
config.

## 4. Design

### 4.1 Where it runs: standalone launchd job, not a daemon pipeline step
- New module `pipeline/market_discovery.py` (pure functions: pool, filters, merge, write) and
  entry point `scripts/run_market_discovery.py` (uses `scripts/_bootstrap.py` like every script).
- Scheduled by a new launchd plist (pattern of `com.investyo.daily-advisory`), weekdays about
  07:30 ET, i.e. before the open and after the prior session is complete, so `volume` /
  `avgVolume` and the last bar are a finished session (no partial-day relative volume, which
  would be a lookahead-flavoured error). Also callable on demand
  (`python scripts/run_market_discovery.py --dry-run`).
- Why not a daemon step / inside `AsyncDataFetchStep`: the job's FMP cost (3-4 min serialized,
  section 4.5) would sit inside `PIPELINE_STEP_TIMEOUT_SECONDS`-bounded steps and slow every
  cycle; a failure or timeout there would be a cycle failure. A separate process keeps
  discovery failures out of the trading cycle entirely. The cross-process FMP throttle already
  makes a concurrent run safe (it just slows the other process proportionally).
- The daemon needs no change: `build_universe_detailed()` already calls `discovery(limit=None)`
  every cycle, so the next cycle after the file is rewritten picks it up. The job must NOT be
  run through the daemon's `/run`.

### 4.2 Pipeline (3 stages, short-circuiting)
0. Preflight: flag/mode check, FMP key present, kill switch irrelevant (read-only), exit 0 with
   status "disabled" when off.
1. Pool: `company-screener` pages (limit 1000, pages until short page), filters
   `SCHEDULED_DISCOVERY_MIN_PRICE/MIN_VOLUME/MIN_MARKET_CAP`, `isEtf=false`, `isFund=false`,
   `isActivelyTrading=true`, country US. Drop tickers with `.`/`-` oddities the platform cannot
   price. Apply screener-only configs (momentum-leaders, dividend-income, mcap parts) here.
2. Bars stage (only for the top `SCHEDULED_DISCOVERY_BARS_POOL_SIZE`, default 400, by dollar
   volume `price*avgVolume`, and only if at least one enabled config needs bars): fetch via the
   existing `historical_eod_full_range`/dividend-adjusted path, about 380 calendar days, then
   compute SMA200, ROC 12m, RSI(2), 52w max drawdown locally (reuse the repo's vectorized
   indicator functions - no new indicator math if an existing one fits; no `iterrows`).
   Hard wall budget `SCHEDULED_DISCOVERY_MAX_FMP_SECONDS` (default 600); when hit, stop,
   write results for what was evaluated, and record `bars_coverage_pct` in the status.
3. Survivor post-filters (typically < 40 symbols): `grades_summary` (forecast-aligned),
   `ratios_ttm` (multifactor ROE/PE). Per-symbol failure -> that symbol is not a match for that
   config (never assumed to pass).
4. Rank + select (4.3), merge into the file (4.4), write atomically.

yfinance: used only as a per-symbol bars fallback when FMP bars fail for a symbol, via
`data/market_data.py` (never directly). Pool discovery has no yfinance equivalent (Yahoo has no
usable keyless screener), so if the screener itself fails the whole run is a no-op.

### 4.3 Cadence, cap, ranking
- Once per trading day. Idempotent: re-running the same day replaces that day's matches.
- Caps: the writer takes a new setting `SCHEDULED_DISCOVERY_MAX_NEW` (default 5, hard ceiling
  `AGENTIC_MAX_CANDIDATES`). Reason: `discovery(limit=None)` already applies
  `AGENTIC_MAX_CANDIDATES` (25) when building the universe, so unbounded discovery could take the
  universe from 30 to 55 symbols and roughly double per-cycle forecasting/processing time. 5 new
  names is a deliberately small widening.
- Ranking when matches exceed the cap: by number of distinct configs matched (descending), then
  dollar volume. Both are measured values. No synthetic score, `conviction` stays `null`.

### 4.4 Schema, ageing, interaction with other universe sources
- Same schema as today: `{generated_at, candidates:[{symbol, scan_name, scan_reason, action:null,
  conviction:null, discovered_at}]}`. `action`/`conviction` stay `null` (not yet scored by the
  advisory engine; `pilots/discovery.py` passes `None` through and the pipeline itself scores
  the symbol the next cycle). `scan_reason` is built from the measured values
  ("close 41.2 > SMA200 37.9; ROC12m +18.4%; price 41.2 >= 5"), never boilerplate.
- Extra provenance keys on each scheduled entry (`source: "scheduled_fmp"`, `last_matched_at`,
  `matched_scans: [...]`). `_sanitize_candidate` ignores unknown keys, so the reader and webapp
  are unchanged (no `client.ts`/`mock.ts` parity work in v1).
- Ownership/merge: the job rewrites only entries with `source == "scheduled_fmp"`; entries from
  the manual skill (no `source`) are preserved verbatim and keep priority in the order. The
  manual SKILL.md must be updated to preserve `source`-tagged entries when it rewrites the file.
  `generated_at` is set to the job's run time.
- Ageing: a scheduled entry stays while it was matched within `SCHEDULED_DISCOVERY_TTL_DAYS`
  (default 5 trading days; "last_matched_at" refreshes each day it still matches). Not matched
  within the TTL -> removed. Removed immediately if the symbol is now held, on `watchlist.txt`,
  or recently closed (it is already in the universe through a stronger source; do not waste a
  slot). Entries are removed regardless of TTL when the symbol falls under rating auto-drop
  (`SymbolRatingStore.get_excluded_symbols`, which `compute_tracked_universe` already subtracts
  from the union anyway), and a dropped symbol is not re-added for `SCHEDULED_DISCOVERY_COOLDOWN_DAYS`
  (default 10) to prevent add/drop flapping.
- A failed run (FMP outage, 402/404, timeout, zero pool) **leaves the previous file untouched**
  (fail closed, no wipe) and writes `OUTPUT_DIR/scheduled_discovery_status.json`
  `{ran_at, status: ok|partial|failed|disabled|shadow, reason, pool_size, bars_evaluated,
  bars_coverage_pct, configs_run, configs_skipped:{name:reason}, added, expired, fmp_seconds}`.
  Because entries expire by TTL measured from `last_matched_at`, a long outage naturally drains
  the list rather than serving stale picks forever.

### 4.5 Cost
- Screener: 2 calls (about 1-2 s). Bars: 400 symbols x ~0.25-0.45 s = about 100-180 s with the
  0.25 s throttle (full run budget 600 s; hard cap). Survivor post-filters: < 40 symbols x 1-2
  calls = under 20 s. Total about 2-4 minutes of serialized issuance, off the trading cycle.
  Share of the Starter ceiling (240 req/min by construction): the job holds the shared throttle
  for those minutes, delaying any concurrent daemon cycle FMP calls proportionally; scheduled
  pre-market it will usually overlap nothing (daemon cycles run 04:00-20:00 ET only when the
  interval timer is on; default on-demand). Later optimization if wanted: persist closes in a
  sidecar store and refetch only the last ~10 bars (about 4x cheaper); not in v1.
- Pool coverage is disclosed, not hidden: if only the top 400 by dollar volume get bar-based
  scans, the status says so. Memory note: concurrent `refresh_validations.py` runs also consume
  the shared FMP budget - the job should refuse to start if the cross-process throttle shows
  heavy contention? (open question Q6; default: just run, budget-capped).

### 4.6 Settings (all default OFF per the default-value policy; universe change = trading-behavior change)
- `SCHEDULED_DISCOVERY_MODE`: `off` (default) | `shadow` | `primary`. `shadow` computes
  everything and writes `OUTPUT_DIR/shadow/scan_candidates.json` + status only; **nothing reads
  it** so the universe is unchanged. `primary` writes the real file. Mirrors
  `DAEMON_AGENTIC_QUEUE_MODE`. `primary` is a `DANGEROUS_KEYS` member (typed confirmation).
- Tunables (non-secret; added to `shared/env_io.py::ALLOWED_KEYS` only if the operator wants GUI
  edit): `SCHEDULED_DISCOVERY_MAX_NEW=5`, `_TTL_DAYS=5`, `_COOLDOWN_DAYS=10`,
  `_BARS_POOL_SIZE=400`, `_MAX_FMP_SECONDS=600`, `_MIN_PRICE=5`, `_MIN_VOLUME=1_000_000`,
  `_MIN_MARKET_CAP=300_000_000`. Read via `settings.X` only (never `os.environ`).
- Honor `FMP_SCREENER_ENABLED`? No - separate concept; but the job calls the same client, so
  `is_endpoint_out_of_plan('company-screener')` short-circuits it after one 402.

### 4.7 Fail-closed / never-crash
- Entry point wraps everything; exit code 0 for "ok/partial/disabled/shadow", 1 for failed
  (launchd shows it), never raises into anything shared. Per-symbol try/except with a dead-letter
  count (CONSTRAINT #6). Unparseable/NaN bar rows -> symbol is not a match (never filled).
  Fewer than 253 bars -> not evaluable for trend/dip/ROC/52w configs (recorded in the status as
  `insufficient_history`, never assumed to pass or fail). All numbers finite-checked.
- Writes: temp file + `os.replace`, then re-read validation through `pilots.discovery` helpers.
- Every `requests`/`subprocess` call carries `timeout=` (AST guard
  `tests/test_no_missing_call_timeouts.py` applies). No new HTTP client; no new rate limiter.

## 5. Freeze trade-off (needs the operator's decision)

The 30-closed-`main_pipeline`-trade sample is what the freeze is protecting. Discovered symbols
enter the pipeline universe, are scored by the same engine, and the paper broker (probe-weight
cold-start buys, `RISK REDUCE` closes) may open `main_pipeline` positions in them. Turning
`primary` on mid-freeze therefore changes what the sample measures: from "the pipeline's
decisions on the held/watchlist universe" to "...plus some systematically momentum/trend/dip
selected names". Options:
1. **Recommended: build now, run `shadow` through the freeze.** Shadow is pure observability
   (explicitly allowed during the freeze): it records each day what would have been added and
   (via the status file) how many configs matched, so the operator can later evaluate the
   selection before it touches the sample. Cut over to `primary` after 30 trades close.
2. Build and enable `primary` now with a small cap (5), and stratify the sample: the trade-quality
   report from #1106/#1108 already records entry context; extend it with an `origin`
   ("held/watchlist" vs "scheduled_discovery") by joining on `scan_candidates.json` at entry
   time. Sample of 30 then mixes populations; analysis must split them.
3. Defer all of option C until the freeze ends.
Note the step-0 screener-path fix is independent of this choice and is a plain bug fix.

## 6. Test plan (pytest, offline; mirrors repo conventions)
New `tests/test_market_discovery.py` plus a screener-path regression in `tests/test_fmp_screener.py`
(assert `company_screener` requests `company-screener`).
- Filter correctness on synthetic bars: SMA200, ROC12m, RSI(2), 52w drawdown, relative volume;
  boundary cases (== threshold), insufficient history -> not a match + counted.
- **Lookahead-free perturbation test**: for each bar-based predicate, compute the decision at
  date t on a series, then mutate every bar after t (and the partial "today" bar) and assert the
  decision at t is bit-identical; plus a test that a bar dated >= run date is dropped.
- Unsupported-filter skipping: each of the 3 unsupported configs skipped whole with reason; an
  unknown filter key skips the config; no partial application.
- Honesty: `action`/`conviction` are `None`; `scan_reason` contains the measured numbers; NaN/
  missing screener fields (`avgVolume` 0 or missing) -> not a match, never relative volume = inf.
- Reader contract: output round-trips through `pilots.discovery.discovery()` and
  `pipeline.advisory_inputs.build_universe_detailed()` (candidate appears in `discovered`).
- Merge/ageing: manual entries preserved verbatim; TTL expiry; held/watchlist/recently-closed
  removal; rating-excluded removal + cooldown; cap respected and ordering deterministic; same-day
  rerun idempotent.
- Fail closed: screener 402/404/timeout, zero pool, all-bars-fail -> previous file byte-identical,
  status = failed with reason; wall budget -> `partial` with coverage reported; per-symbol
  exception does not abort.
- Atomic write (kill between temp and replace leaves the old file); `shadow` writes only under
  `OUTPUT_DIR/shadow/`; `off` writes nothing and makes no FMP call.
- Settings: defaults are off/today's behavior; `SCHEDULED_DISCOVERY_MODE=primary` is in
  `DANGEROUS_KEYS`; census test (`tests/test_measure_settings_census.py`) passes; no
  `os.environ` reads.
- Isolation: root `conftest.py` autouse fixture redirecting `OUTPUT_DIR`/status path for the new
  module, and a network stub (pattern: `_stub_paper_marking_network_in_tests`) so tests never hit
  FMP; the throttle's rate-limit file must not be touched.
- Verification before done: `pytest tests/test_market_discovery.py tests/test_fmp_screener.py
  tests/test_pilots_discovery.py tests/test_discovery_skill.py`, then `make ci`; one live
  `--dry-run` and one `shadow` run, reviewing the status file and 5 candidates by hand against
  FMP quotes (eyeball gate, as the FMP docs require before flipping flags).

## 7. Documentation updates (part of the deliverable)
- `CLAUDE.md` + `AGENTS.md` (mirrors): Symbol universe bullet gains "discovered candidates are
  written by the scheduled discovery job (when `SCHEDULED_DISCOVERY_MODE=primary`) or the manual
  skill"; Runtime section one line on the launchd job; Commands: `scripts/run_market_discovery.py`.
- `docs/FMP_INTEGRATION.md` section 9: correct the screener path to `company-screener`, record
  the 2026-10-05 live verification (and the 402/404 list above); setting rows for the new flags.
- `docs/architecture/data-layer.md` (FMP layer / new module) and
  `docs/architecture/execution-boundary.md` (discovered candidates now have an automated source;
  Quick Trade/Screener browsing still has no path into `scan_candidates.json`).
- `docs/RUNBOOK.md`: launchd install/uninstall, shadow review procedure and cutover, failure
  playbook (status file reasons).
- `docs/known_issues/fmp_company_screener_path_404.md` (new; root cause, fix) + index entry in
  `docs/known_issues/README.md`.
- `docs/FEATURE_TIER_HISTORY.md`: dated entry.
- `.claude/skills/agentic-discovery/SKILL.md`: coexistence rules (preserve `source`-tagged
  entries; the skill remains for filters the job cannot reproduce); `pilots/discovery.py`
  module docstring ("pipeline NEVER writes" is no longer true) and `_NO_ARTIFACT_REASON`
  wording (no webapp parity impact if only the Python string changes; check `mock.ts`).
- `docs/architecture/testing.md`: index the new test file.
- PR artifacts per CLAUDE.md rule 6: task-scoped `.claude/scheduled_market_discovery_task.md`
  and `..._walkthrough.md`.

## 8. Sequencing
0. **PR A (bug fix, allowed in freeze, small)**: `company_screener` path -> `company-screener`,
   regression test, FMP_INTEGRATION section 9 + known_issue note; run
   `scripts/verify_fmp_screener.py`. Verify `FMP_SCREENER_ENABLED` Symbol Screener works in the
   webapp afterwards.
1. PR B: `pipeline/market_discovery.py` + indicators + tests, flag default `off`, no scheduler.
2. PR C: script + launchd plist + RUNBOOK; operator runs `shadow` for >= 5 trading days.
3. Operator reviews shadow output; decides primary timing relative to the freeze (section 5).

## 9. Open questions for the operator
- Q1 Freeze: shadow-only until 30 closed trades (recommended), or primary now with stratified
  analysis, or defer entirely?
- Q2 Cap: is 5 new names/day-universe right (vs. the 25 `AGENTIC_MAX_CANDIDATES` ceiling)?
- Q3 Unsupported configs (edge-and-volatility, news-catalyst, balanced-blend): accept skipping,
  or retire/edit them in `scan_configs.json`? (Keep the manual skill for them?)
- Q4 TTL 5 trading days and cooldown 10 days acceptable?
- Q5 Bars pool = top 400 by dollar volume (about 3 min) vs. the full ~1,250 (about 8-10 min)?
  Wider means slower and more FMP budget; narrower may miss mid-liquidity names.
- Q6 Schedule time (07:30 ET weekdays proposed) and whether it may overlap
  `refresh_validations.py` runs that share the FMP budget.
- Q7 Should discovered-origin trades be tagged in the trade-quality report even in shadow
  review (needs a small `origin` field)?
- Q8 Should `SCHEDULED_DISCOVERY_MODE` be GUI-editable (`ALLOWED_KEYS`) or `.env`-only?
